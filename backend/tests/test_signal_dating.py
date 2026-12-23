"""
Tests: interview signals are dated by when the customer spoke.

Covers re-analysis stability, meeting_date use, the backfill migration, and the
minimum sample behind post-ship outcomes (D-10-06, D-11-05).
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, select, text

import app.core.database as database_module
from app.core.config import get_settings
from app.models import (
    FileType,
    Insight,
    InsightCategory,
    Interview,
    InterviewStatus,
    Notification,
    Signal,
    Spec,
    SpecGenerationStatus,
    SpecStatus,
    Theme,
    ThemeStatus,
)
from app.services.interview_materialization import (
    MaterializedMeeting,
    _build_interview_metadata,
)
from app.services.outcomes import compute_spec_outcomes, generate_outcome_notifications
from app.services.processing import process_interview
from app.services.signals import (
    calculate_impact_score,
    calculate_theme_trend,
    ensure_signal_consistency,
    get_workspace_signals,
    sync_interview_signals_for_interview,
)
from tests.conftest import AUTH_HEADER

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/c5e1b7d3f9a4_backfill_interview_signal_dates.py"
)


def _days_ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


async def _make_theme(db_session, test_user) -> Theme:
    theme = Theme(
        user_id=test_user.id,
        name=f"Dating theme {uuid.uuid4().hex}",
        status=ThemeStatus.active,
        is_new=False,
    )
    db_session.add(theme)
    await db_session.flush()
    return theme


async def _make_interview(
    db_session, test_user, *, created_at: datetime, metadata_json: dict | None = None
) -> Interview:
    interview = Interview(
        user_id=test_user.id,
        filename=f"{uuid.uuid4()}.txt",
        file_type=FileType.txt,
        storage_path="",  # synced interviews keep their transcript in the row
        status=InterviewStatus.done,
        transcript="Customer: exports keep timing out.",
        metadata_json=metadata_json,
        created_at=created_at,
    )
    db_session.add(interview)
    await db_session.flush()
    return interview


async def _add_insight(
    db_session, interview: Interview, theme: Theme, *, created_at: datetime | None = None
) -> Insight:
    insight = Insight(
        user_id=interview.user_id,
        interview_id=interview.id,
        theme_id=theme.id,
        category=InsightCategory.pain_point,
        title="Exports time out",
        quote="exports keep timing out",
        confidence=0.9,
        theme_suggestion=theme.name,
        sentiment="negative",
        created_at=created_at or datetime.now(timezone.utc),
    )
    db_session.add(insight)
    await db_session.flush()
    return insight


async def _ship_spec(db_session, test_user, theme: Theme, *, days_ago: float) -> Spec:
    spec = Spec(
        user_id=test_user.id,
        theme_id=theme.id,
        theme_name_snapshot=theme.name,
        title=f"Dating brief {uuid.uuid4().hex}",
        status=SpecStatus.shipped,
        generation_status=SpecGenerationStatus.ready,
        shipped_at=_days_ago(days_ago),
    )
    db_session.add(spec)
    await db_session.commit()
    return spec


async def _mentions(db_session, test_user, theme: Theme, ages_days: list[float]) -> list[Interview]:
    """One interview per age, uploaded and first processed that day, with one mention."""
    interviews = []
    for age in ages_days:
        uploaded_at = _days_ago(age)
        interview = await _make_interview(db_session, test_user, created_at=uploaded_at)
        await _add_insight(db_session, interview, theme, created_at=uploaded_at)
        interviews.append(interview)
    await db_session.commit()
    return interviews


async def _outcome(db_session, test_user, spec: Spec) -> dict:
    entries = await compute_spec_outcomes(db_session, user_id=test_user.id)
    await db_session.commit()
    return next(entry for entry in entries if entry["spec_id"] == spec.id)


async def _signal_date(db_session, interview: Interview) -> datetime:
    await sync_interview_signals_for_interview(db_session, interview_id=interview.id)
    result = await db_session.execute(
        select(Signal.occurred_at)
        .join(Insight, Insight.id == Signal.native_entity_id)
        .where(Insight.interview_id == interview.id)
    )
    return result.scalar_one()


@pytest.fixture
async def app_engine():
    """process_interview uses the app's global engine; build it on this loop."""
    database_module._engine = None
    database_module._session_factory = None
    yield
    if database_module._engine is not None:
        await database_module._engine.dispose()
    database_module._engine = None
    database_module._session_factory = None


class TestReanalysisStability:
    @pytest.mark.asyncio
    async def test_reanalysis_leaves_outcome_trend_and_recency_unchanged(
        self, client, db_session, test_user, app_engine, mock_genai_client_global
    ):
        """Re-analysis through the real endpoint and pipeline brings no new
        customer evidence, so no readout derived from signal dates may move."""
        theme = await _make_theme(db_session, test_user)
        interviews = await _mentions(db_session, test_user, theme, [24, 31, 38, 45])
        spec = await _ship_spec(db_session, test_user, theme, days_ago=21)

        async def readouts():
            outcome = await _outcome(db_session, test_user, spec)
            workspace = await ensure_signal_consistency(db_session, user_id=test_user.id)
            signals = await get_workspace_signals(db_session, workspace_id=workspace.id)
            trend = calculate_theme_trend(theme_id=theme.id, signals=signals)
            score = calculate_impact_score(theme_id=theme.id, signals=signals)
            await db_session.commit()
            return (
                outcome["state"],
                outcome["pre_counts"],
                outcome["post_counts"],
                (trend.direction, trend.recent_count, trend.previous_count),
                score.recency,
            )

        before = await readouts()
        assert before[:3] == ("improving", [1, 1, 1, 1], [0, 0, 0])

        old_insight_ids = set(
            (
                await db_session.execute(
                    select(Insight.id).where(Insight.theme_id == theme.id)
                )
            ).scalars()
        )
        # The model finds the same mention again, on the same theme.
        mock_genai_client_global.models.generate_content.return_value = Mock(
            text=(
                '{"insights": [{"category": "pain_point", "title": "Exports time out",'
                ' "quote": "exports keep timing out", "speaker": "Customer",'
                f' "theme_suggestion": "{theme.name}", "sentiment": "negative",'
                ' "confidence": 0.9}], "summary": "Exports time out."}'
            )
        )
        with patch(
            "app.api.interviews._enqueue_processing_after_commit"
        ), patch("app.services.processing.publish_status", new=AsyncMock()):
            for interview in interviews:
                response = await client.post(
                    f"/api/interviews/{interview.id}/reanalyze", headers=AUTH_HEADER
                )
                assert response.status_code == 200, response.text
                assert "error" not in await process_interview(str(interview.id))

        db_session.expire_all()
        await db_session.refresh(theme)
        await db_session.refresh(spec)
        await db_session.refresh(test_user)
        new_insight_ids = set(
            (
                await db_session.execute(
                    select(Insight.id).where(Insight.theme_id == theme.id)
                )
            ).scalars()
        )
        # Guard: the insights really were recreated, on the same theme.
        assert len(new_insight_ids) == 4
        assert not new_insight_ids & old_insight_ids

        assert await readouts() == before


class TestSignalDate:
    @pytest.mark.asyncio
    async def test_synced_meeting_uses_its_meeting_date(self, db_session, test_user):
        meeting_at = datetime(2026, 3, 4, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        metadata = _build_interview_metadata(
            MaterializedMeeting(
                external_id="ff-1", title="Call", transcript_text="x", occurred_at=meeting_at
            )
        )
        theme = await _make_theme(db_session, test_user)
        interview = await _make_interview(
            db_session, test_user, created_at=_days_ago(2), metadata_json=metadata
        )
        await _add_insight(db_session, interview, theme)

        assert await _signal_date(db_session, interview) == meeting_at

    @pytest.mark.asyncio
    async def test_date_without_timezone_is_read_as_utc(self, db_session, test_user):
        theme = await _make_theme(db_session, test_user)
        interview = await _make_interview(
            db_session,
            test_user,
            created_at=_days_ago(2),
            metadata_json={"meeting_date": "2026-03-04T10:00:00"},
        )
        await _add_insight(db_session, interview, theme)

        assert await _signal_date(db_session, interview) == datetime(
            2026, 3, 4, 10, tzinfo=timezone.utc
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "metadata_json",
        [None, {"source_provider": "otter"}, {"meeting_date": "soon"}, {"meeting_date": None}],
    )
    async def test_falls_back_to_interview_created_at(
        self, db_session, test_user, metadata_json
    ):
        theme = await _make_theme(db_session, test_user)
        uploaded_at = _days_ago(40)
        interview = await _make_interview(
            db_session, test_user, created_at=uploaded_at, metadata_json=metadata_json
        )
        await _add_insight(db_session, interview, theme)

        assert await _signal_date(db_session, interview) == uploaded_at

    @pytest.mark.asyncio
    async def test_resync_corrects_a_wrongly_dated_signal(self, db_session, test_user):
        theme = await _make_theme(db_session, test_user)
        uploaded_at = _days_ago(40)
        interview = await _make_interview(db_session, test_user, created_at=uploaded_at)
        await _add_insight(db_session, interview, theme)
        await _signal_date(db_session, interview)
        signal = (
            await db_session.execute(
                select(Signal)
                .join(Insight, Insight.id == Signal.native_entity_id)
                .where(Insight.interview_id == interview.id)
            )
        ).scalar_one()
        signal.occurred_at = datetime.now(timezone.utc)
        await db_session.flush()

        assert await _signal_date(db_session, interview) == uploaded_at


class TestBackfillMigration:
    @pytest.mark.asyncio
    async def test_backfill_corrects_native_rows_only_and_reverses(
        self, db_session, test_user
    ):
        theme = await _make_theme(db_session, test_user)
        meeting_at = datetime(2026, 3, 4, 10, tzinfo=timezone.utc)
        uploaded_at = _days_ago(40)
        processed_at = _days_ago(1)

        expected: dict[uuid.UUID, datetime] = {}
        for metadata_json, correct_date in (
            ({"meeting_date": meeting_at.isoformat()}, meeting_at),
            ({"meeting_date": "2026-03-04T10:00:00"}, meeting_at),
            ({"meeting_date": "not a date"}, uploaded_at),
            (None, uploaded_at),
        ):
            interview = await _make_interview(
                db_session, test_user, created_at=uploaded_at, metadata_json=metadata_json
            )
            insight = await _add_insight(
                db_session, interview, theme, created_at=processed_at
            )
            await sync_interview_signals_for_interview(db_session, interview_id=interview.id)
            signal = (
                await db_session.execute(
                    select(Signal).where(Signal.native_entity_id == insight.id)
                )
            ).scalar_one()
            signal.occurred_at = processed_at  # what the old rule stored
            expected[signal.id] = correct_date
        ticket = Signal(
            workspace_id=signal.workspace_id,
            source_type="support",
            provider="zendesk",
            signal_kind="ticket",
            occurred_at=processed_at,
            content_text="ticket",
            status="active",
        )
        db_session.add(ticket)
        await db_session.commit()

        spec = importlib.util.spec_from_file_location("backfill_migration", MIGRATION)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)

        engine = create_engine(get_settings().database_url_sync)
        try:
            # Rolled back at the end: the suite's database is shared.
            with engine.connect() as connection:

                def dates() -> dict[uuid.UUID, datetime]:
                    rows = connection.execute(
                        text("SELECT id, occurred_at FROM signals WHERE id = ANY(:ids)"),
                        {"ids": [*expected, ticket.id]},
                    )
                    return {row.id: row.occurred_at for row in rows}

                with Operations.context(MigrationContext.configure(connection)):
                    migration.upgrade()
                    assert dates() == {**expected, ticket.id: processed_at}
                    migration.upgrade()  # safe to run again
                    assert dates() == {**expected, ticket.id: processed_at}
                    migration.downgrade()
                    assert set(dates().values()) == {processed_at}
                connection.rollback()
        finally:
            engine.dispose()


class TestMinimumSample:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ages_days", "state"),
        [
            ([], "insufficient_data"),  # used to read as "flat"
            ([30], "insufficient_data"),  # used to read as "improving"
            ([10], "insufficient_data"),  # used to read as "worsening"
            ([30, 37, 44], "insufficient_data"),
            ([30, 37, 44, 51], "improving"),
            ([5, 12, 19, 26], "worsening"),
            ([30, 37, 5, 12], "flat"),
            # Mentions outside the 4 weeks either side do not count.
            ([30, 37, 44, 70, 80, 90], "insufficient_data"),
        ],
    )
    async def test_direction_needs_enough_mentions(
        self, db_session, test_user, ages_days, state
    ):
        theme = await _make_theme(db_session, test_user)
        await _mentions(db_session, test_user, theme, ages_days)
        spec = await _ship_spec(db_session, test_user, theme, days_ago=28.5)

        outcome = await _outcome(db_session, test_user, spec)
        assert outcome["state"] == state
        # The raw counts stay visible whatever the state.
        assert len(outcome["pre_counts"]) == len(outcome["post_counts"]) == 4


class TestNotificationTiming:
    async def _notify(self, db_session, spec: Spec) -> list[Notification]:
        await generate_outcome_notifications(db_session)
        await db_session.commit()
        result = await db_session.execute(
            select(Notification).where(Notification.message.contains(spec.title))
        )
        return list(result.scalars())

    @pytest.mark.asyncio
    async def test_waits_for_the_full_window(self, db_session, test_user):
        """One notification per spec: an early swing must not use it up."""
        theme = await _make_theme(db_session, test_user)
        await _mentions(db_session, test_user, theme, [30, 36, 42, 48])
        spec = await _ship_spec(db_session, test_user, theme, days_ago=27.5)

        # Readable on the page at week 3, but not final yet.
        assert (await _outcome(db_session, test_user, spec))["state"] == "improving"
        assert await self._notify(db_session, spec) == []
        await db_session.refresh(spec)
        assert spec.outcome_notified_at is None

        spec.shipped_at = _days_ago(28.5)
        await db_session.commit()
        assert len(await self._notify(db_session, spec)) == 1
        assert len(await self._notify(db_session, spec)) == 1

    @pytest.mark.asyncio
    async def test_small_sample_stays_eligible_until_readable(self, db_session, test_user):
        theme = await _make_theme(db_session, test_user)
        await _mentions(db_session, test_user, theme, [30, 37])
        spec = await _ship_spec(db_session, test_user, theme, days_ago=28.5)
        assert await self._notify(db_session, spec) == []
        await db_session.refresh(spec)
        assert spec.outcome_notified_at is None

        # Older calls synced later can still complete the picture.
        await _mentions(db_session, test_user, theme, [44, 51])
        assert len(await self._notify(db_session, spec)) == 1
