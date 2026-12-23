"""
Spec10x Backend — Cross-Interview Theme Synthesis

Groups insights into themes across all interviews for a user.
Uses fuzzy string matching to prevent duplicate themes.
"""

import logging
import re
import uuid
from datetime import datetime, timezone
from collections import defaultdict
from difflib import SequenceMatcher
from functools import lru_cache

from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Insight, Theme, ThemeAlias, ThemeStatus,
)

logger = logging.getLogger(__name__)


# ─── Stop Words & Normalization ──────────────────────────

# Words to strip when comparing theme similarity
STOP_WORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "in", "on", "for", "to", "with",
    "is", "are", "was", "were", "be", "been", "being",
    "it", "its", "this", "that", "these", "those",
    "has", "have", "had", "do", "does", "did",
    "about", "across", "around", "between", "through",
    # Generic words that add no theme-distinguishing value
    "analysis", "synthesis", "overview", "discussion", "summary",
    "feedback", "review", "insights", "general", "overall", "various",
    "customer", "user", "interview", "data", "information",
})

# The part of STOP_WORDS that only names an activity, never a subject
ACTIVITY_WORDS = frozenset({
    "analysis", "synthesis", "overview", "discussion", "summary", "review",
})

# Common suffix patterns to normalize (plural → singular, etc.)
SUFFIX_NORMALIZATIONS = [
    (r"ies$", "y"),      # categories → category
    (r"ves$", "f"),      # halves → half
    (r"ses$", "s"),      # analyses → analysis (rough)
    (r"s$", ""),          # features → feature
    (r"ing$", ""),        # onboarding → onboard (rough)
    (r"tion$", ""),       # communication → communica (rough)
    (r"ment$", ""),       # improvement → improve (rough)
]

_COMPILED_SUFFIX_NORMALIZATIONS = [
    (re.compile(pattern), replacement) for pattern, replacement in SUFFIX_NORMALIZATIONS
]
_WHITESPACE = re.compile(r"\s+")


def synthesis_lock_key(user_id: uuid.UUID) -> int:
    """Advisory-lock key for a user's synthesis, identical in every process.

    Must not use hash(): Python randomizes str hashes per process, so the API
    and the worker would take different locks and never exclude each other.
    Folded into the signed 63-bit range pg_advisory_xact_lock(bigint) takes.
    """
    return uuid.UUID(str(user_id)).int & 0x7FFF_FFFF_FFFF_FFFF


async def synthesize_themes(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> int:
    """
    Cluster insights into themes across all interviews for a user.

    Algorithm:
        1. Acquire advisory lock to prevent concurrent synthesis
        2. Fetch all insights with theme_suggestion for this user
        3. Normalize and group by theme_suggestion
        4. Fuzzy-match groups to merge near-duplicates  
        5. Match groups against existing themes (fuzzy)
        6. Create/update Theme records
        7. Calculate sentiment aggregation
        8. Mark new themes

    Returns:
        Number of active themes
    """
    logger.info(f"Running theme synthesis for user {user_id}")

    # ── Concurrency safety: acquire advisory lock ──
    # Use user_id hash as lock key to prevent parallel synthesis for same user
    lock_key = synthesis_lock_key(user_id)
    try:
        await db.execute(text(f"SELECT pg_advisory_xact_lock({lock_key})"))
        logger.debug(f"Acquired advisory lock {lock_key} for user {user_id}")
    except Exception as e:
        # Advisory locks may not be available in all environments (e.g., test DBs)
        logger.warning(f"Could not acquire advisory lock: {e}")

    # Fetch all non-dismissed, non-interviewer insights with theme suggestions
    stmt = (
        select(Insight)
        .where(
            Insight.user_id == user_id,
            Insight.is_dismissed == False,  # noqa: E712
            Insight.is_interviewer_voice == False,  # noqa: E712  — exclude interviewer's own statements
            Insight.theme_suggestion.isnot(None),
        )
    )
    result = await db.execute(stmt)
    insights = result.scalars().all()

    if not insights:
        logger.info("No insights found — marking existing themes as previous")
        existing_stmt = select(Theme).where(Theme.user_id == user_id)
        existing_result = await db.execute(existing_stmt)
        for theme in existing_result.scalars().all():
            theme.status = ThemeStatus.previous
            theme.mention_count = 0
            theme.sentiment_positive = 0.0
            theme.sentiment_negative = 0.0
            theme.sentiment_neutral = 0.0
        await db.flush()
        return 0

    logger.info(f"Found {len(insights)} insights to synthesize")
    logger.debug(f"Insights fetched: {[i.id for i in insights]}")

    # ── Step 1: Group insights by normalized theme suggestion ──
    raw_groups: dict[str, list[Insight]] = defaultdict(list)
    for insight in insights:
        if insight.theme_suggestion:
            key = _normalize_theme_name(insight.theme_suggestion)
            raw_groups[key].append(insight)
    
    logger.info(f"Grouped into {len(raw_groups)} raw theme suggestions")
    logger.debug(f"Raw groups: {[(k, [i.id for i in v]) for k, v in raw_groups.items()]}")

    # ── Step 2: Merge near-duplicate groups ──
    theme_groups = _merge_similar_groups(raw_groups)
    logger.info(f"Merged into {len(theme_groups)} unique themes")
    logger.debug(f"Merged groups: {[(k, [i.id for i in v]) for k, v in theme_groups.items()]}")

    # ── Step 3: Get existing themes for this user ──
    stmt = select(Theme).where(Theme.user_id == user_id)
    result = await db.execute(stmt)
    existing_themes_list = result.scalars().all()
    themes_by_id = {theme.id: theme for theme in existing_themes_list}
    alias_result = await db.execute(select(ThemeAlias).where(ThemeAlias.user_id == user_id))
    # Aliases first, so that a theme's own name wins over a merged one
    existing_themes: dict[str, Theme] = {
        alias.name_key: themes_by_id[alias.theme_id]
        for alias in alias_result.scalars().all()
    }
    existing_themes.update(
        {_normalize_theme_name(theme.name): theme for theme in existing_themes_list}
    )

    # ── Step 4: Assign every group to a theme ──
    # Several groups can end up in one theme (its own name and a merged one), so
    # collect them before computing numbers. Otherwise the last group's count
    # would replace the others'.
    insights_by_theme: dict[uuid.UUID, list[Insight]] = defaultdict(list)
    for theme_key, group_insights in theme_groups.items():
        matched_key = _find_matching_theme(theme_key, existing_themes)
        if matched_key:
            theme = existing_themes[matched_key]
        else:
            # Create new theme (even with 1 source), named by its most common
            # theme suggestion
            name_counts: dict[str, int] = defaultdict(int)
            for ins in group_insights:
                name_counts[ins.theme_suggestion] += 1
            theme = Theme(
                user_id=user_id,
                name=max(name_counts, key=name_counts.get),
                description=_generate_theme_description(group_insights),
                is_new=True,
            )
            db.add(theme)
            await db.flush()
            themes_by_id[theme.id] = theme
        existing_themes[theme_key] = theme
        insights_by_theme[theme.id].extend(group_insights)

    # ── Step 5: Update each theme from all of its insights ──
    for theme_id, theme_insights in insights_by_theme.items():
        theme = themes_by_id[theme_id]
        sentiments = [ins.sentiment for ins in theme_insights if ins.sentiment]
        positive = sentiments.count("positive") / max(len(sentiments), 1)
        negative = sentiments.count("negative") / max(len(sentiments), 1)

        theme.mention_count = len(theme_insights)
        theme.sentiment_positive = round(positive, 2)
        theme.sentiment_negative = round(negative, 2)
        theme.sentiment_neutral = round(1.0 - positive - negative, 2)
        theme.last_new_activity = datetime.now(timezone.utc)
        theme.status = ThemeStatus.active
        for ins in theme_insights:
            ins.theme_id = theme_id

    # Mark themes that have no insights anymore as "previous"
    for theme in existing_themes_list:
        if theme.id in insights_by_theme:
            continue
        own_name = {_normalize_theme_name(theme.name): theme}
        if not any(_find_matching_theme(key, own_name) for key in theme_groups):
            theme.status = ThemeStatus.previous

    themes_count = len(insights_by_theme)
    await db.flush()
    logger.info(f"Synthesis complete: {themes_count} active themes")
    return themes_count


async def merge_theme_names(db: AsyncSession, *, source: Theme, target: Theme) -> None:
    """Have `target` answer to `source`'s name, and to every name merged into
    `source` before."""
    result = await db.execute(
        select(ThemeAlias).where(ThemeAlias.user_id == target.user_id)
    )
    aliases = {alias.name_key: alias for alias in result.scalars().all()}
    for alias in aliases.values():
        if alias.theme_id == source.id:
            alias.theme_id = target.id

    name_key = _normalize_theme_name(source.name)
    if name_key in aliases:
        aliases[name_key].theme_id = target.id
    elif name_key != _normalize_theme_name(target.name):
        db.add(
            ThemeAlias(
                user_id=target.user_id,
                theme_id=target.id,
                name=source.name,
                name_key=name_key,
            )
        )
    await db.flush()


# ─── Normalization & Matching ────────────────────────────

@lru_cache(maxsize=4096)
def _normalize_theme_name(name: str) -> str:
    """Normalize a theme name for grouping.
    
    Applies: lowercase, strip, replace separators, remove stop words.
    """
    name = name.lower().strip()
    # Replace common separators
    name = name.replace("_", " ").replace("-", " ")
    # Remove extra whitespace
    name = _WHITESPACE.sub(" ", name).strip()
    # Remove stop words
    words = [w for w in name.split() if w not in STOP_WORDS]
    if not words:
        # Nothing but generic words. Keep the ones that say what it is about.
        words = [w for w in name.split() if w not in ACTIVITY_WORDS]
    return " ".join(words) if words else name


@lru_cache(maxsize=4096)
def _normalize_for_comparison(name: str) -> str:
    """Deeper normalization for fuzzy comparison — strips suffixes too."""
    normalized = _normalize_theme_name(name)
    words = normalized.split()
    stemmed = []
    for word in words:
        for pattern, replacement in _COMPILED_SUFFIX_NORMALIZATIONS:
            word = pattern.sub(replacement, word)
        if word:  # Don't add empty strings
            stemmed.append(word)
    return " ".join(stemmed)


# Threshold for considering two theme names as the same
SIMILARITY_THRESHOLD = 0.80

# Two words count as the same word (a typo or spelling variant) at or above this.
_WORD_MATCH_FLOOR = 0.85


# Theme names and titles reuse a small vocabulary, so most calls are repeats.
@lru_cache(maxsize=65536)
def _is_same_word(a: str, b: str) -> bool:
    """Spelling variants only. Opposites are often spelled almost alike
    ("active"/"inactive", "available"/"unavailable"), but real typos rarely hit
    the first letter, so that must agree."""
    if a == b:
        return True
    if a[:1] != b[:1] or 2 * min(len(a), len(b)) < _WORD_MATCH_FLOOR * (len(a) + len(b)):
        return False  # The lengths alone already rule out a high enough ratio
    return SequenceMatcher(None, a, b).ratio() >= _WORD_MATCH_FLOOR


def _similarity(a: str, b: str) -> float:
    """Calculate similarity between two normalized theme names; 0.0 when they
    are not variants of one name.

    They are variants only when one name contains the other as whole
    words, or when the names pair up word by word. Comparing whole strings let a
    long shared word outvote the one that differs ("Report Export" merged with
    "Report Import"), and a wrong merge mixes evidence for different problems.
    """
    if a == b:
        return 1.0

    # A long text can only match by containing the short name, which counts from
    # half its length up. Every word keeps at least one character plus a space,
    # so the word count alone rules out most ticket bodies cheaply.
    shorter_name, longer_name = sorted((a, b), key=len)
    if len(shorter_name) <= longer_name.count(" "):
        return 0.0

    # Try deep normalization
    a_deep = _normalize_for_comparison(a)
    b_deep = _normalize_for_comparison(b)
    if a_deep == b_deep:
        return 1.0
    
    # Check if one contains the other as whole words
    if f" {a_deep} " in f" {b_deep} " or f" {b_deep} " in f" {a_deep} ":
        # Shorter name is contained in longer — high similarity
        shorter = min(len(a_deep), len(b_deep))
        longer = max(len(a_deep), len(b_deep))
        if shorter > 0 and shorter / longer > 0.5:
            return 0.9
    
    # Compare words first: it settles most pairs without the slow full ratio.
    a_words, b_words = a_deep.split(), b_deep.split()
    if len(a_words) != len(b_words) or not all(map(_is_same_word, a_words, b_words)):
        return 0.0
    return SequenceMatcher(None, a_deep, b_deep).ratio()


def _merge_similar_groups(
    groups: dict[str, list],
) -> dict[str, list]:
    """Merge groups with similar theme names.
    
    Takes groups keyed by normalized theme name and merges any
    that are fuzzy-similar above the threshold.
    """
    keys = list(groups.keys())
    merged: dict[str, list] = {}
    used = set()

    for i, key_a in enumerate(keys):
        if key_a in used:
            continue
        
        # Start a new merged group
        merged_insights = list(groups[key_a])
        used.add(key_a)
        canonical_key = key_a
        
        # Look for similar groups to merge
        for j in range(i + 1, len(keys)):
            key_b = keys[j]
            if key_b in used:
                continue
            
            if _similarity(canonical_key, key_b) >= SIMILARITY_THRESHOLD:
                merged_insights.extend(groups[key_b])
                used.add(key_b)
                # Keep the shorter (more concise) key as canonical
                if len(key_b) < len(canonical_key):
                    canonical_key = key_b
        
        merged[canonical_key] = merged_insights

    return merged


def _find_matching_theme(
    group_key: str,
    existing_themes: dict[str, "Theme"],
) -> str | None:
    """Find an existing theme that matches a group key (exact or fuzzy).
    
    Returns the existing theme's key if found, None otherwise.
    """
    # Exact match first
    if group_key in existing_themes:
        return group_key
    
    # Fuzzy match
    best_match = None
    best_score = 0.0
    
    for existing_key in existing_themes:
        score = _similarity(group_key, existing_key)
        if score >= SIMILARITY_THRESHOLD and score > best_score:
            best_score = score
            best_match = existing_key
    
    return best_match


# ─── Description Generation ─────────────────────────────

def _generate_theme_description(insights: list) -> str:
    """Generate a short description for a theme based on its insights."""
    categories = defaultdict(int)
    for ins in insights:
        categories[ins.category.value if hasattr(ins.category, 'value') else ins.category] += 1

    parts = []
    if categories.get("pain_point"):
        parts.append(f"{categories['pain_point']} pain points")
    if categories.get("feature_request"):
        parts.append(f"{categories['feature_request']} feature requests")
    if categories.get("positive"):
        parts.append(f"{categories['positive']} positive mentions")
    if categories.get("suggestion"):
        parts.append(f"{categories['suggestion']} suggestions")

    unique_interviews = set(ins.interview_id for ins in insights)
    return (
        f"Theme with {len(insights)} mentions across "
        f"{len(unique_interviews)} interviews: {', '.join(parts)}."
    )
