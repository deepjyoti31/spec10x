"""
Merge suggestions for themes that mean the same, and merges that stick.
"""

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select

import app.api.interviews as interviews_module
import app.services.theme_grouping as grouping
from app.core.config import get_settings
from app.models import (
    FileType, Insight, InsightCategory, Interview, InterviewStatus, Signal, SignalKind,
    SignalStatus, SourceType, Spec, Theme, ThemeStatus, User,
)
from app.scripts.check_theme_grouping import EXAMPLES, score
from app.services.signals import ensure_signal_consistency
from app.services.sources import get_or_create_default_workspace
from app.services.synthesis import synthesize_themes
from app.services.theme_grouping import ThemeGroup, ThemeSample, refresh_merge_suggestions
from app.workers.worker import suggest_theme_merges_job
from tests.conftest import AUTH_HEADER
from tests.test_evidence_accuracy import app_engine  # noqa: F401 (fixture)
from tests.test_workspace_api import multi_client  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def pool(multi_client, db_session, app_engine):  # noqa: F811
    """A fresh user with a client signed in as them, and helpers."""
    tag = uuid.uuid4().hex[:8]
    multi_client.act_as(f"grp-{tag}", f"grp-{tag}@spec10xtest.com", "Grp")
    me = (await multi_client.get("/api/auth/me", headers=AUTH_HEADER)).json()
    user = await db_session.get(User, uuid.UUID(me["id"]))
    interview = Interview(
        user_id=user.id, filename="a.txt", file_type=FileType.txt, storage_path="",
        status=InterviewStatus.done,
    )
    db_session.add(interview)
    await db_session.commit()

    async def say(theme_name: str, *quotes: str) -> Theme:
        """Insights the way extraction stores them, then synthesis."""
        for quote in quotes:
            db_session.add(
                Insight(
                    user_id=user.id, interview_id=interview.id, title=quote, quote=quote,
                    category=InsightCategory.pain_point, confidence=0.9,
                    sentiment="negative", theme_suggestion=theme_name,
                )
            )
        await db_session.flush()
        await synthesize_themes(db_session, user.id)
        await db_session.commit()
        insight = (
            await db_session.execute(
                select(Insight).where(Insight.user_id == user.id, Insight.quote == quotes[-1])
            )
        ).scalar_one()
        return await db_session.get(Theme, insight.theme_id, populate_existing=True)

    async def suggestions() -> list[dict]:
        with patch("app.api.themes.request_merge_check", new=AsyncMock()):
            response = await multi_client.get("/api/themes/merge-suggestions", headers=AUTH_HEADER)
        assert response.status_code == 200, response.text
        return response.json()

    return SimpleNamespace(
        user=user, client=multi_client, db=db_session, say=say, suggestions=suggestions
    )


def _reply(mock_client, groups):
    """Model reply that names themes, translated to the numbers in the prompt."""
    def generate(*, contents, **_):
        numbers = {
            line.split(". ", 1)[1]: int(line.split(". ", 1)[0])
            for line in contents.splitlines()
            if line[:1].isdigit()
        }
        return Mock(text=json.dumps({"groups": [
            {"themes": [numbers[name] for name in names], "reason": reason}
            for names, reason in groups
        ]}))

    model = mock_client.models.generate_content
    model.side_effect = generate
    model.reset_mock()
    return model


SAME = (["Pricing Concerns", "Too Expensive"], "Both are about the price being too high")


async def test_suggests_accepts_and_remembers(pool, mock_genai_client_global):
    pricing = await pool.say("Pricing Concerns", "The price jumped.", "Hard to justify.")
    expensive = await pool.say("Too Expensive", "Too much money.")
    await pool.say("Dark Mode", "My eyes hurt.")
    model = _reply(mock_genai_client_global, [SAME])

    assert await refresh_merge_suggestions(pool.user.id) is True
    assert "Too much money." in model.call_args.kwargs["contents"]
    [suggestion] = await pool.suggestions()
    assert suggestion["reason"] == SAME[1]
    # The bigger theme is kept
    assert suggestion["target"] == {
        "id": str(pricing.id), "name": "Pricing Concerns", "mention_count": 2,
    }
    assert suggestion["source"]["id"] == str(expensive.id)

    merged = await pool.client.post(
        f"/api/themes/{pricing.id}/merge",
        json={"source_theme_id": str(expensive.id)},
        headers=AUTH_HEADER,
    )
    assert merged.status_code == 200, merged.text
    assert await pool.suggestions() == []

    # The merged name does not come back as a theme of its own, and the count
    # covers both names.
    again = await pool.say("Too Expensive", "Way too expensive for us.")
    assert again.id == pricing.id
    assert again.mention_count == 4
    assert again.name == "Pricing Concerns"
    assert again.status == ThemeStatus.active

    # Tickets that use the merged name count as well.
    workspace = await get_or_create_default_workspace(pool.db, pool.user)
    ticket = Signal(
        workspace_id=workspace.id, source_type=SourceType.support, provider="zendesk",
        signal_kind=SignalKind.ticket, occurred_at=datetime.now(timezone.utc),
        content_text="Cancelling, this is too expensive.", status=SignalStatus.active,
    )
    pool.db.add(ticket)
    await pool.db.commit()
    await ensure_signal_consistency(pool.db, user_id=pool.user.id)
    await pool.db.commit()
    assert ticket.metadata_json["theme_match"]["theme_id"] == str(pricing.id)


async def test_names_survive_a_second_merge(pool):
    cheap = await pool.say("Too Expensive", "a1")
    price = await pool.say("Pricing Concerns", "b1", "b2")
    cost = await pool.say("Cost Of Ownership", "c1", "c2", "c3")
    for target, source in ((price, cheap), (cost, price)):
        response = await pool.client.post(
            f"/api/themes/{target.id}/merge",
            json={"source_theme_id": str(source.id)},
            headers=AUTH_HEADER,
        )
        assert response.status_code == 200, response.text

    assert (await pool.say("Too Expensive", "d1")).id == cost.id
    assert (await pool.say("Pricing Concerns", "e1")).id == cost.id


async def test_dismissed_pairs_never_return(pool, mock_genai_client_global):
    await pool.say("Pricing Concerns", "p1")
    await pool.say("Too Expensive", "p2")
    _reply(mock_genai_client_global, [SAME])
    await refresh_merge_suggestions(pool.user.id)
    [suggestion] = await pool.suggestions()

    dismiss = f"/api/themes/merge-suggestions/{suggestion['id']}/dismiss"
    pool.client.act_as(f"other-{uuid.uuid4().hex[:6]}", f"{uuid.uuid4().hex[:8]}@spec10xtest.com", "Other")
    assert (await pool.client.post(dismiss, headers=AUTH_HEADER)).status_code == 404
    pool.client.act_as(pool.user.firebase_uid, pool.user.email, "Grp")
    assert (await pool.client.post(dismiss, headers=AUTH_HEADER)).status_code == 204
    assert await pool.suggestions() == []

    await pool.say("Something New", "n1")
    assert await refresh_merge_suggestions(pool.user.id) is True
    assert await pool.suggestions() == []


async def test_unchanged_themes_cost_no_model_call(pool, mock_genai_client_global):
    await pool.say("Pricing Concerns", "p1")
    await pool.say("Too Expensive", "p2")
    model = _reply(mock_genai_client_global, [SAME])

    assert await suggest_theme_merges_job({}, str(pool.user.id)) == {"checks": 1}
    assert await suggest_theme_merges_job({}, str(pool.user.id)) == {"checks": 0}
    # More mentions of the same themes change nothing either
    await pool.say("Too Expensive", "p3")
    assert await refresh_merge_suggestions(pool.user.id) is False
    assert model.call_count == 1


async def test_failed_check_is_repeated_and_keeps_suggestions(pool, mock_genai_client_global):
    await pool.say("Pricing Concerns", "p1")
    await pool.say("Too Expensive", "p2")
    _reply(mock_genai_client_global, [SAME])
    await refresh_merge_suggestions(pool.user.id)
    await pool.say("Something New", "n1")

    mock_genai_client_global.models.generate_content.side_effect = RuntimeError("model down")
    with pytest.raises(RuntimeError):
        await refresh_merge_suggestions(pool.user.id)
    assert len(await pool.suggestions()) == 1

    _reply(mock_genai_client_global, [])
    assert await refresh_merge_suggestions(pool.user.id) is True
    assert await pool.suggestions() == []


async def test_keeps_the_theme_that_has_specs(pool, mock_genai_client_global):
    await pool.say("Pricing Concerns", "p1", "p2", "p3")
    small = await pool.say("Too Expensive", "p4")
    pool.db.add(Spec(user_id=pool.user.id, theme_id=small.id, title="Cheaper plan"))
    await pool.db.commit()
    _reply(mock_genai_client_global, [SAME])
    await refresh_merge_suggestions(pool.user.id)

    [suggestion] = await pool.suggestions()
    assert suggestion["target"]["name"] == "Too Expensive"
    assert suggestion["source_has_specs"] is False


async def test_biggest_merges_come_first(pool, mock_genai_client_global):
    for name, *quotes in (("Aa Bb", "a"), ("Cc Dd", "b"), ("Ee Ff", "c", "d"), ("Gg Hh", "e", "f")):
        await pool.say(name, *quotes)
    _reply(mock_genai_client_global, [(["Aa Bb", "Cc Dd"], ""), (["Ee Ff", "Gg Hh"], "")])
    await refresh_merge_suggestions(pool.user.id)

    counts = [
        item["target"]["mention_count"] + item["source"]["mention_count"]
        for item in await pool.suggestions()
    ]
    assert counts == [4, 2]


async def test_only_usable_groups_are_kept():
    raw = [
        {"themes": [1, 2, 2, 9, "x", None], "reason": "  same \n thing "},
        {"themes": [2, 3], "reason": "theme 2 is taken"},
        {"themes": [4], "reason": "alone"},
        "nonsense",
        {"reason": "no themes"},
    ]
    assert grouping._parse_groups(raw, 4) == [ThemeGroup(members=[0, 1], reason="same thing")]
    assert grouping._parse_groups(None, 4) == []


async def test_checks_are_queued_once_and_only_with_ai_configured():
    queue = Mock(enqueue_job=AsyncMock())
    user_id = uuid.uuid4()
    with patch.object(interviews_module, "_get_arq_pool", AsyncMock(return_value=queue)):
        for project in ("", "your-gcp-project-id"):
            with patch.object(get_settings(), "gcp_project_id", project):
                await grouping.request_merge_check(user_id, delay=timedelta(0))
        queue.enqueue_job.assert_not_called()

        with patch.object(get_settings(), "gcp_project_id", "real-project"):
            await grouping.request_merge_check(user_id, delay=timedelta(0))
            assert str(user_id) in queue.enqueue_job.call_args.kwargs["_job_id"]
            queue.enqueue_job.side_effect = ConnectionError("redis down")
            await grouping.request_merge_check(user_id, delay=timedelta(0))


async def test_quality_check_scoring():
    names = [name for _, name, _ in EXAMPLES]
    perfect: dict[str, list[int]] = {}
    for position, (label, _, _) in enumerate(EXAMPLES):
        if label:
            perfect.setdefault(label, []).append(position)
    found, missed, wrong = score([ThemeGroup(m, "") for m in perfect.values()])
    assert (len(found), len(missed), len(wrong)) == (6, 0, 0)

    trap = ThemeGroup([names.index("Report Export"), names.index("Report Import")], "")
    found, missed, wrong = score([trap])
    assert (len(found), len(missed), len(wrong)) == (0, 6, 1)


async def test_prompt_is_bounded(mock_genai_client_global):
    model = _reply(mock_genai_client_global, [])
    grouping.propose_groups([ThemeSample("Long", ["word " * 500]), ThemeSample("Short")])
    assert len(model.call_args.kwargs["contents"]) < 400
