"""
Spec10x Backend — Insights API Routes
"""

import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_scoped_user
from app.core.database import get_db
from app.models import User, Insight, Interview, Theme
from app.schemas import InsightResponse, InsightCreate, InsightUpdate
from app.services.signals import sync_interview_signals_for_interview

router = APIRouter(prefix="/api/insights", tags=["Insights"])


async def _get_owned_theme(db: AsyncSession, theme_id: uuid.UUID, user_id: uuid.UUID) -> Theme:
    theme = await db.get(Theme, theme_id)
    if theme is None or theme.user_id != user_id:
        raise HTTPException(status_code=404, detail="Theme not found")
    return theme


@router.post("", response_model=InsightResponse, status_code=status.HTTP_201_CREATED)
async def create_insight(
    request: InsightCreate,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Manually add an insight (user-created)."""
    interview = await db.get(Interview, request.interview_id)
    if interview is None or interview.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Interview not found")

    theme_name = None
    if request.theme_id is not None:
        theme = await _get_owned_theme(db, request.theme_id, current_user.id)
        theme_name = theme.name

    insight = Insight(
        user_id=current_user.id,
        interview_id=request.interview_id,
        category=request.category,
        title=request.title,
        quote=request.quote,
        quote_start_index=request.quote_start_index,
        quote_end_index=request.quote_end_index,
        theme_id=request.theme_id,
        is_manual=True,
        confidence=1.0,
        theme_suggestion=theme_name,
    )
    db.add(insight)
    await db.flush()
    await sync_interview_signals_for_interview(
        db,
        interview_id=insight.interview_id,
    )
    return insight


@router.patch("/{insight_id}", response_model=InsightResponse)
async def update_insight(
    insight_id: uuid.UUID,
    update: InsightUpdate,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Edit insight category, title, or theme assignment."""
    stmt = select(Insight).where(
        Insight.id == insight_id,
        Insight.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    insight = result.scalar_one_or_none()

    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")

    if update.category is not None:
        insight.category = update.category
    if update.title is not None:
        insight.title = update.title
    if "theme_id" in update.model_fields_set:
        if update.theme_id is None:
            insight.theme_id = None
            insight.theme_suggestion = None
        else:
            theme = await _get_owned_theme(db, update.theme_id, current_user.id)
            insight.theme_id = theme.id
            insight.theme_suggestion = theme.name

    await db.flush()
    await sync_interview_signals_for_interview(
        db,
        interview_id=insight.interview_id,
    )
    return insight


@router.delete("/{insight_id}", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_insight(
    insight_id: uuid.UUID,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Dismiss (soft-delete) an insight."""
    stmt = select(Insight).where(
        Insight.id == insight_id,
        Insight.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    insight = result.scalar_one_or_none()

    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")

    insight.is_dismissed = True
    await db.flush()
    await sync_interview_signals_for_interview(
        db,
        interview_id=insight.interview_id,
    )


@router.post("/{insight_id}/flag", response_model=InsightResponse)
async def flag_insight(
    insight_id: uuid.UUID,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Flag an insight as uncertain."""
    stmt = select(Insight).where(
        Insight.id == insight_id,
        Insight.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    insight = result.scalar_one_or_none()

    if not insight:
        raise HTTPException(status_code=404, detail="Insight not found")

    insight.is_flagged = not insight.is_flagged  # Toggle flag
    await db.flush()
    # Clearing the flag on an unverified quote lets specs cite it.
    await sync_interview_signals_for_interview(
        db,
        interview_id=insight.interview_id,
    )
    return insight
