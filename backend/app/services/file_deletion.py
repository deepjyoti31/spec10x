"""
Deletes uploaded files from object storage once their interviews are gone.

Deletion runs as a background job, enqueued only after the database commit:
a rolled-back delete must not lose the customer's file, and a storage outage
must not leave the file behind forever (the job retries).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_session_factory
from app.core.jobs import enqueue_after_commit
from app.core.storage import delete_file, is_user_storage_path
from app.models import Interview

logger = logging.getLogger(__name__)

# Keeps one job short enough to finish well inside the worker's job timeout.
FILES_PER_JOB = 200


def schedule_file_deletion(
    db: AsyncSession, *, user_id: uuid.UUID, storage_paths: Iterable[str | None]
) -> None:
    """Delete these files after `db` commits. Paths outside the user's own
    prefix (synced interviews, sample data) have no file of theirs to delete."""
    owned = sorted(
        {path for path in storage_paths if path and is_user_storage_path(user_id, path)}
    )
    for start in range(0, len(owned), FILES_PER_JOB):
        batch = owned[start : start + FILES_PER_JOB]

        async def send(batch: list[str] = batch) -> None:
            # Lazy import: app.api.interviews owns the shared arq pool.
            from app.api.interviews import _get_arq_pool

            pool = await _get_arq_pool()
            await pool.enqueue_job(
                "delete_stored_files_job", batch, _queue_name="spec10x:jobs"
            )

        enqueue_after_commit(db, send)


async def delete_stored_files(storage_paths: list[str]) -> list[str]:
    """Delete the files and return the paths that failed, for a retry.
    A path that some interview still uses is skipped."""
    async with get_session_factory()() as db:
        result = await db.execute(
            select(Interview.storage_path).where(
                Interview.storage_path.in_(storage_paths)
            )
        )
        in_use = set(result.scalars().all())

    failed: list[str] = []
    for path in storage_paths:
        if path in in_use:
            continue
        try:
            await asyncio.to_thread(delete_file, path)
        except Exception:
            logger.exception(f"Could not delete stored file {path}")
            failed.append(path)
    return failed
