"""
Feed paging, WebSocket cleanup, and a worker that stays responsive.
"""

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

import app.api.websocket as websocket_module
from app.models import (
    FileType, Interview, InterviewStatus, Signal, SignalKind, SignalStatus, SourceType, User,
)
from app.services.analysis import AnalysisResult
from app.services.processing import process_interview
from app.services.sources import get_or_create_default_workspace
from tests.conftest import AUTH_HEADER
from tests.test_evidence_accuracy import app_engine  # noqa: F401 (fixture)
from tests.test_workspace_api import multi_client  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


async def test_feed_pages_cover_everything_once(multi_client, db_session):  # noqa: F811
    tag = uuid.uuid4().hex[:8]
    multi_client.act_as(f"page-{tag}", f"page-{tag}@spec10xtest.com", "Page")
    me = (await multi_client.get("/api/auth/me", headers=AUTH_HEADER)).json()
    user = await db_session.get(User, uuid.UUID(me["id"]))
    workspace = await get_or_create_default_workspace(db_session, user)
    # Same timestamp everywhere: the hard case for stable paging
    now = datetime.now(timezone.utc) - timedelta(days=1)
    for index in range(25):
        support = index % 5 != 0
        db_session.add(
            Signal(
                workspace_id=workspace.id,
                source_type=SourceType.support if support else SourceType.survey,
                provider="zendesk" if support else "csv_import",
                signal_kind=SignalKind.ticket if support else SignalKind.survey_response,
                occurred_at=now,
                content_text=f"signal {index}",
                status=SignalStatus.active,
            )
        )
    await db_session.commit()

    async def page(query):
        response = await multi_client.get(f"/api/feed?{query}", headers=AUTH_HEADER)
        assert response.status_code == 200
        return [item["id"] for item in response.json()]

    pages = [await page(f"limit=10&offset={offset}") for offset in (0, 10, 20, 30)]
    assert [len(ids) for ids in pages] == [10, 10, 5, 0]
    assert len({signal_id for ids in pages for signal_id in ids}) == 25

    summary = await multi_client.get("/api/feed/summary", headers=AUTH_HEADER)
    assert summary.json() == {"total": 25, "by_source": {"support": 20, "survey": 5}}
    filtered = await multi_client.get("/api/feed/summary?source=survey", headers=AUTH_HEADER)
    assert filtered.json() == {"total": 5, "by_source": {"survey": 5}}


async def test_unknown_status_filter_is_a_client_error(client):
    response = await client.get("/api/interviews?status=bogus", headers=AUTH_HEADER)
    assert response.status_code == 422


async def test_websocket_releases_its_subscription_on_disconnect(db_session, app_engine):  # noqa: F811
    tag = uuid.uuid4().hex[:8]
    user = User(firebase_uid=f"ws-{tag}", email=f"ws-{tag}@spec10xtest.com", name="WS")
    db_session.add(user)
    await db_session.commit()
    subscribed, released = asyncio.Event(), asyncio.Event()

    async def silent_subscription(user_id):
        subscribed.set()
        try:
            await asyncio.Event().wait()  # Redis with nothing to say
            yield {}
        finally:
            released.set()

    socket = AsyncMock()

    async def receive():
        await subscribed.wait()
        return {"type": "websocket.disconnect", "code": 1001}

    socket.receive = receive
    with (
        patch.object(websocket_module, "subscribe_user", silent_subscription),
        patch.object(
            websocket_module, "verify_firebase_token", return_value={"uid": user.firebase_uid}
        ),
    ):
        await asyncio.wait_for(websocket_module.processing_updates(socket, token="t"), 5)

    assert released.is_set()


async def test_worker_stays_responsive_and_shows_progress(
    db_session, test_user, app_engine  # noqa: F811
):
    interview = Interview(
        user_id=test_user.id, filename="slow.txt", file_type=FileType.txt,
        storage_path="", transcript="hello world", status=InterviewStatus.queued,
    )
    db_session.add(interview)
    await db_session.commit()

    def slow_model(*args, **kwargs):
        time.sleep(0.6)
        return AnalysisResult()

    statuses, longest_stall = set(), 0.0

    async def watch():
        nonlocal longest_stall
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.02)
            longest_stall = max(longest_stall, time.monotonic() - before)
            result = await db_session.execute(
                select(Interview.status).where(Interview.id == interview.id)
            )
            statuses.add(result.scalar_one())
            await db_session.commit()

    with (
        patch("app.services.analysis.analyze_transcript", slow_model),
        patch("app.services.processing.publish_status", new=AsyncMock()),
        patch("app.services.embeddings._real_embeddings", return_value=[[0.1] * 768]),
    ):
        watcher = asyncio.create_task(watch())
        result = await process_interview(str(interview.id))
        watcher.cancel()

    assert result.get("status") == "done", result
    assert InterviewStatus.analyzing in statuses
    assert longest_stall < 0.4
