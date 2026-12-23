"""
Theme names merge only when they mean the same words, tickets match whole words,
and page loads re-match signals only when something changed.
"""

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

import app.services.signals as signals_module
from app.connectors.base import NormalizedSignal
from app.models import Signal, SignalKind, SignalStatus, SourceType, Theme, ThemeStatus, User
from app.services.signals import ensure_signal_consistency, match_signal_to_themes
from app.services.sources import get_or_create_default_workspace
from app.services.synthesis import SIMILARITY_THRESHOLD, _normalize_theme_name, _similarity


def _score(a: str, b: str) -> float:
    return _similarity(_normalize_theme_name(a), _normalize_theme_name(b))


@pytest.mark.parametrize(
    "a, b",
    [
        ("Report Export", "Report Import"),
        ("Mobile Login", "Mobile Logout"),
        ("Onboarding", "Offboarding"),
        ("Active Accounts", "Inactive Accounts"),
        ("Available Seats", "Unavailable Seats"),
        ("File Upload Speed", "File Download Speed"),
    ],
)
def test_different_problems_stay_apart(a, b):
    assert _score(a, b) < SIMILARITY_THRESHOLD


@pytest.mark.parametrize(
    "a, b",
    [
        ("Report Export", "Report Exports"),
        ("Search Performance", "Search Performence"),
        ("User Permissions", "User Permission Settings"),
        ("Pricing Feedback", "Pricing Overview"),
    ],
)
def test_variants_of_one_name_still_merge(a, b):
    assert _score(a, b) >= SIMILARITY_THRESHOLD


def _matches(theme_name: str, text: str) -> bool:
    theme = Theme(id=uuid.uuid4(), name=theme_name, mention_count=1)
    ticket = NormalizedSignal(
        external_id="1",
        source_record_type="ticket",
        signal_kind="ticket",
        occurred_at=datetime.now(timezone.utc),
        title="Help",
        content_text=text,
    )
    return match_signal_to_themes(ticket, [theme]).theme_id == theme.id


@pytest.mark.parametrize(
    "theme, text, expected",
    [
        ("UI", "I require a rebuild of my quilt order", False),
        ("UI", "The UI is confusing", True),
        ("Port Setup", "Your support setup is fine", False),
        ("Report Export", "Report exporting fails every time", True),
        ("Integrations", "None of the integrations work", True),
    ],
)
def test_tickets_match_whole_words(theme, text, expected):
    assert _matches(theme, text) is expected


@pytest.mark.asyncio
async def test_signals_are_rematched_only_when_something_changed(db_session):
    tag = uuid.uuid4().hex[:8]
    user = User(firebase_uid=f"fp-{tag}", email=f"fp-{tag}@spec10xtest.com", name="FP")
    db_session.add(user)
    await db_session.commit()
    workspace = await get_or_create_default_workspace(db_session, user)

    def ticket(text):
        return Signal(
            workspace_id=workspace.id,
            source_type=SourceType.support,
            provider="zendesk",
            signal_kind=SignalKind.ticket,
            occurred_at=datetime.now(timezone.utc),
            content_text=text,
            status=SignalStatus.active,
        )

    first = ticket("quartzline exports are slow")
    db_session.add(first)
    await db_session.commit()

    real = signals_module.refresh_external_signal_theme_matches
    calls = 0

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await real(*args, **kwargs)

    async def read() -> int:
        nonlocal calls
        calls = 0
        await ensure_signal_consistency(db_session, user_id=user.id)
        await db_session.commit()
        return calls

    async def theme_of(signal) -> str | None:
        await db_session.refresh(signal)
        return ((signal.metadata_json or {}).get("theme_match") or {}).get("theme_id")

    with patch.object(signals_module, "refresh_external_signal_theme_matches", counting):
        assert await read() == 1
        assert await read() == 0

        theme = Theme(user_id=user.id, name="Quartzline Exports", status=ThemeStatus.active)
        db_session.add(theme)
        await db_session.commit()
        assert await read() == 1
        assert await theme_of(first) == str(theme.id)
        assert await read() == 0

        second = ticket("more trouble with quartzline exports")
        db_session.add(second)
        await db_session.commit()
        assert await read() == 1
        assert await theme_of(second) == str(theme.id)

        theme.name = "Something Else Entirely"
        await db_session.commit()
        assert await read() == 1
        assert await theme_of(first) is None

        theme.status = ThemeStatus.previous
        await db_session.commit()
        assert await read() == 1
        assert await read() == 0
