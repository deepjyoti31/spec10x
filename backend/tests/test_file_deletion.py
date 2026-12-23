"""
Uploaded files must leave object storage with the interviews they belong to,
and nobody may register or delete a file outside their own storage prefix.
"""

import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from arq import Retry
from sqlalchemy import select

import app.api.interviews as interviews_module
import app.core.database as database_module
from app.core import storage
from app.core.jobs import wait_for_pending_enqueues
from app.models import FileType, Interview, InterviewStatus, User
from app.services.file_deletion import delete_stored_files
from app.workers.worker import FILE_DELETION_MAX_TRIES, delete_stored_files_job
from tests.conftest import AUTH_HEADER, create_test_interview
from tests.test_workspace_api import multi_client  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


class _RecordingPool:
    def __init__(self):
        self.jobs = []

    async def enqueue_job(self, name, *args, **kwargs):
        self.jobs.append((name, args))

    def deleted_paths(self) -> list[str]:
        return [
            path
            for name, args in self.jobs
            if name == "delete_stored_files_job"
            for path in args[0]
        ]


@pytest.fixture
def pool():
    recording = _RecordingPool()

    async def get_pool():
        return recording

    with patch.object(interviews_module, "_get_arq_pool", get_pool):
        yield recording


@pytest_asyncio.fixture
async def fresh_app_engine():
    """delete_stored_files opens its own session: give it this loop's engine."""
    with (
        patch.object(database_module, "_engine", None),
        patch.object(database_module, "_session_factory", None),
    ):
        yield
        if database_module._engine is not None:
            await database_module._engine.dispose()


async def _path_of(db_session, interview_id: str) -> str:
    result = await db_session.execute(
        select(Interview.storage_path).where(Interview.id == uuid.UUID(interview_id))
    )
    return result.scalar_one()


@pytest.mark.parametrize(
    "path",
    [
        "{other}/{file}/secret.txt",
        "{me}/../{other}/secret.txt",
        "{me}/",
        "{me}extra/{file}/x.txt",
        "",
    ],
)
async def test_cannot_register_a_file_outside_own_prefix(client, pool, path):
    me = (await client.get("/api/auth/me", headers=AUTH_HEADER)).json()["id"]
    response = await client.post(
        "/api/interviews",
        json={
            "filename": "x.txt",
            "file_type": "txt",
            "file_size_bytes": 1,
            "storage_path": path.format(me=me, other=uuid.uuid4(), file=uuid.uuid4()),
        },
        headers=AUTH_HEADER,
    )
    assert response.status_code == 400
    await wait_for_pending_enqueues()
    assert pool.jobs == []


async def test_deleting_interviews_deletes_their_files(client, db_session, pool):
    one = await create_test_interview(client, filename="one.txt")
    two = await create_test_interview(client, filename="two.txt")
    expected = {await _path_of(db_session, i["id"]) for i in (one, two)}

    single = await client.delete(f"/api/interviews/{one['id']}", headers=AUTH_HEADER)
    bulk = await client.post(
        "/api/interviews/bulk-delete",
        json={"interview_ids": [two["id"]]},
        headers=AUTH_HEADER,
    )
    await wait_for_pending_enqueues()

    assert single.status_code == 204
    assert bulk.json()["success_count"] == 1
    assert set(pool.deleted_paths()) == expected


@pytest.mark.parametrize("endpoint", ["/api/users/me/data", "/api/users/me"])
async def test_wiping_a_user_deletes_only_their_files(
    multi_client, db_session, pool, endpoint  # noqa: F811
):
    tag = uuid.uuid4().hex[:10]
    multi_client.act_as(f"files-{tag}", f"files-{tag}@spec10xtest.com", "Files")
    await multi_client.get("/api/specs", headers=AUTH_HEADER)
    user = (
        await db_session.execute(select(User).where(User.firebase_uid == f"files-{tag}"))
    ).scalar_one()
    own = f"{user.id}/{uuid.uuid4()}/a.txt"
    # Sample data and synced interviews have no uploaded file of the user's.
    for path in (own, "demo/sample.txt", ""):
        db_session.add(
            Interview(
                user_id=user.id,
                filename="a.txt",
                file_type=FileType.txt,
                storage_path=path,
                status=InterviewStatus.done,
            )
        )
    await db_session.commit()

    with patch("app.api.users.firebase_auth.delete_user") as firebase_delete:
        response = await multi_client.delete(endpoint, headers=AUTH_HEADER)
    await wait_for_pending_enqueues()

    assert response.status_code == 204
    assert pool.deleted_paths() == [own]
    assert firebase_delete.called == (endpoint == "/api/users/me")


async def test_failed_account_delete_keeps_login_and_files(
    multi_client, db_session, pool  # noqa: F811
):
    """If the database delete fails, the Firebase login must survive: losing it
    alone would leave the data behind with its email free to register again."""
    tag = uuid.uuid4().hex[:10]
    multi_client.act_as(f"keep-{tag}", f"keep-{tag}@spec10xtest.com", "Keep")
    await create_test_interview(multi_client, filename="keep.txt")

    with (
        patch("app.api.users.firebase_auth.delete_user") as firebase_delete,
        patch(
            "sqlalchemy.ext.asyncio.AsyncSession.delete",
            side_effect=RuntimeError("database down"),
        ),
    ):
        response = await multi_client.delete("/api/users/me", headers=AUTH_HEADER)
    await wait_for_pending_enqueues()

    assert response.status_code == 500
    firebase_delete.assert_not_called()
    assert pool.deleted_paths() == []


async def test_files_still_in_use_are_kept(client, db_session, pool, fresh_app_engine):
    kept = await _path_of(db_session, (await create_test_interview(client))["id"])
    gone = f"{uuid.uuid4()}/{uuid.uuid4()}/gone.txt"

    with patch("app.services.file_deletion.delete_file") as delete_file:
        failed = await delete_stored_files([kept, gone])

    assert failed == []
    assert [call.args[0] for call in delete_file.call_args_list] == [gone]


async def test_job_retries_then_gives_up_when_storage_is_down(fresh_app_engine):
    path = f"{uuid.uuid4()}/{uuid.uuid4()}/a.txt"
    with patch(
        "app.services.file_deletion.delete_file", side_effect=OSError("storage down")
    ):
        with pytest.raises(Retry):
            await delete_stored_files_job({"job_try": 1}, [path])
        last = await delete_stored_files_job(
            {"job_try": FILE_DELETION_MAX_TRIES}, [path]
        )
    assert last == {"deleted": 0, "failed": 1}


async def test_upload_urls_are_signed_for_the_public_host():
    """In docker compose the API talks to minio:9000, which no browser can
    resolve. Signing must also work without reaching the public host."""
    with (
        patch.object(storage, "_minio_signing_client", None),
        patch.object(storage.settings, "storage_backend", "minio"),
        patch.object(storage.settings, "minio_endpoint", "minio:9000"),
        patch.object(storage.settings, "minio_public_endpoint", "files.invalid:9000"),
    ):
        assert storage.generate_upload_url("u/f/a.txt").startswith(
            "http://files.invalid:9000/"
        )
        assert storage.generate_download_url("u/f/a.txt").startswith(
            "http://files.invalid:9000/"
        )
