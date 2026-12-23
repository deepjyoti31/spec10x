"""
Evidence must be what customers said: scores stay on their scale, quotes are
checked against the transcript, and nothing imported is silently dropped.
"""

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select

import app.core.database as database_module
from app.connectors.csv_import import CSVImportConnector
from app.models import (
    FileType,
    Insight,
    Interview,
    InterviewStatus,
    Signal,
    SignalKind,
    SourceType,
)
from app.services.analysis import MAX_TRANSCRIPT_CHARS, analyze_transcript
from app.services.processing import process_interview
from app.services.quotes import QuoteLocator
from app.services.signals import calculate_impact_score
from app.services.spec_generation import build_spec_evidence
from tests.conftest import AUTH_HEADER

NOW = datetime.now(timezone.utc)

TRANSCRIPT = (
    "Interviewer: What slows you down?\n"
    "Sarah: Honestly, um, the export takes forever. I start it, get a coffee, "
    "and it\u2019s still not done when I come back.\n"
    "Interviewer: How often?\n"
    "Sarah: Every single Monday."
)


@pytest_asyncio.fixture
async def app_engine():
    """process_interview opens its own session: give it this loop's engine."""
    with (
        patch.object(database_module, "_engine", None),
        patch.object(database_module, "_session_factory", None),
    ):
        yield
        if database_module._engine is not None:
            await database_module._engine.dispose()


def _signal(theme_id, source_type, sentiment, kind=SignalKind.ticket):
    return Signal(
        source_type=source_type,
        provider="test",
        signal_kind=kind,
        occurred_at=NOW,
        content_text="evidence",
        sentiment=sentiment,
        metadata_json={"theme_match": {"theme_id": str(theme_id)}},
    )


class TestScore:
    def test_never_exceeds_100(self):
        theme_id = uuid.uuid4()
        signals = [_signal(theme_id, SourceType.interview, "negative") for _ in range(10)]
        signals += [
            _signal(theme_id, SourceType.support, "negative"),
            _signal(theme_id, SourceType.survey, "negative"),
            _signal(theme_id, SourceType.analytics, None, SignalKind.metric_window),
        ]
        assert calculate_impact_score(theme_id=theme_id, signals=signals).total == 100.0

    def test_tickets_without_sentiment_do_not_lower_the_score(self):
        theme_id = uuid.uuid4()
        interviews = [_signal(theme_id, SourceType.interview, "negative") for _ in range(10)]
        tickets = [_signal(theme_id, SourceType.support, None) for _ in range(30)]

        before = calculate_impact_score(theme_id=theme_id, signals=interviews)
        after = calculate_impact_score(theme_id=theme_id, signals=interviews + tickets)

        assert after.negative == before.negative == 25.0
        assert after.total > before.total

    def test_known_sentiments_still_set_the_ratio(self):
        theme_id = uuid.uuid4()
        signals = [
            _signal(theme_id, SourceType.interview, "negative"),
            _signal(theme_id, SourceType.interview, "positive"),
            _signal(theme_id, SourceType.support, None),
        ]
        assert calculate_impact_score(theme_id=theme_id, signals=signals).negative == 12.5


class TestQuoteLocator:
    @pytest.mark.parametrize(
        "quote, found",
        [
            ("Every single Monday.", "Every single Monday."),
            ("every single monday", "Every single Monday"),
            # Straight apostrophe where the transcript has a curly one
            ("it's still not done", "it\u2019s still not done"),
            # Dropped filler word
            (
                "Honestly, the export takes forever. I start it, get a coffee",
                "Honestly, um, the export takes forever. I start it, get a coffee",
            ),
        ],
    )
    def test_finds_the_customers_words(self, quote, found):
        start, end = QuoteLocator(TRANSCRIPT).locate(quote)
        assert TRANSCRIPT[start:end] == found

    @pytest.mark.parametrize(
        "quote",
        [
            "",
            "I would happily pay twice as much for this product.",
            # Real words from the transcript, rearranged into another claim
            "Monday is when the coffee is not done",
            "I come back every coffee",
            # Starts in the middle of a word ("slows")
            "lows, you down",
        ],
    )
    def test_rejects_words_nobody_said(self, quote):
        assert QuoteLocator(TRANSCRIPT).locate(quote) is None

    def test_works_without_spaces_between_words(self):
        # "Customer: we think exporting, is too slow." Quoted from mid-sentence,
        # without the comma.
        source = "\u5ba2\u6237\uff1a\u6211\u4eec\u89c9\u5f97\u5bfc\u51fa\uff0c\u592a\u6162\u4e86\u3002"
        assert QuoteLocator(source).locate("\u5bfc\u51fa\u592a\u6162") == (7, 12)


class TestLongTranscripts:
    def test_the_end_of_a_long_interview_reaches_the_model(self, mock_genai_client_global):
        transcript = "word " * 40_000 + "The last thing Sarah said."
        analyze_transcript(transcript)
        call = mock_genai_client_global.models.generate_content.call_args
        assert "The last thing Sarah said." in call.kwargs["contents"]

    def test_too_long_fails_loudly(self):
        with pytest.raises(ValueError, match="too long"):
            analyze_transcript("x" * (MAX_TRANSCRIPT_CHARS + 1))


def _extraction(*quotes: str) -> Mock:
    return Mock(
        text=json.dumps(
            {
                "speakers": [],
                "summary": "",
                "language": "en",
                "insights": [
                    {
                        "category": "pain_point",
                        "title": quote[:20],
                        "quote": quote,
                        "theme_suggestion": f"Export {uuid.uuid4().hex}",
                        "sentiment": "negative",
                        "confidence": 0.95,
                        "is_interviewer_voice": False,
                    }
                    for quote in quotes
                ],
            }
        )
    )


@pytest.mark.asyncio
async def test_invented_quote_is_flagged_and_kept_out_of_specs(
    client, db_session, test_user, app_engine, mock_genai_client_global
):
    real, invented = "Every single Monday.", "I would pay double for this."
    mock_genai_client_global.models.generate_content.return_value = _extraction(real, invented)
    interview = Interview(
        user_id=test_user.id,
        filename="quotes.txt",
        file_type=FileType.txt,
        storage_path="",
        transcript=TRANSCRIPT,
        status=InterviewStatus.queued,
    )
    db_session.add(interview)
    await db_session.commit()

    with (
        patch("app.services.processing.publish_status", new=AsyncMock()),
        patch("app.services.embeddings._real_embeddings", return_value=[[0.1] * 768]),
    ):
        result = await process_interview(str(interview.id))
    assert result.get("status") == "done", result

    async def load():
        insights = (
            await db_session.execute(
                select(Insight)
                .where(Insight.interview_id == interview.id)
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        signals = (
            await db_session.execute(
                select(Signal)
                .where(Signal.native_entity_id.in_([i.id for i in insights]))
                .execution_options(populate_existing=True)
            )
        ).scalars().all()
        await db_session.commit()
        return {i.quote: i for i in insights}, build_spec_evidence(signals)

    insights, evidence = await load()
    assert insights[real].provenance_label == "high_confidence"
    assert not insights[real].is_flagged
    assert insights[invented].provenance_label == "review_recommended"
    assert insights[invented].is_flagged
    assert [item["excerpt"] for item in evidence] == [real]

    # Someone checked it and cleared the flag: it may be cited after all.
    response = await client.post(
        f"/api/insights/{insights[invented].id}/flag", headers=AUTH_HEADER
    )
    assert response.status_code == 200
    _, evidence = await load()
    assert {item["excerpt"] for item in evidence} == {real, invented}


@pytest.mark.asyncio
async def test_csv_keeps_every_answer_of_one_respondent():
    rows = [
        {"respondent_id": "r1", "question": "Dislikes?", "response_text": "Search", "submitted_at": "2026-03-01", "sentiment": "Negative"},
        {"respondent_id": "r1", "question": "Likes?", "response_text": "Dashboard", "submitted_at": "2026-03-01", "sentiment": "great"},
        {"respondent_id": "r1", "question": "Likes?", "response_text": "Dashboard", "submitted_at": "2026-06-01"},
    ]
    signals = await CSVImportConnector(db=None, connection=None).normalize(rows)

    assert len({signal.external_id for signal in signals}) == 3
    assert [signal.sentiment for signal in signals] == ["negative", None, None]
