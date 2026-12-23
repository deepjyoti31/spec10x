"""
Spec10x Backend — Billing & Usage API Routes

Tracks usage per user per month. Limits are enforced in services/billing_limits.py.
"""

import uuid
from datetime import date

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.database import get_db
from app.models import User, Usage
from app.schemas import UsageResponse
from app.services.billing_limits import (
    count_uploads_this_month,
    get_plan_limits,
    get_storage_used,
)

router = APIRouter(prefix="/api/billing", tags=["Billing"])

@router.get("/usage", response_model=UsageResponse)
async def get_usage(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get current month's usage for the authenticated user."""
    usage = await _get_or_create_usage(db, current_user.id)
    return usage


@router.get("/limits")
async def get_limits(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get plan limits and current usage."""
    # Monthly usage (QA queries)
    usage = await _get_or_create_usage(db, current_user.id)
    
    # Counted from the interviews themselves, the same way limits are enforced
    interviews_count = await count_uploads_this_month(db, current_user.id)
    storage_bytes_used = await get_storage_used(db, current_user.id)

    limits = get_plan_limits(current_user.plan)

    return {
        "plan": current_user.plan.value,
        "usage": {
            "interviews_uploaded": interviews_count,
            "qa_queries_used": usage.qa_queries_used,
            "storage_bytes_used": storage_bytes_used,
        },
        "limits": limits,
        "remaining": {
            "interviews": max(0, limits["interviews_per_month"] - interviews_count),
            "qa_queries": max(0, limits["qa_queries_per_month"] - usage.qa_queries_used),
            "storage_bytes": max(0, limits["storage_bytes"] - storage_bytes_used),
        },
    }



# ─── Usage Helpers (usable from other services) ─────────

async def increment_usage(
    db: AsyncSession,
    user_id: uuid.UUID,
    field: str,
    amount: int = 1,
) -> None:
    """
    Increment a usage counter for the current month.

    Args:
        db: Database session
        user_id: User ID
        field: One of 'interviews_uploaded', 'qa_queries_used', 'storage_bytes_used'
        amount: Amount to increment by
    """
    usage = await _get_or_create_usage(db, user_id)
    current = getattr(usage, field, 0)
    setattr(usage, field, current + amount)
    await db.flush()


async def _get_or_create_usage(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> Usage:
    """Get or create a usage record for the current month."""
    current_month = date.today().replace(day=1)

    stmt = select(Usage).where(
        Usage.user_id == user_id,
        Usage.month == current_month,
    )
    result = await db.execute(stmt)
    usage = result.scalar_one_or_none()

    if usage is None:
        usage = Usage(
            user_id=user_id,
            month=current_month,
        )
        db.add(usage)
        await db.flush()

    return usage
