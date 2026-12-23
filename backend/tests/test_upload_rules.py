"""
Duplicate and plan-limit checks before an upload, and cleanup of orphaned files.
"""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import app.scripts.clean_orphaned_files as cleanup
import app.services.billing_limits as billing_limits
from app.core.config import get_settings
from app.models import FileType, Interview, PlanType
from tests.conftest import AUTH_HEADER, create_test_interview
from tests.test_evidence_accuracy import app_engine  # noqa: F401 (fixture)
from tests.test_workspace_api import multi_client  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


async def _request_upload(client, *, size=1000, file_hash=None):
    with patch("app.api.interviews.generate_upload_url", return_value="http://storage.test"):
        return await client.post(
            "/api/interviews/upload-url",
            json={
                "filename": "x.txt", "content_type": "text/plain",
                "file_size_bytes": size, "file_hash": file_hash,
            },
            headers=AUTH_HEADER,
        )


async def test_duplicate_is_refused_before_uploading(client):
    file_hash = uuid.uuid4().hex
    assert (await _request_upload(client, file_hash=file_hash)).status_code == 200
    await create_test_interview(client, filename="original.txt", file_hash=file_hash)

    refused = await _request_upload(client, file_hash=file_hash)

    assert refused.status_code == 409
    assert "original.txt" in refused.json()["detail"]


async def test_plan_limits(multi_client):  # noqa: F811
    tag = uuid.uuid4().hex[:8]
    multi_client.act_as(f"plan-{tag}", f"plan-{tag}@spec10xtest.com", "Plan")
    limits = {PlanType.free: {
        "interviews_per_month": 1, "qa_queries_per_month": 1, "storage_bytes": 5 * 1024 * 1024,
    }}

    async def ask():
        return await multi_client.post(
            "/api/ask", json={"question": "Why?"}, headers=AUTH_HEADER
        )

    with patch.object(billing_limits, "PLAN_LIMITS", limits):
        with patch.object(get_settings(), "enforce_plan_limits", True):
            too_big = await _request_upload(multi_client, size=6 * 1024 * 1024)
            assert too_big.status_code == 402
            assert "5 MB of storage" in too_big.json()["detail"]

            await create_test_interview(multi_client)
            second = await _request_upload(multi_client)
            assert second.status_code == 402
            assert "1 interview uploads this month" in second.json()["detail"]

            assert (await ask()).status_code == 200
            assert (await ask()).status_code == 402

        # Off by default: nobody is locked out
        assert (await _request_upload(multi_client)).status_code == 200
        assert (await ask()).status_code == 200


async def test_cleanup_lists_only_the_apps_own_old_unused_files(
    db_session, test_user, app_engine  # noqa: F811
):
    old = datetime.now(timezone.utc) - timedelta(days=3)

    def upload_path():
        return f"{uuid.uuid4()}/{uuid.uuid4()}/call notes.txt"

    in_use, orphaned, fresh = upload_path(), upload_path(), upload_path()
    db_session.add(
        Interview(
            user_id=test_user.id, filename="x", file_type=FileType.txt, storage_path=in_use
        )
    )
    await db_session.commit()
    files = [
        (in_use, old), (orphaned, old), (fresh, datetime.now(timezone.utc)),
        ("backups/database.dump", old), (f"{uuid.uuid4()}/avatar.png", old),
    ]

    with patch.object(cleanup, "list_files", return_value=iter(files)):
        assert await cleanup.find_orphaned_files() == [orphaned]

    # None of the files known: more likely the wrong database than all orphans
    with patch.object(cleanup, "list_files", return_value=iter([(orphaned, old)])):
        with pytest.raises(cleanup.WrongDatabaseError):
            await cleanup.find_orphaned_files()
    with patch.object(cleanup, "list_files", return_value=iter([(orphaned, old)])):
        assert await cleanup.find_orphaned_files(all_deleted=True) == [orphaned]
