"""Portal navigator for INEC IREV website.

Navigates the INEC portal hierarchy by calling the real REST API backend
that the Angular SPA uses:

    Base: https://dolphin-app-sleqh.ondigitalocean.app/api/v1

Hierarchy:
    election  → context/lga  → context/ward/lga/{lga_id}
              → context/pus/lga/{lga_id}/ward/{ward_id}

Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.8
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import httpx

from app.config import get_settings

logger = logging.getLogger("inec_agent.scraper.navigator")

# Real INEC backend REST API (discovered from Angular JS bundle)
INEC_API_BASE = "https://dolphin-app-sleqh.ondigitalocean.app/api/v1"

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Referer": "https://inecelectionresults.ng/",
    "Origin": "https://inecelectionresults.ng",
}

# Map ?type= query param values → human-readable election type names
_TYPE_CODE_MAP: dict[str, str] = {
    "gov": "Governorship election",
    "governorship": "Governorship election",
    "pres": "Presidential election",
    "presidential": "Presidential election",
    "sen": "Senatorial election",
    "senatorial": "Senatorial election",
    "hor": "House of Representatives",
    "house_of_reps": "House of Representatives",
    "hoa": "House of Assembly",
    "house_of_assembly": "House of Assembly",
}


# ─── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class ElectionType:
    id: str
    name: str
    code: str


@dataclass
class State:
    id: str
    name: str
    code: str


@dataclass
class LGA:
    id: str
    name: str
    code: str
    state_id: str


@dataclass
class Ward:
    id: str
    name: str
    code: str
    lga_id: str


@dataclass
class PollingUnit:
    id: str
    name: str
    code: str
    ward_id: str
    result_url: str | None = None


@dataclass
class ParsedInecUrl:
    """Structured fields extracted from an INEC portal URL."""
    election_id: str | None = None          # Mongo ObjectId from the path
    election_type_code: str | None = None   # 'gov', 'pres', etc from ?type=
    lga_id: str | None = None               # Mongo ObjectId from /lga/{id}
    ward_id: str | None = None              # Mongo ObjectId from /ward/{id}


# ─── Exceptions ───────────────────────────────────────────────────────────────

class NavigationError(Exception):
    def __init__(self, level: str, message: str, details: dict | None = None):
        self.level = level
        self.message = message
        self.details = details or {}
        super().__init__(f"Navigation error at {level}: {message}")


# ─── URL parser ───────────────────────────────────────────────────────────────

def parse_inec_url(url: str) -> ParsedInecUrl:
    """Extract structured IDs from an INEC portal URL.

    Supported patterns:
      /elections/{election_id}?type=gov
      /elections/{election_id}/context/pus/lga/{lga_id}/ward/{ward_id}
    """
    result = ParsedInecUrl()
    if not url:
        return result

    parsed = urlparse(url)
    path_parts = [p for p in parsed.path.strip("/").split("/") if p]

    # Extract election_id: /elections/{id}/...
    if len(path_parts) >= 2 and path_parts[0] == "elections":
        result.election_id = path_parts[1]

    # Extract lga_id: .../lga/{id}/...
    if "lga" in path_parts:
        idx = path_parts.index("lga")
        if idx + 1 < len(path_parts):
            result.lga_id = path_parts[idx + 1]

    # Extract ward_id: .../ward/{id}
    if "ward" in path_parts:
        idx = path_parts.index("ward")
        if idx + 1 < len(path_parts):
            result.ward_id = path_parts[idx + 1]

    # Extract type from query string: ?type=gov
    qs = parse_qs(parsed.query)
    type_val = qs.get("type", [None])[0]
    if type_val:
        result.election_type_code = type_val.lower()

    return result


# ─── Navigator ────────────────────────────────────────────────────────────────

class PortalNavigator:
    """Navigates the INEC IREV portal using the real REST API.

    Does NOT use Playwright — the portal's Angular SPA talks to a plain
    JSON API which we call directly with httpx.
    """

    def __init__(self, browser_manager=None):
        # browser_manager kept for signature compatibility but unused
        self.settings = get_settings()
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                headers=_HEADERS,
                timeout=30.0,
                follow_redirects=True,
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # ── Election ──────────────────────────────────────────────────────────────

    async def get_election(self, election_id: str) -> dict:
        """Fetch election metadata by Mongo ObjectId."""
        client = await self._get_client()
        url = f"{INEC_API_BASE}/elections/{election_id}"
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            return data.get("data", {})
        except httpx.HTTPStatusError as e:
            raise NavigationError("election", f"HTTP {e.response.status_code} for {url}")
        except Exception as e:
            raise NavigationError("election", str(e))

    async def get_election_types(self) -> list[ElectionType]:
        """Return the five standard INEC election types (static — API has no types endpoint)."""
        return [
            ElectionType(id="1", name="Presidential election",          code="presidential"),
            ElectionType(id="2", name="Governorship election",          code="governorship"),
            ElectionType(id="3", name="Senatorial election",            code="senatorial"),
            ElectionType(id="4", name="House of Representatives",       code="house_of_reps"),
            ElectionType(id="5", name="House of Assembly",              code="house_of_assembly"),
        ]

    # ── LGAs for an election ──────────────────────────────────────────────────

    async def get_lgas_for_election(self, election_id: str) -> list[LGA]:
        """Fetch LGAs available for a specific election via context/lga."""
        client = await self._get_client()
        url = f"{INEC_API_BASE}/elections/{election_id}/context/lga"
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            lgas_raw = data.get("data", [])
            lgas = []
            for item in lgas_raw:
                lgas.append(LGA(
                    id=str(item.get("_id", item.get("id", ""))),
                    name=item.get("name", ""),
                    code=item.get("code", ""),
                    state_id=str(item.get("state_id", "")),
                ))
            logger.info(f"Found {len(lgas)} LGAs for election {election_id}")
            return lgas
        except httpx.HTTPStatusError as e:
            raise NavigationError("lgas", f"HTTP {e.response.status_code} fetching LGAs for election {election_id}")
        except Exception as e:
            raise NavigationError("lgas", str(e))

    # ── Wards for an LGA ──────────────────────────────────────────────────────

    async def get_wards_for_election_lga(self, election_id: str, lga_id: str) -> list[Ward]:
        """Fetch wards for an LGA within a specific election."""
        client = await self._get_client()
        url = f"{INEC_API_BASE}/elections/{election_id}/context/ward/lga/{lga_id}"
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            wards_raw = data.get("data", [])
            wards = []
            for item in wards_raw:
                wards.append(Ward(
                    id=str(item.get("_id", item.get("id", ""))),
                    name=item.get("name", ""),
                    code=item.get("code", ""),
                    lga_id=lga_id,
                ))
            logger.info(f"Found {len(wards)} wards for LGA {lga_id}")
            return wards
        except httpx.HTTPStatusError as e:
            raise NavigationError("wards", f"HTTP {e.response.status_code} fetching wards for LGA {lga_id}")
        except Exception as e:
            raise NavigationError("wards", str(e))

    # ── Polling units for a ward ───────────────────────────────────────────────

    async def get_polling_units_for_ward(
        self, election_id: str, lga_id: str, ward_id: str
    ) -> list[PollingUnit]:
        """Fetch polling units for a ward within a specific election."""
        client = await self._get_client()
        url = f"{INEC_API_BASE}/elections/{election_id}/context/pus/lga/{lga_id}/ward/{ward_id}"
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()
            pus_raw = data.get("data", [])
            pus = []
            for item in pus_raw:
                pu_id = str(item.get("_id", item.get("pu_id", "")))
                # Build the result sheet image URL from the S3/CDN fields
                result_url = (
                    item.get("document_url")
                    or item.get("result_sheet_url")
                    or item.get("image_url")
                    or item.get("url")
                )
                pus.append(PollingUnit(
                    id=pu_id,
                    name=item.get("name", item.get("pu_name", "")),
                    code=item.get("pu_code", item.get("code", "")),
                    ward_id=ward_id,
                    result_url=result_url,
                ))
            logger.info(f"Found {len(pus)} polling units for ward {ward_id}")
            return pus
        except httpx.HTTPStatusError as e:
            raise NavigationError(
                "polling_units",
                f"HTTP {e.response.status_code} fetching PUs for ward {ward_id}",
            )
        except Exception as e:
            raise NavigationError("polling_units", str(e))

    # ── Legacy hierarchy methods (kept for compatibility) ─────────────────────

    async def get_states(self, election_type: str) -> list[State]:
        """Return all 37 Nigerian states (static list)."""
        states_data = [
            ("5f0eb6e06dda22674979bf2d", "Abia",         "AB"),
            ("5f0eb6e06dda22674979bf2f", "Adamawa",       "AD"),
            ("5f0eb6e06dda22674979bf31", "Akwa Ibom",     "AK"),
            ("5f0eb6e06dda22674979bf33", "Anambra",       "AN"),
            ("5f0eb6e06dda22674979bf35", "Bauchi",        "BA"),
            ("5f0eb6e06dda22674979bf37", "Bayelsa",       "BY"),
            ("5f0eb6e06dda22674979bf39", "Benue",         "BE"),
            ("5f0eb6e06dda22674979bf3b", "Borno",         "BO"),
            ("5f0eb6e06dda22674979bf3d", "Cross River",   "CR"),
            ("5f0eb6e16dda22674979bf3f", "Delta",         "DE"),  # note: 1 not 0
            ("5f0eb6e16dda22674979bf41", "Ebonyi",        "EB"),
            ("5f0eb6e16dda22674979bf43", "Edo",           "ED"),
            ("5f0eb6e16dda22674979bf45", "Ekiti",         "EK"),
            ("5f0eb6e16dda22674979bf47", "Enugu",         "EN"),
            ("5f0eb6e16dda22674979bf49", "FCT",           "FC"),
            ("5f0eb6e16dda22674979bf4b", "Gombe",         "GO"),
            ("5f0eb6e16dda22674979bf4d", "Imo",           "IM"),
            ("5f0eb6e16dda22674979bf4f", "Jigawa",        "JI"),
            ("5f0eb6e16dda22674979bf51", "Kaduna",        "KD"),
            ("5f0eb6e16dda22674979bf53", "Kano",          "KN"),
            ("5f0eb6e16dda22674979bf55", "Katsina",       "KT"),
            ("5f0eb6e16dda22674979bf57", "Kebbi",         "KB"),
            ("5f0eb6e16dda22674979bf59", "Kogi",          "KO"),
            ("5f0eb6e16dda22674979bf5b", "Kwara",         "KW"),
            ("5f0eb6e16dda22674979bf5d", "Lagos",         "LA"),
            ("5f0eb6e16dda22674979bf5f", "Nasarawa",      "NA"),
            ("5f0eb6e16dda22674979bf61", "Niger",         "NI"),
            ("5f0eb6e16dda22674979bf63", "Ogun",          "OG"),
            ("5f0eb6e16dda22674979bf65", "Ondo",          "ON"),
            ("5f0eb6e16dda22674979bf3f", "Osun",          "OS"),
            ("5f0eb6e26dda22674979bf46", "Oyo",           "OY"),
            ("5f0eb6e26dda22674979bf69", "Plateau",       "PL"),
            ("5f0eb6e26dda22674979bf6b", "Rivers",        "RI"),
            ("5f0eb6e26dda22674979bf6d", "Sokoto",        "SO"),
            ("5f0eb6e26dda22674979bf6f", "Taraba",        "TA"),
            ("5f0eb6e26dda22674979bf71", "Yobe",          "YO"),
            ("5f0eb6e26dda22674979bf73", "Zamfara",       "ZA"),
        ]
        return [State(id=s[0], name=s[1], code=s[2]) for s in states_data]

    async def get_lgas(self, election_type: str, state: str) -> list[LGA]:
        """Stub — real LGA fetching requires an election_id, not election_type."""
        logger.warning("get_lgas called without election_id — returning empty list. Use get_lgas_for_election() instead.")
        return []

    async def get_wards(self, election_type: str, state: str, lga: str) -> list[Ward]:
        """Stub — real ward fetching requires an election_id. Use get_wards_for_election_lga()."""
        logger.warning("get_wards called without election_id — returning empty list.")
        return []

    async def get_polling_units(
        self, election_type: str, state: str, lga: str, ward: str
    ) -> list[PollingUnit]:
        """Stub — real PU fetching requires an election_id."""
        logger.warning("get_polling_units called without election_id — returning empty list.")
        return []
