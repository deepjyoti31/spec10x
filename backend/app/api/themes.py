"""
Spec10x Backend - Themes API routes.
"""

from collections import defaultdict
import uuid
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_scoped_user
from app.core.database import get_db
from app.models import (
    Interview,
    Signal,
    SourceType,
    Theme,
    ThemeMergeSuggestion,
    ThemeStatus,
    User,
)
from app.schemas import (
    BoardThemeCardResponse,
    ThemeExplorerCardResponse,
    ThemeDetailResponse,
    ThemeExplorerFiltersResponse,
    ThemeExplorerQuotePreviewResponse,
    ThemeExplorerResponse,
    ThemeExplorerSentimentResponse,
    ThemeExplorerSourceChipResponse,
    ThemeExplorerSummaryResponse,
    ThemeMergeRequest,
    ThemeMergeResultResponse,
    ThemeMergeSuggestionResponse,
    ThemeResponse,
    ThemeTrendsPageResponse,
    ThemeUpdate,
)
from app.services.signals import (
    TREND_WINDOW_DAYS,
    _parse_theme_match_id,
    build_source_breakdown,
    build_theme_score_map,
    calculate_score_change,
    calculate_theme_trend,
    ensure_signal_consistency,
    group_signals_by_theme,
    get_workspace_signals,
    is_voice_signal,
    refresh_external_signal_theme_matches,
    serialize_feed_signal,
    serialize_impact_breakdown,
    serialize_score_change,
    serialize_theme_trend,
)
from app.services.synthesis import merge_theme_names
from app.services.theme_grouping import (
    list_merge_suggestions,
    needs_merge_check,
    request_merge_check,
)

router = APIRouter(prefix="/api/themes", tags=["Themes"])

SOURCE_TYPE_ENUM_ORDER = (
    SourceType.interview,
    SourceType.support,
    SourceType.survey,
    SourceType.analytics,
)
SOURCE_TYPE_ORDER = ("interview", "support", "survey", "analytics")


def _sort_themes(
    *,
    themes: list[Theme],
    sort: str,
    score_map: dict[uuid.UUID, object],
) -> list[Theme]:
    if sort == "urgency":
        themes.sort(
            key=lambda theme: (
                score_map[theme.id].total,
                theme.updated_at,
                theme.created_at,
            ),
            reverse=True,
        )
    elif sort == "frequency":
        themes.sort(
            key=lambda theme: (theme.mention_count, theme.updated_at, theme.created_at),
            reverse=True,
        )
    elif sort == "sentiment":
        themes.sort(
            key=lambda theme: (
                theme.sentiment_negative,
                theme.mention_count,
                theme.updated_at,
            ),
            reverse=True,
        )
    elif sort == "recency":
        themes.sort(
            key=lambda theme: (theme.updated_at, theme.created_at),
            reverse=True,
        )
    return themes


def _get_theme_signals(
    *,
    theme: Theme,
    workspace_signals: list,
) -> list:
    return [
        signal
        for signal in workspace_signals
        if _parse_theme_match_id(signal.metadata_json) == theme.id
    ]


def _serialize_supporting_evidence(
    *,
    theme: Theme,
    theme_signals: list,
) -> list[dict]:
    theme_lookup = {theme.id: theme}
    grouped_signals: list[dict] = []
    for source_type in SOURCE_TYPE_ORDER:
        source_items = [
            serialize_feed_signal(
                signal,
                theme_lookup=theme_lookup,
            )
            for signal in sorted(
                theme_signals,
                key=lambda item: item.occurred_at,
                reverse=True,
            )
            if signal.source_type.value == source_type
        ]
        if not source_items:
            continue
        grouped_signals.append(
            {
                "source_type": source_type,
                "label": source_type.title(),
                "count": len(source_items),
                "items": source_items,
            }
        )
    return grouped_signals


def _filter_explorer_signals(
    *,
    workspace_signals: list[Signal],
    selected_sources: set[SourceType],
    date_from: date | None,
    date_to: date | None,
) -> list[Signal]:
    filtered_signals: list[Signal] = []
    for signal in workspace_signals:
        if selected_sources and signal.source_type not in selected_sources:
            continue
        signal_date = signal.occurred_at.date()
        if date_from is not None and signal_date < date_from:
            continue
        if date_to is not None and signal_date > date_to:
            continue
        filtered_signals.append(signal)
    return filtered_signals


def _build_theme_signal_map(
    *,
    themes: list[Theme],
    signals: list[Signal],
) -> dict[uuid.UUID, list[Signal]]:
    theme_ids = {theme.id for theme in themes}
    theme_signals: dict[uuid.UUID, list[Signal]] = defaultdict(list)
    for signal in signals:
        theme_id = _parse_theme_match_id(signal.metadata_json)
        if theme_id is None or theme_id not in theme_ids:
            continue
        theme_signals[theme_id].append(signal)
    return theme_signals


def _get_dominant_sentiment(theme: Theme) -> str:
    sentiment_pairs = (
        ("negative", theme.sentiment_negative),
        ("neutral", theme.sentiment_neutral),
        ("positive", theme.sentiment_positive),
    )
    return max(sentiment_pairs, key=lambda item: item[1])[0]


def _theme_matches_explorer_filters(
    *,
    theme: Theme,
    theme_signals: list[Signal],
    sentiment_filter: str | None,
    has_signal_filters: bool,
) -> bool:
    if sentiment_filter and _get_dominant_sentiment(theme) != sentiment_filter:
        return False
    if has_signal_filters and not theme_signals:
        return False
    return True


def _serialize_quote_previews(
    *,
    theme_signals: list[Signal],
) -> list[ThemeExplorerQuotePreviewResponse]:
    previews: list[ThemeExplorerQuotePreviewResponse] = []
    for signal in sorted(
        theme_signals,
        key=lambda item: (item.occurred_at, item.created_at),
        reverse=True,
    )[:2]:
        serialized_signal = serialize_feed_signal(signal, theme_lookup={})
        previews.append(
            ThemeExplorerQuotePreviewResponse(
                id=serialized_signal["id"],
                excerpt=serialized_signal["excerpt"],
                author_or_speaker=serialized_signal["author_or_speaker"],
                source_label=serialized_signal["source_label"],
                occurred_at=serialized_signal["occurred_at"],
            )
        )
    return previews


def _serialize_theme_explorer_card(
    *,
    theme: Theme,
    theme_signals: list[Signal],
    score: float,
) -> ThemeExplorerCardResponse:
    return ThemeExplorerCardResponse(
        id=theme.id,
        name=theme.name,
        is_new=theme.is_new,
        impact_score=score,
        mention_count=len(theme_signals) if theme_signals else theme.mention_count,
        sentiment=ThemeExplorerSentimentResponse(
            positive=theme.sentiment_positive,
            neutral=theme.sentiment_neutral,
            negative=theme.sentiment_negative,
        ),
        source_chips=[
            ThemeExplorerSourceChipResponse(**source_chip)
            for source_chip in build_source_breakdown(theme_signals)
        ],
        quote_previews=_serialize_quote_previews(theme_signals=theme_signals),
        trend=serialize_theme_trend(
            calculate_theme_trend(theme_id=theme.id, signals=theme_signals)
        ),
    )


@router.get("", response_model=list[ThemeResponse])
async def list_themes(
    sort: str = Query("urgency", pattern="^(urgency|frequency|sentiment|recency)$"),
    status_filter: str = Query("active", alias="status"),
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """List all themes for the current user."""
    workspace = await ensure_signal_consistency(
        db,
        user_id=current_user.id,
    )

    stmt = select(Theme).where(Theme.user_id == current_user.id)
    if status_filter:
        stmt = stmt.where(Theme.status == status_filter)

    result = await db.execute(stmt)
    themes = list(result.scalars().all())
    if not themes:
        return []

    workspace_signals = await get_workspace_signals(
        db,
        workspace_id=workspace.id,
    )
    score_map = build_theme_score_map(themes=themes, signals=workspace_signals)

    for theme in themes:
        setattr(theme, "impact_score", score_map[theme.id].total)

    return _sort_themes(
        themes=themes,
        sort=sort,
        score_map=score_map,
    )


@router.get("/board", response_model=list[BoardThemeCardResponse])
async def get_theme_board(
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Return ranked theme cards for the Sprint 6 priority board."""
    workspace = await ensure_signal_consistency(
        db,
        user_id=current_user.id,
    )
    result = await db.execute(
        select(Theme).where(
            Theme.user_id == current_user.id,
            Theme.status == ThemeStatus.active,
        )
    )
    themes = list(result.scalars().all())
    if not themes:
        return []

    workspace_signals = await get_workspace_signals(
        db,
        workspace_id=workspace.id,
    )
    score_map = build_theme_score_map(themes=themes, signals=workspace_signals)
    ordered_themes = _sort_themes(
        themes=themes,
        sort="urgency",
        score_map=score_map,
    )

    signals_by_theme = group_signals_by_theme(workspace_signals)
    payload: list[dict] = []
    for theme in ordered_themes:
        theme_signals = signals_by_theme.get(theme.id, [])
        theme_lookup = {theme.id: theme}
        evidence_preview = [
            serialize_feed_signal(signal, theme_lookup=theme_lookup)
            for signal in sorted(
                theme_signals,
                key=lambda item: item.occurred_at,
                reverse=True,
            )[:2]
        ]
        card_payload = ThemeResponse.model_validate(
            theme,
            from_attributes=True,
        ).model_dump()
        card_payload["impact_score"] = score_map[theme.id].total
        card_payload["impact_breakdown"] = serialize_impact_breakdown(score_map[theme.id])
        card_payload["source_breakdown"] = build_source_breakdown(theme_signals)
        card_payload["evidence_preview"] = evidence_preview
        card_payload["trend"] = serialize_theme_trend(
            calculate_theme_trend(theme_id=theme.id, signals=theme_signals)
        )
        card_payload["score_change"] = serialize_score_change(
            calculate_score_change(theme_id=theme.id, signals=theme_signals)
        )
        payload.append(card_payload)

    return payload


@router.get("/explorer", response_model=ThemeExplorerResponse)
async def get_theme_explorer(
    sort: str = Query("urgency", pattern="^(urgency|frequency|sentiment|recency)$"),
    source: list[SourceType] = Query(default=[]),
    sentiment: str | None = Query(default=None, pattern="^(negative|positive|neutral)$"),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    selected_theme_id: uuid.UUID | None = Query(default=None),
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Return a filter-aware theme explorer payload for the redesigned Insights page."""
    workspace = await ensure_signal_consistency(
        db,
        user_id=current_user.id,
    )

    themes_result = await db.execute(select(Theme).where(Theme.user_id == current_user.id))
    all_themes = list(themes_result.scalars().all())

    interviews_result = await db.execute(
        select(Interview).where(Interview.user_id == current_user.id)
    )
    interviews = list(interviews_result.scalars().all())

    workspace_signals = await get_workspace_signals(
        db,
        workspace_id=workspace.id,
    )
    available_source_types = [
        source_type.value
        for source_type in SOURCE_TYPE_ENUM_ORDER
        if any(signal.source_type == source_type for signal in workspace_signals)
    ]

    selected_sources = set(source)
    filtered_signals = _filter_explorer_signals(
        workspace_signals=workspace_signals,
        selected_sources=selected_sources,
        date_from=date_from,
        date_to=date_to,
    )
    theme_signal_map = _build_theme_signal_map(
        themes=all_themes,
        signals=filtered_signals,
    )
    score_map = build_theme_score_map(
        themes=all_themes,
        signals=filtered_signals,
    )
    has_signal_filters = bool(selected_sources or date_from is not None or date_to is not None)

    active_themes = _sort_themes(
        themes=[
            theme
            for theme in all_themes
            if theme.status == ThemeStatus.active
            and _theme_matches_explorer_filters(
                theme=theme,
                theme_signals=theme_signal_map.get(theme.id, []),
                sentiment_filter=sentiment,
                has_signal_filters=has_signal_filters,
            )
        ],
        sort=sort,
        score_map=score_map,
    )
    previous_themes = _sort_themes(
        themes=[
            theme
            for theme in all_themes
            if theme.status == ThemeStatus.previous
            and _theme_matches_explorer_filters(
                theme=theme,
                theme_signals=theme_signal_map.get(theme.id, []),
                sentiment_filter=sentiment,
                has_signal_filters=has_signal_filters,
            )
        ],
        sort=sort,
        score_map=score_map,
    )

    serialized_active_themes = [
        _serialize_theme_explorer_card(
            theme=theme,
            theme_signals=theme_signal_map.get(theme.id, []),
            score=score_map[theme.id].total,
        )
        for theme in active_themes
    ]
    serialized_previous_themes = [
        _serialize_theme_explorer_card(
            theme=theme,
            theme_signals=theme_signal_map.get(theme.id, []),
            score=score_map[theme.id].total,
        )
        for theme in previous_themes
    ]

    default_theme_id = None
    available_theme_ids = {theme.id for theme in [*active_themes, *previous_themes]}
    if selected_theme_id and selected_theme_id in available_theme_ids:
        default_theme_id = selected_theme_id
    elif active_themes:
        default_theme_id = active_themes[0].id
    elif previous_themes:
        default_theme_id = previous_themes[0].id

    visible_theme_ids = {theme.id for theme in [*active_themes, *previous_themes]}
    visible_signals = [
        signal
        for signal in filtered_signals
        if _parse_theme_match_id(signal.metadata_json) in visible_theme_ids
    ]
    interview_ids = {
        str((signal.metadata_json or {}).get("interview_id"))
        for signal in visible_signals
        if (signal.metadata_json or {}).get("interview_id")
    }

    has_any_data = bool(all_themes or workspace_signals or interviews)
    empty_reason = None
    if not has_any_data:
        empty_reason = "no_data"
    elif not serialized_active_themes and not serialized_previous_themes:
        empty_reason = "no_matches"

    return ThemeExplorerResponse(
        summary=ThemeExplorerSummaryResponse(
            interviews_count=len(interview_ids),
            signals_count=len(visible_signals),
            active_themes_count=len(serialized_active_themes),
        ),
        filters=ThemeExplorerFiltersResponse(
            sort=sort,
            sources=[item.value for item in source],
            sentiment=sentiment,
            date_from=date_from,
            date_to=date_to,
            selected_theme_id=selected_theme_id,
            available_source_types=available_source_types,
        ),
        default_selected_theme_id=default_theme_id,
        active_themes=serialized_active_themes,
        previous_themes=serialized_previous_themes,
        empty_reason=empty_reason,
    )


TRENDS_WEEKS = 8


@router.get("/trends", response_model=ThemeTrendsPageResponse)
async def get_theme_trends(
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Weekly voice-signal volume per active theme for the /trends page (v0.8).

    Reuses the v0.52 trend definition: direction comes from
    `calculate_theme_trend`'s 14-day windows, and metric windows never count
    toward volume (`is_voice_signal`).
    """
    workspace = await ensure_signal_consistency(db, user_id=current_user.id)
    result = await db.execute(
        select(Theme).where(
            Theme.user_id == current_user.id,
            Theme.status == ThemeStatus.active,
        )
    )
    themes = list(result.scalars().all())
    workspace_signals = await get_workspace_signals(db, workspace_id=workspace.id)

    now = datetime.now(timezone.utc)
    week = timedelta(days=7)
    # Rolling 7-day buckets ending now; oldest first
    bucket_starts = [now - week * (TRENDS_WEEKS - i) for i in range(TRENDS_WEEKS)]

    signals_by_theme = group_signals_by_theme(workspace_signals)
    score_map = build_theme_score_map(themes=themes, signals=workspace_signals)

    trend_themes = []
    for theme in themes:
        weekly_counts = [0] * TRENDS_WEEKS
        theme_signals = signals_by_theme.get(theme.id, [])
        for signal in theme_signals:
            if not is_voice_signal(signal):
                continue
            occurred_at = signal.occurred_at
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)
            for index, bucket_start in enumerate(bucket_starts):
                if bucket_start < occurred_at <= bucket_start + week:
                    weekly_counts[index] += 1
                    break

        trend = calculate_theme_trend(theme_id=theme.id, signals=theme_signals)
        trend_themes.append(
            {
                "id": theme.id,
                "name": theme.name,
                "direction": trend.direction,
                "recent_count": trend.recent_count,
                "previous_count": trend.previous_count,
                "impact_score": score_map[theme.id].total,
                "priority_state": theme.priority_state,
                "weekly_counts": weekly_counts,
            }
        )

    trend_themes.sort(key=lambda item: item["impact_score"], reverse=True)

    return ThemeTrendsPageResponse(
        window_days=TREND_WINDOW_DAYS,
        weeks=[bucket_start.date() for bucket_start in bucket_starts],
        themes=trend_themes,
        has_data=bool(themes and workspace_signals),
    )


@router.get("/merge-suggestions", response_model=list[ThemeMergeSuggestionResponse])
async def get_merge_suggestions(
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Pairs of themes that seem to be the same problem. Accept one with the
    normal merge endpoint. If the themes changed since the last check, a new one
    is queued and its results show up on a later request."""
    if await needs_merge_check(db, user=current_user):
        await request_merge_check(current_user.id, delay=timedelta(seconds=5))
    return await list_merge_suggestions(db, user_id=current_user.id)


@router.post("/merge-suggestions/{suggestion_id}/dismiss", status_code=204)
async def dismiss_merge_suggestion(
    suggestion_id: uuid.UUID,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Keep the two themes apart. This pair is not suggested again."""
    result = await db.execute(
        select(ThemeMergeSuggestion).where(
            ThemeMergeSuggestion.id == suggestion_id,
            ThemeMergeSuggestion.user_id == current_user.id,
        )
    )
    suggestion = result.scalar_one_or_none()
    if suggestion is None:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    suggestion.is_dismissed = True
    await db.flush()


@router.get("/{theme_id}", response_model=ThemeDetailResponse)
async def get_theme(
    theme_id: uuid.UUID,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Get theme detail with source-aware evidence and score breakdown."""
    workspace = await ensure_signal_consistency(
        db,
        user_id=current_user.id,
    )
    stmt = (
        select(Theme)
        .where(
            Theme.id == theme_id,
            Theme.user_id == current_user.id,
        )
        .options(
            selectinload(Theme.sub_themes),
            selectinload(Theme.insights),
        )
    )
    result = await db.execute(stmt)
    theme = result.scalar_one_or_none()

    if not theme:
        raise HTTPException(status_code=404, detail="Theme not found")

    workspace_signals = await get_workspace_signals(
        db,
        workspace_id=workspace.id,
    )
    theme_signals = _get_theme_signals(
        theme=theme,
        workspace_signals=workspace_signals,
    )
    score_result = build_theme_score_map(
        themes=[theme],
        signals=workspace_signals,
    )[theme.id]

    payload = ThemeDetailResponse.model_validate(
        theme,
        from_attributes=True,
    ).model_dump()
    payload["impact_score"] = score_result.total
    payload["impact_breakdown"] = serialize_impact_breakdown(score_result)
    payload["source_breakdown"] = build_source_breakdown(theme_signals)
    payload["supporting_evidence"] = _serialize_supporting_evidence(
        theme=theme,
        theme_signals=theme_signals,
    )
    payload["trend"] = serialize_theme_trend(
        calculate_theme_trend(theme_id=theme.id, signals=workspace_signals)
    )
    payload["score_change"] = serialize_score_change(
        calculate_score_change(theme_id=theme.id, signals=workspace_signals)
    )
    return payload


@router.patch("/{theme_id}", response_model=ThemeResponse)
async def update_theme(
    theme_id: uuid.UUID,
    update: ThemeUpdate,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Rename a theme or update its priority state."""
    stmt = (
        select(Theme)
        .where(
            Theme.id == theme_id,
            Theme.user_id == current_user.id,
        )
        .options(selectinload(Theme.insights))
    )
    result = await db.execute(stmt)
    theme = result.scalar_one_or_none()

    if not theme:
        raise HTTPException(status_code=404, detail="Theme not found")

    needs_match_refresh = False
    if update.name is not None:
        name = update.name.strip()
        if not name:
            # Synthesis ignores blank theme suggestions, so a blank name would
            # orphan every insight and drop the theme on the next run.
            raise HTTPException(status_code=422, detail="Theme name cannot be empty")
        theme.name = name
        for insight in theme.insights:
            insight.theme_suggestion = name
        needs_match_refresh = True

    if update.priority_state is not None:
        theme.priority_state = update.priority_state

    if update.comment is not None:
        theme.comment = update.comment

    await db.flush()
    if needs_match_refresh:
        await refresh_external_signal_theme_matches(
            db,
            user_id=current_user.id,
        )
    return theme


@router.post("/{theme_id}/merge", response_model=ThemeMergeResultResponse)
async def merge_theme(
    theme_id: uuid.UUID,
    body: ThemeMergeRequest,
    current_user: User = Depends(get_scoped_user),
    db: AsyncSession = Depends(get_db),
):
    """Merge `source_theme_id` into `theme_id`, preserving all evidence and insight history."""
    if theme_id == body.source_theme_id:
        raise HTTPException(status_code=422, detail="Cannot merge a theme into itself")

    stmt = (
        select(Theme)
        .where(
            Theme.id.in_([theme_id, body.source_theme_id]),
            Theme.user_id == current_user.id,
        )
        .options(
            selectinload(Theme.insights),
            selectinload(Theme.sub_themes),
        )
    )
    result = await db.execute(stmt)
    themes_by_id = {theme.id: theme for theme in result.scalars().all()}

    target_theme = themes_by_id.get(theme_id)
    source_theme = themes_by_id.get(body.source_theme_id)
    if target_theme is None or source_theme is None:
        raise HTTPException(status_code=404, detail="Theme not found")

    merged_insight_count = len(source_theme.insights)
    merged_sub_theme_count = len(source_theme.sub_themes)

    for insight in list(source_theme.insights):
        insight.theme = target_theme
        insight.theme_suggestion = target_theme.name

    for sub_theme in list(source_theme.sub_themes):
        sub_theme.theme = target_theme

    target_theme.mention_count = target_theme.mention_count + source_theme.mention_count
    target_theme.is_new = target_theme.is_new or source_theme.is_new
    if source_theme.last_new_activity and (
        target_theme.last_new_activity is None
        or source_theme.last_new_activity > target_theme.last_new_activity
    ):
        target_theme.last_new_activity = source_theme.last_new_activity

    await merge_theme_names(db, source=source_theme, target=target_theme)
    await db.flush()
    await db.delete(source_theme)
    await db.flush()
    await db.refresh(
        target_theme,
        attribute_names=[
            "mention_count",
            "is_new",
            "last_new_activity",
            "updated_at",
            "insights",
            "sub_themes",
        ],
    )

    await refresh_external_signal_theme_matches(db, user_id=current_user.id)

    workspace = await ensure_signal_consistency(db, user_id=current_user.id)
    workspace_signals = await get_workspace_signals(db, workspace_id=workspace.id)
    theme_signals = _get_theme_signals(theme=target_theme, workspace_signals=workspace_signals)
    score_result = build_theme_score_map(
        themes=[target_theme],
        signals=workspace_signals,
    )[target_theme.id]

    payload = ThemeDetailResponse.model_validate(
        target_theme,
        from_attributes=True,
    ).model_dump()
    payload["impact_score"] = score_result.total
    payload["impact_breakdown"] = serialize_impact_breakdown(score_result)
    payload["source_breakdown"] = build_source_breakdown(theme_signals)
    payload["supporting_evidence"] = _serialize_supporting_evidence(
        theme=target_theme,
        theme_signals=theme_signals,
    )
    payload["trend"] = serialize_theme_trend(
        calculate_theme_trend(theme_id=target_theme.id, signals=workspace_signals)
    )
    payload["score_change"] = serialize_score_change(
        calculate_score_change(theme_id=target_theme.id, signals=workspace_signals)
    )

    return ThemeMergeResultResponse(
        target_theme=payload,
        merged_insight_count=merged_insight_count,
        merged_sub_theme_count=merged_sub_theme_count,
    )
