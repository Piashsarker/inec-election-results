"""Jobs API endpoints.

Provides endpoints for managing scraping jobs.

Requirements: 6.1, 6.2, 6.3, 6.6
"""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import asc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_async_session
from app.models import ScrapingJob
from app.models.job import JobLog

router = APIRouter()


class CreateJobRequest(BaseModel):
    """Request to create a scraping job."""

    url: str | None = None
    election_type: str | None = None
    target_state: str | None = None
    target_lga: str | None = None
    target_ward: str | None = None


class JobResponse(BaseModel):
    """Scraping job response schema."""

    id: UUID
    status: str
    election_type: str | None
    target_state: str | None
    target_lga: str | None
    target_ward: str | None
    total_polling_units: int
    processed_count: int
    success_count: int
    failed_count: int

    class Config:
        from_attributes = True


class JobLogResponse(BaseModel):
    """Single log entry for a scraping job."""

    id: UUID
    level: str          # DEBUG | INFO | WARNING | ERROR
    message: str
    log_metadata: dict | None = None
    created_at: datetime

    class Config:
        from_attributes = True


@router.get("", response_model=list[JobResponse])
async def list_jobs(
    session: AsyncSession = Depends(get_async_session),
) -> list[JobResponse]:
    """List all scraping jobs, most recent first.

    Returns:
        List of scraping jobs
    """
    result = await session.execute(
        select(ScrapingJob).order_by(ScrapingJob.created_at.desc()).limit(50)
    )
    jobs = result.scalars().all()
    return [JobResponse.model_validate(j) for j in jobs]


@router.post("/scrape", response_model=JobResponse)
async def start_scraping_job(
    request: CreateJobRequest,
    session: AsyncSession = Depends(get_async_session),
) -> JobResponse:
    """Start a new scraping job.

    Accepts an optional INEC portal URL to scope the scrape, or
    individual election_type / state / lga / ward filters.

    Args:
        request: Job configuration

    Returns:
        Created job with ID for tracking
    """
    job = ScrapingJob(
        status="queued",
        election_type=request.election_type,
        target_state=request.target_state,
        target_lga=request.target_lga,
        target_ward=request.target_ward,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)

    # Dispatch to Celery worker
    try:
        from app.workers.celery_app import celery_app
        celery_app.send_task(
            "app.workers.tasks.run_scraping_job",
            args=[str(job.id)],
            kwargs={
                "url": request.url,
                "election_type": request.election_type,
                "target_state": request.target_state,
                "target_lga": request.target_lga,
                "target_ward": request.target_ward,
            },
        )
    except Exception as e:
        # Worker unavailable — job stays queued, can be picked up later
        import logging
        logging.getLogger(__name__).warning(
            f"Could not dispatch Celery task for job {job.id}: {e}"
        )

    return JobResponse.model_validate(job)


@router.get("/{job_id}", response_model=JobResponse)
async def get_job_status(
    job_id: UUID,
    session: AsyncSession = Depends(get_async_session),
) -> JobResponse:
    """Get status of a scraping job.

    Args:
        job_id: Job UUID

    Returns:
        Job status and progress
    """
    result = await session.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    return JobResponse.model_validate(job)


@router.post("/{job_id}/pause", response_model=JobResponse)
async def pause_job(
    job_id: UUID,
    session: AsyncSession = Depends(get_async_session),
) -> JobResponse:
    """Pause a running scraping job.

    Args:
        job_id: Job UUID

    Returns:
        Updated job status
    """
    result = await session.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status != "running":
        raise HTTPException(status_code=400, detail="Job is not running")

    job.status = "paused"
    await session.commit()
    await session.refresh(job)

    return JobResponse.model_validate(job)


@router.post("/{job_id}/resume", response_model=JobResponse)
async def resume_job(
    job_id: UUID,
    session: AsyncSession = Depends(get_async_session),
) -> JobResponse:
    """Resume a paused scraping job.

    Args:
        job_id: Job UUID

    Returns:
        Updated job status
    """
    result = await session.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status != "paused":
        raise HTTPException(status_code=400, detail="Job is not paused")

    job.status = "running"
    await session.commit()
    await session.refresh(job)

    return JobResponse.model_validate(job)


@router.delete("/{job_id}", response_model=JobResponse)
async def cancel_job(
    job_id: UUID,
    session: AsyncSession = Depends(get_async_session),
) -> JobResponse:
    """Cancel a scraping job.

    Args:
        job_id: Job UUID

    Returns:
        Updated job status
    """
    result = await session.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id)
    )
    job = result.scalar_one_or_none()

    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in ("completed", "cancelled", "failed"):
        raise HTTPException(status_code=400, detail=f"Job is already {job.status}")

    job.status = "cancelled"
    await session.commit()
    await session.refresh(job)

    return JobResponse.model_validate(job)


@router.get("/{job_id}/logs", response_model=list[JobLogResponse])
async def get_job_logs(
    job_id: UUID,
    session: AsyncSession = Depends(get_async_session),
    limit: int = 200,
) -> list[JobLogResponse]:
    """Return log entries for a scraping job, oldest-first.

    Args:
        job_id: Job UUID
        limit: Max log entries to return (default 200)

    Returns:
        Ordered list of log entries with level, message, metadata and timestamp
    """
    # Verify job exists
    job_result = await session.execute(
        select(ScrapingJob).where(ScrapingJob.id == job_id)
    )
    if not job_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Job not found")

    result = await session.execute(
        select(JobLog)
        .where(JobLog.job_id == job_id)
        .order_by(asc(JobLog.created_at))
        .limit(limit)
    )
    logs = result.scalars().all()
    return [JobLogResponse.model_validate(log) for log in logs]
