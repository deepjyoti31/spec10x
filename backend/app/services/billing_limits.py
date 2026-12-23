"""
Shared billing plan limit definitions and enforcement.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Interview, PlanType, Usage, User


PLAN_LIMITS = {
    PlanType.free: {
        "interviews_per_month": 10,
        "qa_queries_per_month": 20,
        "storage_bytes": 100 * 1024 * 1024,
    },
    PlanType.pro: {
        "interviews_per_month": 100,
        "qa_queries_per_month": 500,
        "storage_bytes": 5 * 1024 * 1024 * 1024,
    },
    PlanType.business: {
        "interviews_per_month": 999999,
        "qa_queries_per_month": 999999,
        "storage_bytes": 999 * 1024 * 1024 * 1024,
    },
}


class PlanAction(str, enum.Enum):
    upload = "upload"
    qa_query = "qa_query"


def get_plan_limits(plan: PlanType) -> dict[str, int]:
    return PLAN_LIMITS.get(plan, PLAN_LIMITS[PlanType.free]).copy()


async def count_uploads_this_month(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Uploaded interviews only: synced meetings arrive by themselves, so they
    must not use up what the user can still upload."""
    month_start = datetime.combine(
        date.today().replace(day=1), time.min, tzinfo=timezone.utc
    )
    result = await db.execute(
        select(func.count(Interview.id)).where(
            Interview.user_id == user_id,
            Interview.storage_path != "",
            Interview.created_at >= month_start,
        )
    )
    return result.scalar_one()


async def get_storage_used(db: AsyncSession, user_id: uuid.UUID) -> int:
    result = await db.execute(
        select(func.coalesce(func.sum(Interview.file_size_bytes), 0)).where(
            Interview.user_id == user_id
        )
    )
    return int(result.scalar_one())


async def require_plan_capacity(
    db: AsyncSession, user: User, action: PlanAction, *, file_size_bytes: int = 0
) -> None:
    """Raise 402 if `action` would exceed the plan of the workspace it runs in.

    Off unless ENFORCE_PLAN_LIMITS is set: there is no way to change plan inside
    the app yet, so a self-hosted user who hit a limit would be stuck.
    """
    if not get_settings().enforce_plan_limits:
        return

    limits = get_plan_limits(user.plan)
    problem = None
    if action == PlanAction.upload:
        uploads = await count_uploads_this_month(db, user.id)
        used = await get_storage_used(db, user.id)
        if uploads >= limits["interviews_per_month"]:
            problem = f"{limits['interviews_per_month']} interview uploads this month"
        elif used + file_size_bytes > limits["storage_bytes"]:
            problem = f"{limits['storage_bytes'] // (1024 * 1024):,} MB of storage"
    else:
        result = await db.execute(
            select(Usage.qa_queries_used).where(
                Usage.user_id == user.id,
                Usage.month == date.today().replace(day=1),
            )
        )
        if (result.scalar_one_or_none() or 0) >= limits["qa_queries_per_month"]:
            problem = f"{limits['qa_queries_per_month']} questions this month"

    if problem:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"This workspace has reached the {user.plan.value} plan's limit of {problem}.",
        )
