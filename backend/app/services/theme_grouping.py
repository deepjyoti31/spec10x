"""
Finds themes that mean the same thing under different names.

Synthesis only merges names whose words correspond, so "Pricing Concerns" and
"Too Expensive" stay two themes and split their evidence. A model can tell they
are one problem, but merging cannot be undone, so it only suggests: a person
accepts or dismisses each pair. An accepted merge leaves an alias behind (see
synthesis.merge_theme_names), so the same name is not split off again.

One model call covers a whole workspace, and only when its themes changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta

from google import genai
from google.genai import types
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.models import Insight, Spec, Theme, ThemeMergeSuggestion, ThemeStatus, User
from app.prompts.theme_grouping import OUTPUT_SCHEMA, SYSTEM_PROMPT, USER_PROMPT_TEMPLATE
from app.services.sources import get_or_create_default_workspace

logger = logging.getLogger(__name__)

# Most-mentioned themes considered at once, and examples shown for each
MAX_THEMES = 200
EXAMPLES_PER_THEME = 3
EXAMPLE_CHARS = 160
MAX_REASON_CHARS = 200

_GCP_PROJECT_PLACEHOLDER = "your-gcp-project-id"


@dataclass(slots=True)
class ThemeSample:
    name: str
    examples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ThemeGroup:
    members: list[int]  # positions in the list of samples
    reason: str


# ─── The model call ──────────────────────────────────────


def _parse_groups(raw_groups, theme_count: int) -> list[ThemeGroup]:
    """Keep only usable groups: known themes, at least two of them, and no theme
    in more than one group."""
    groups: list[ThemeGroup] = []
    grouped: set[int] = set()
    for raw in raw_groups or []:
        if not isinstance(raw, dict):
            continue
        members: list[int] = []
        for value in raw.get("themes") or []:
            try:
                position = int(value) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= position < theme_count and position not in grouped | set(members):
                members.append(position)
        if len(members) < 2:
            continue
        grouped.update(members)
        reason = " ".join(str(raw.get("reason") or "").split())[:MAX_REASON_CHARS]
        groups.append(ThemeGroup(members=members, reason=reason))
    return groups


def propose_groups(samples: list[ThemeSample]) -> list[ThemeGroup]:
    """One model call: which of these themes are the same customer problem?"""
    themes_block = "\n\n".join(
        "\n".join(
            [f"{number}. {sample.name}"]
            + [f'   - "{" ".join(text.split())[:EXAMPLE_CHARS]}"' for text in sample.examples]
        )
        for number, sample in enumerate(samples, start=1)
    )
    settings = get_settings()
    client = genai.Client(
        vertexai=True,
        project=settings.gcp_project_id,
        location=settings.gcp_location,
    )
    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=USER_PROMPT_TEMPLATE.format(themes_block=themes_block),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=OUTPUT_SCHEMA,
            temperature=0.0,
            system_instruction=SYSTEM_PROMPT,
        ),
    )
    return _parse_groups(json.loads(response.text).get("groups"), len(samples))


# ─── Suggestions for a workspace ─────────────────────────


async def _load_themes(db: AsyncSession, user_id: uuid.UUID) -> list[Theme]:
    result = await db.execute(
        select(Theme)
        .where(Theme.user_id == user_id, Theme.status == ThemeStatus.active)
        .order_by(Theme.mention_count.desc(), Theme.id)
        .limit(MAX_THEMES)
    )
    return list(result.scalars().all())


def _fingerprint(themes: Iterable[Theme]) -> str:
    names = sorted((str(theme.id), theme.name) for theme in themes)
    return hashlib.sha256(repr(names).encode("utf-8")).hexdigest()


async def _load_examples(
    db: AsyncSession, theme_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    """The latest customer quotes of each theme."""
    ranked = (
        select(
            Insight.theme_id,
            Insight.quote,
            func.row_number()
            .over(partition_by=Insight.theme_id, order_by=Insight.created_at.desc())
            .label("position"),
        )
        .where(
            Insight.theme_id.in_(theme_ids),
            Insight.is_dismissed.is_(False),
            Insight.is_interviewer_voice.is_(False),
        )
        .subquery()
    )
    result = await db.execute(
        select(ranked.c.theme_id, ranked.c.quote).where(
            ranked.c.position <= EXAMPLES_PER_THEME
        )
    )
    examples: dict[uuid.UUID, list[str]] = {}
    for theme_id, quote in result.all():
        examples.setdefault(theme_id, []).append(quote)
    return examples


async def _themes_with_specs(
    db: AsyncSession, theme_ids: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    result = await db.execute(
        select(Spec.theme_id).where(Spec.theme_id.in_(list(theme_ids))).distinct()
    )
    return set(result.scalars().all())


def _keep_first(themes: list[Theme], with_specs: set[uuid.UUID]) -> list[Theme]:
    """The theme to keep comes first. One with specs wins, because a spec loses
    its outcome readout when its theme is merged away. Then the most mentioned."""
    return sorted(
        themes,
        key=lambda theme: (
            theme.id not in with_specs,
            -theme.mention_count,
            theme.created_at,
            theme.id,
        ),
    )


async def refresh_merge_suggestions(user_id: uuid.UUID) -> bool:
    """Check a workspace's themes for duplicates and replace its open suggestions.
    Returns False without a model call if the themes were checked before."""
    async with get_session_factory()() as db:
        user = await db.get(User, user_id)
        if user is None:
            return False
        workspace = await get_or_create_default_workspace(db, user)
        themes = await _load_themes(db, user_id)
        fingerprint = _fingerprint(themes)
        if workspace.merge_check_fingerprint == fingerprint:
            return False
        examples = await _load_examples(db, [theme.id for theme in themes])
        # Ends the transaction: the model call below takes seconds.
        await db.commit()

    groups: list[ThemeGroup] = []
    if len(themes) >= 2:
        samples = [
            ThemeSample(name=theme.name, examples=examples.get(theme.id, []))
            for theme in themes
        ]
        groups = await asyncio.to_thread(propose_groups, samples)

    async with get_session_factory()() as db:
        # Themes may have been merged or deleted while the model was thinking.
        current = {theme.id: theme for theme in await _load_themes(db, user_id)}
        with_specs = await _themes_with_specs(db, current)
        rows = []
        for group in groups:
            members = [
                current[themes[position].id]
                for position in group.members
                if themes[position].id in current
            ]
            if len(members) < 2:
                continue
            keep, *others = _keep_first(members, with_specs)
            for other in others:
                first, second = sorted((keep.id, other.id))
                rows.append(
                    {
                        "id": uuid.uuid4(),
                        "user_id": user_id,
                        "theme_a_id": first,
                        "theme_b_id": second,
                        "reason": group.reason,
                        "is_dismissed": False,
                    }
                )

        await db.execute(
            delete(ThemeMergeSuggestion).where(
                ThemeMergeSuggestion.user_id == user_id,
                ThemeMergeSuggestion.is_dismissed.is_(False),
            )
        )
        if rows:
            # A pair that is still stored was dismissed, and stays that way.
            await db.execute(
                insert(ThemeMergeSuggestion)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_theme_merge_suggestions_pair")
            )
        user = await db.get(User, user_id)
        if user is not None:
            workspace = await get_or_create_default_workspace(db, user)
            workspace.merge_check_fingerprint = fingerprint
        await db.commit()

    logger.info(f"Checked {len(themes)} themes for duplicates: {len(rows)} suggestion(s)")
    return True


async def list_merge_suggestions(db: AsyncSession, *, user_id: uuid.UUID) -> list[dict]:
    result = await db.execute(
        select(ThemeMergeSuggestion)
        .where(
            ThemeMergeSuggestion.user_id == user_id,
            ThemeMergeSuggestion.is_dismissed.is_(False),
        )
        .order_by(ThemeMergeSuggestion.created_at, ThemeMergeSuggestion.id)
    )
    suggestions = list(result.scalars().all())
    theme_ids = {tid for item in suggestions for tid in (item.theme_a_id, item.theme_b_id)}
    if not theme_ids:
        return []
    themes_result = await db.execute(
        select(Theme).where(Theme.id.in_(theme_ids), Theme.status == ThemeStatus.active)
    )
    themes = {theme.id: theme for theme in themes_result.scalars().all()}
    with_specs = await _themes_with_specs(db, theme_ids)

    payload = []
    for item in suggestions:
        if item.theme_a_id not in themes or item.theme_b_id not in themes:
            continue
        target, source = _keep_first(
            [themes[item.theme_a_id], themes[item.theme_b_id]], with_specs
        )
        payload.append(
            {
                "id": item.id,
                "reason": item.reason,
                "target": target,
                "source": source,
                "source_has_specs": source.id in with_specs,
            }
        )
    # The merges that move the most evidence first
    payload.sort(
        key=lambda item: item["target"].mention_count + item["source"].mention_count,
        reverse=True,
    )
    return payload


# ─── Scheduling ──────────────────────────────────────────


async def request_merge_check(user_id: uuid.UUID, *, delay: timedelta) -> None:
    """Queue a duplicate check, at most one per workspace. Never raises: this is
    an extra, and must not fail the interview or page load that asked for it."""
    if get_settings().gcp_project_id in ("", _GCP_PROJECT_PLACEHOLDER):
        return
    try:
        # Lazy import: app.api.interviews owns the shared arq pool.
        from app.api.interviews import _get_arq_pool

        pool = await _get_arq_pool()
        await pool.enqueue_job(
            "suggest_theme_merges_job",
            str(user_id),
            _job_id=f"suggest-theme-merges:{user_id}",
            _defer_by=delay,
            _queue_name="spec10x:jobs",
        )
    except Exception:
        logger.exception(f"Could not queue a duplicate-theme check for user {user_id}")


async def needs_merge_check(db: AsyncSession, *, user: User) -> bool:
    workspace = await get_or_create_default_workspace(db, user)
    return workspace.merge_check_fingerprint != _fingerprint(
        await _load_themes(db, user.id)
    )
