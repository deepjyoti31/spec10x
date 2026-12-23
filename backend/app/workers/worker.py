"""
Spec10x Backend — arq Worker Entry Point

Background job worker that processes interview files through the AI pipeline.

Run with:
    python -m arq app.workers.worker.WorkerSettings
"""

import logging
from arq import Retry, cron, func
from arq.connections import RedisSettings
from app.core.config import get_settings

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

settings = get_settings()


async def process_interview_job(ctx: dict, interview_id: str) -> dict:
    """
    arq job function — processes a single interview through the full pipeline.
    Delegates to the processing service.
    """
    from app.services.processing import process_interview

    logger.info(f"🔄 Starting processing job for interview {interview_id}")
    result = await process_interview(interview_id)
    logger.info(f"✅ Processing complete for interview {interview_id}: {result}")
    return result


# Backoff is 2, 4, 8, 16, 32, 60, 60 minutes: about three hours of storage
# downtime, well inside the 24 hours arq keeps a job.
FILE_DELETION_MAX_TRIES = 8


async def delete_stored_files_job(ctx: dict, storage_paths: list[str]) -> dict:
    """arq job: delete uploaded files whose interviews were deleted."""
    from app.services.file_deletion import delete_stored_files

    failed = await delete_stored_files(storage_paths)
    if failed:
        job_try = ctx.get("job_try", 1)
        if job_try < FILE_DELETION_MAX_TRIES:
            raise Retry(defer=min(60 * 2**job_try, 3600))
        logger.error(f"Gave up deleting {len(failed)} stored file(s): {failed}")
    return {"deleted": len(storage_paths) - len(failed), "failed": len(failed)}


async def suggest_theme_merges_job(ctx: dict, user_id: str) -> dict:
    """arq job: look for themes that mean the same thing."""
    import uuid

    from app.services.theme_grouping import refresh_merge_suggestions

    checks = 0
    # While this runs, new requests are dropped because the job already exists.
    # Look again until the themes stopped changing, so none of those is missed.
    while checks < 3 and await refresh_merge_suggestions(uuid.UUID(user_id)):
        checks += 1
    return {"checks": checks}


async def scheduled_connector_sync(ctx: dict) -> dict:
    """Hourly cron — run an incremental sync for every connected
    API-token source (Fireflies, Zendesk). Keeps synced libraries
    current without user action (US-051-03-01).
    """
    from sqlalchemy import func, select
    from sqlalchemy.orm import selectinload

    from app.core.database import get_session_factory
    from app.models import (
        ConnectionMethod,
        SourceConnection,
        SourceConnectionStatus,
    )
    from app.services.sync_orchestrator import run_incremental_sync

    synced = 0
    failed = 0
    async with get_session_factory()() as db:
        stmt = (
            select(SourceConnection)
            .where(SourceConnection.status.in_([
                SourceConnectionStatus.connected,
                SourceConnectionStatus.error,
            ]))
            .options(selectinload(SourceConnection.data_source))
        )
        result = await db.execute(stmt)
        # Snapshot ids: a failed sync rolls the session back, which expires
        # every loaded object, so each connection is reloaded per iteration.
        connection_ids = [
            conn.id
            for conn in result.scalars().all()
            if conn.data_source.connection_method == ConnectionMethod.api_token
        ]

        # Count suspended connections for logging
        suspended_stmt = (
            select(func.count())
            .select_from(SourceConnection)
            .where(SourceConnection.status == SourceConnectionStatus.error_suspended)
        )
        suspended_result = await db.execute(suspended_stmt)
        suspended_count = suspended_result.scalar() or 0

        logger.info(
            f"Scheduled sync: {len(connection_ids)} eligible API-token sources, "
            f"{suspended_count} suspended (skipped)"
        )
        for connection_id in connection_ids:
            try:
                connection = (
                    await db.execute(
                        select(SourceConnection)
                        .where(SourceConnection.id == connection_id)
                        .options(selectinload(SourceConnection.data_source))
                    )
                ).scalar_one_or_none()
                if connection is None:
                    continue
                sync_run = await run_incremental_sync(
                    db,
                    connection=connection,
                    data_source=connection.data_source,
                )
                await db.commit()
                if sync_run.status.value == "succeeded":
                    synced += 1
                else:
                    failed += 1
            except Exception:
                failed += 1
                await db.rollback()
                logger.exception(
                    f"Scheduled sync failed for connection {connection_id}"
                )

    logger.info(
        f"Scheduled sync complete: {synced} succeeded, {failed} failed, "
        f"{suspended_count} suspended"
    )
    return {"synced": synced, "failed": failed, "suspended": suspended_count}


async def scheduled_outcome_notifications(ctx: dict) -> dict:
    """Daily cron: notify spec owners once a shipped spec's full post-ship
    window has elapsed with a readable outcome (v1.1 auto-close loop, D-11-05).
    Idempotent via the `outcome_notified_at` stamp."""
    from app.core.database import get_session_factory
    from app.services.outcomes import generate_outcome_notifications

    async with get_session_factory()() as db:
        created = await generate_outcome_notifications(db)
        await db.commit()
    return {"notifications_created": created}


class WorkerSettings:
    """arq worker configuration."""

    functions = [
        process_interview_job,
        func(delete_stored_files_job, max_tries=FILE_DELETION_MAX_TRIES),
        # No stored result: it would block the next request for the same job id.
        func(suggest_theme_merges_job, keep_result=0),
    ]

    cron_jobs = [
        # Hourly incremental sync for connected API-token sources
        cron(scheduled_connector_sync, minute=15, timeout=1800),
        # Daily post-ship outcome notifications (v1.1 full-loop close)
        cron(scheduled_outcome_notifications, hour=6, minute=30, timeout=600),
    ]

    redis_settings = RedisSettings.from_dsn(settings.redis_url)

    # Worker config
    max_jobs = 5
    job_timeout = 3600  # 1 hour max per job (for long transcriptions)
    max_tries = 2  # Retry once on failure
    queue_name = "spec10x:jobs"
