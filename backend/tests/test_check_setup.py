"""
The setup check must notice real problems, explain them, keep secrets out of its
output, and leave nothing behind.
"""

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest
from firebase_admin import auth as firebase_auth
from google.auth.exceptions import DefaultCredentialsError
from google.genai import types
from google.genai.errors import ClientError
from sqlalchemy import func, select

import app.core.auth as auth
import app.scripts.check_setup as check_setup
from app.models import User
from app.scripts.check_setup import Problem, Status, describe, explain_ai_error
from tests.test_evidence_accuracy import app_engine  # noqa: F401 (fixture)

pytestmark = pytest.mark.asyncio


def _settings(**values):
    stack = ExitStack()
    for name, value in values.items():
        stack.enter_context(patch.object(check_setup.settings, name, value))
    return stack


PUBLIC = {
    "backend_url": "https://api.example.com",
    "frontend_url": "https://app.example.com",
    "cors_origins": "https://app.example.com",
}


def _model(*, understands: bool):
    """Answers each kind of request the checks make."""

    def generate(*, contents, config, **_):
        if isinstance(contents, list):
            assert len(contents[0].inline_data.data) > 10_000  # the sample recording
            text = "Customer: The report, every Monday." if understands else "Customer: Hello."
            stop = SimpleNamespace(finish_reason=types.FinishReason.STOP)
            return SimpleNamespace(text=text, candidates=[stop])
        if "Interview Excerpts" in contents:
            assert "What slows Priya down?" in contents
            answer = {
                "answer": "On **Monday**." if understands else "I do not know.",
                "citations": [{"excerpt": 1, "quote": "I wait for it every Monday"}],
            }
            return Mock(text=json.dumps(answer))
        quote = "Exporting the report takes forever." if understands else "Nobody said this at all."
        insight = {
            "category": "pain_point", "title": "Slow exports", "quote": quote,
            "theme_suggestion": "Report Export", "sentiment": "negative", "confidence": 0.9,
        }
        return Mock(text=json.dumps({"insights": [insight], "speakers": []}))

    return generate


@pytest.mark.parametrize("understands, expected", [(True, Status.ok), (False, Status.warn)])
async def test_ai_checks_run_for_real_and_leave_nothing(
    db_session, app_engine, mock_genai_client_global, capsys, understands, expected  # noqa: F811
):
    models = mock_genai_client_global.models
    models.generate_content.side_effect = _model(understands=understands)
    models.embed_content.return_value = Mock(embeddings=[Mock(values=[0.1] * 768)])

    with _settings(gcp_project_id="real-project"):
        results = {r.name: r for r in await check_setup.check_all()}

    for name in ("AI analysis", "Transcription", "Ask"):
        assert results[name].status == expected, results[name]
    assert results["Database"].status == Status.ok
    assert results["File storage"].status == Status.ok
    leftovers = await db_session.scalar(
        select(func.count()).select_from(User).where(User.email.endswith("@setup-check.invalid"))
    )
    assert leftovers == 0


async def test_ai_problems_are_explained_once(app_engine, mock_genai_client_global, capsys):  # noqa: F811
    error = ClientError(404, {"error": {"code": 404, "message": "model not found"}})
    mock_genai_client_global.models.generate_content.side_effect = error
    with _settings(gcp_project_id="real-project"):
        results = {r.name: r for r in await check_setup.check_all()}
    assert results["AI analysis"].status == Status.fail
    assert "GCP_LOCATION=global" in results["AI analysis"].fix
    assert results["Transcription"].status == results["Ask"].status == Status.skip
    assert "PROBLEM  AI analysis" in capsys.readouterr().out


async def test_skip_ai_makes_no_model_calls(app_engine, mock_genai_client_global, capsys):  # noqa: F811
    with _settings(gcp_project_id="real-project"):
        results = await check_setup.check_all(skip_ai=True)
    assert [r.status for r in results[-3:]] == [Status.skip] * 3
    mock_genai_client_global.models.generate_content.assert_not_called()


@pytest.mark.parametrize(
    "error, hint",
    [
        (DefaultCredentialsError("not found"), "gcloud auth application-default login"),
        (ClientError(403, {"error": {}}), "roles/aiplatform.user"),
        (ClientError(429, {"error": {}}), "quota"),
        (ValueError("something else"), ""),
    ],
)
async def test_ai_hints(error, hint):
    assert hint in explain_ai_error(error)


async def test_output_never_contains_secrets():
    with _settings(
        database_url="postgresql+asyncpg://u:db-secret@h/x",
        redis_url="redis://:redis-secret@h/0",
        minio_secret_key="minio-secret",
        app_secret_key="app-secret",
    ):
        message = describe(
            RuntimeError("failed: db-secret redis-secret minio-secret app-secret\nmore")
        )
    assert message == "failed: *** *** *** ***"
    assert describe(TimeoutError()) == "no answer in time"


async def test_outdated_tables(app_engine):  # noqa: F811
    with patch("alembic.script.ScriptDirectory.from_config") as script:
        script.return_value.get_current_head.return_value = "a-newer-version"
        with pytest.raises(Problem, match="out of date") as exc:
            await check_setup.check_database()
    assert "alembic upgrade head" in exc.value.fix


async def test_worker_heartbeat():
    import redis.asyncio as aioredis
    from arq.constants import health_check_key_suffix

    from app.workers.worker import WorkerSettings

    key = WorkerSettings.queue_name + health_check_key_suffix
    client = aioredis.from_url(check_setup.settings.redis_url)
    try:
        await client.delete(key)
        assert (await check_setup.check_queue()).status == Status.warn
        await client.set(key, "alive", ex=30)
        assert (await check_setup.check_queue()).status == Status.ok
    finally:
        await client.delete(key)
        await client.aclose()


async def test_settings_for_a_public_address():
    with _settings(app_env="production", **PUBLIC):
        assert (await check_setup.check_settings()).status == Status.ok
    with _settings(app_env="development", **PUBLIC):
        assert (await check_setup.check_settings()).status == Status.warn
    with _settings(**{**PUBLIC, "cors_origins": "https://app.example.com/"}):
        with pytest.raises(Problem, match="may not call the API"):
            await check_setup.check_settings()


@pytest.mark.parametrize(
    "app_env, expected",
    [("production", "nobody can sign in"), ("development", "anyone can sign in")],
)
async def test_public_address_without_firebase(app_env, expected):
    with (
        _settings(app_env=app_env, **PUBLIC),
        patch.object(auth, "_init_firebase"),
        patch.object(auth, "_firebase_app", None),
    ):
        with pytest.raises(Problem, match=expected):
            await check_setup.check_login()


@pytest.mark.parametrize(
    "answer, expected",
    [
        (firebase_auth.UserNotFoundError("no such user"), Status.ok),
        (PermissionError("denied"), Status.warn),
    ],
)
async def test_firebase_permissions(answer, expected):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    with (
        _settings(app_env="production", firebase_project_id="p", **PUBLIC),
        patch.object(auth, "_init_firebase"),
        patch.object(auth, "_firebase_app", object()),
        patch.object(check_setup.httpx, "AsyncClient", return_value=client),
        patch.object(firebase_auth, "get_user", side_effect=answer),
    ):
        assert (await check_setup.check_login()).status == expected


def _storage_server(*, put=200, public=403, cors="*"):
    def handle(request):
        if request.method == "PUT":
            return httpx.Response(put)
        if request.method == "OPTIONS":
            return httpx.Response(200, headers={"access-control-allow-origin": cors} if cors else {})
        return httpx.Response(public)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize(
    "server, delete_error, expected",
    [
        ({}, None, None),
        ({"put": 403}, None, "uploading .* was refused"),
        ({"public": 200}, None, "anyone with a link can read uploads"),
        ({"cors": None}, None, "browsers may not upload"),
        ({"cors": "https://elsewhere.example.com"}, None, "browsers may not upload"),
        ({}, PermissionError("denied"), "cannot be deleted"),
    ],
)
async def test_storage_problems(server, delete_error, expected):
    deleted = Mock(side_effect=delete_error)

    def download(path, target):
        with open(target, "wb") as copy:
            copy.write(b"Written by app.scripts.check_setup")

    with (
        patch.object(check_setup.httpx, "AsyncClient", return_value=_storage_server(**server)),
        patch.object(check_setup.storage, "generate_upload_url", return_value="http://s.test/f?sig=1"),
        patch.object(check_setup.storage, "download_file", download),
        patch.object(check_setup.storage, "delete_file", deleted),
    ):
        if expected is None:
            assert (await check_setup.check_storage()).status == Status.ok
        else:
            with pytest.raises(Problem, match=expected):
                await check_setup.check_storage()
    # Whatever was uploaded is removed again, also when another check fails.
    assert deleted.called == (server.get("put", 200) == 200)
