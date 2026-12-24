"""
Check that everything Spec10x depends on works with the settings in use.

    python -m app.scripts.check_setup              # everything
    python -m app.scripts.check_setup --skip-ai    # without the paid model calls

Run it where the worker runs, with the same settings and service account: that
is what decides whether the app has the permissions it needs. Each part is tried
for real, the way the app uses it. Nothing stays behind: the test file is deleted
and the database rows are rolled back. The AI checks make six small model calls.
Exits with 1 if something needs fixing.
"""

from __future__ import annotations

import argparse
import asyncio
import enum
import logging
import shutil
import sys
import tempfile
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import text

import app.core.auth as auth
import app.core.storage as storage
from app.core.config import get_settings
from app.core.database import disable_sql_echo, get_session_factory
from app.models import (
    AskMessage,
    FileType,
    Interview,
    InterviewStatus,
    MessageRole,
    TranscriptChunk,
    User,
)

settings = get_settings()

BACKEND_DIR = Path(__file__).resolve().parents[2]
# Synthetic voices, so it contains nobody's words
SAMPLE_RECORDING = Path(__file__).with_name("sample_call.mp3")
SAMPLE_INTERVIEW = (
    "Interviewer: What slows you down the most?\n"
    "Priya: Exporting the report takes forever. I wait for it every Monday, and "
    "then I miss the team meeting.\n"
    "Interviewer: What would help?\n"
    "Priya: If it ran overnight, I would get my Monday mornings back."
)
GOOGLE_TOKEN_CERTS = (
    "https://www.googleapis.com/robot/v1/metadata/x509/"
    "securetoken@system.gserviceaccount.com"
)
CONNECT_TIMEOUT = 20
MODEL_TIMEOUT = 180


class Status(str, enum.Enum):
    ok = "OK"
    warn = "WARNING"
    fail = "PROBLEM"
    skip = "SKIPPED"


@dataclass(slots=True)
class Result:
    name: str
    status: Status
    detail: str
    fix: str = ""


class Problem(Exception):
    """A check failed for a reason we can explain."""

    def __init__(self, detail: str, fix: str = ""):
        super().__init__(detail)
        self.fix = fix


# ─── Helpers ─────────────────────────────────────────────


def describe(exc: BaseException) -> str:
    """An error in one line, without any password or key from the settings."""
    if isinstance(exc, TimeoutError):
        return "no answer in time"
    exc = getattr(exc, "orig", None) or exc
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    message = lines[0] if lines else type(exc).__name__
    secrets = {
        settings.minio_secret_key,
        settings.app_secret_key,
        urlsplit(settings.database_url).password,
        urlsplit(settings.redis_url).password,
    }
    for secret in secrets - {None, ""}:
        message = message.replace(secret, "***")
    return message[:300].rstrip(". ")


def is_local(url: str) -> bool:
    return urlsplit(url).hostname in ("localhost", "127.0.0.1", "::1")


def explain_ai_error(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if type(exc).__name__ in ("DefaultCredentialsError", "RefreshError"):
        return (
            "Run `gcloud auth application-default login`, or point "
            "GOOGLE_APPLICATION_CREDENTIALS at a service account key. In Google "
            "Cloud, the service account of the service is used instead."
        )
    if code == 403:
        return (
            "Enable the Vertex AI API in the project, and give the service account "
            'the role "Vertex AI User" (roles/aiplatform.user).'
        )
    if code == 404:
        return (
            "The model is not available there. Use GCP_LOCATION=global and "
            "GEMINI_MODEL=gemini-3.1-flash-lite, or remove both to get the defaults."
        )
    if code == 429:
        return "The project's Vertex AI quota is used up. Wait, or request more."
    return ""


# ─── Checks ──────────────────────────────────────────────


async def check_settings() -> Result:
    name = "Settings"
    origins = [origin.strip() for origin in settings.cors_origins.split(",")]
    frontend = settings.frontend_url.rstrip("/")
    if frontend not in origins:
        raise Problem(
            f"the website {frontend} may not call the API",
            f"Add it to CORS_ORIGINS (now: {settings.cors_origins}), without a slash at the end.",
        )
    if settings.app_env == "development" and not is_local(settings.backend_url):
        return Result(
            name,
            Status.warn,
            "running in development mode on a public address, which writes every "
            "database query, customer data included, to the logs",
            "Set APP_ENV=production.",
        )
    return Result(name, Status.ok, f"{settings.app_env} mode, website {frontend}")


async def check_database() -> Result:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    where = urlsplit(settings.database_url)
    async with asyncio.timeout(CONNECT_TIMEOUT):
        async with get_session_factory()() as db:
            try:
                await db.execute(text("SELECT 1"))
            except Exception as exc:
                raise Problem(
                    f"cannot connect to {where.hostname}: {describe(exc)}",
                    "Check DATABASE_URL, and that this machine may reach the database.",
                ) from exc
            if (await db.scalar(text("SELECT to_regtype('vector')::text"))) is None:
                raise Problem(
                    "the pgvector extension is missing",
                    "Run `CREATE EXTENSION vector` in the database, then "
                    "`alembic upgrade head`.",
                )
            has_versions = await db.scalar(
                text("SELECT to_regclass('alembic_version')::text")
            )
            current = (
                await db.scalar(text("SELECT version_num FROM alembic_version"))
                if has_versions
                else None
            )

    config = Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    latest = ScriptDirectory.from_config(config).get_current_head()
    if current != latest:
        raise Problem(
            f"the tables are {'out of date' if current else 'not created yet'}",
            "Run `alembic upgrade head` in the backend folder.",
        )
    return Result(
        "Database", Status.ok, f"connected to {where.hostname}, tables are up to date"
    )


async def check_queue() -> Result:
    import redis.asyncio as aioredis
    from arq.constants import health_check_key_suffix

    from app.workers.worker import WorkerSettings

    name = "Queue and worker"
    client = aioredis.from_url(settings.redis_url)
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await client.ping()
            heartbeat = await client.get(WorkerSettings.queue_name + health_check_key_suffix)
    except Exception as exc:
        raise Problem(
            f"cannot connect to Redis: {describe(exc)}",
            "Check REDIS_URL, and that this machine may reach Redis.",
        ) from exc
    finally:
        await client.aclose()
    if heartbeat is None:
        return Result(
            name,
            Status.warn,
            "Redis works, but no worker has reported in the last hour. Without one, "
            "uploads stay queued",
            "Start the worker: python -m arq app.workers.worker.WorkerSettings",
        )
    return Result(name, Status.ok, "Redis works and a worker is running")


async def check_login() -> Result:
    name = "Login"
    auth._init_firebase()
    if auth._firebase_app is None:
        if settings.app_env != "development":
            raise Problem(
                "Firebase is not set up, so nobody can sign in",
                "Set FIREBASE_PROJECT_ID, and FIREBASE_SERVICE_ACCOUNT_PATH if this "
                "does not run in Google Cloud.",
            )
        if not is_local(settings.backend_url):
            raise Problem(
                "anyone can sign in without a password: this is a public address in "
                "development mode without Firebase",
                "Set APP_ENV=production and FIREBASE_PROJECT_ID.",
            )
        return Result(name, Status.ok, "local mock user, no Firebase needed")

    from firebase_admin import auth as firebase_auth

    # Sign-in tokens are verified with these keys.
    async with httpx.AsyncClient(timeout=CONNECT_TIMEOUT) as client:
        response = await client.get(GOOGLE_TOKEN_CERTS)
    if response.status_code != 200:
        raise Problem(
            f"cannot fetch Google's sign-in keys (HTTP {response.status_code})",
            "Allow outgoing requests to www.googleapis.com.",
        )
    try:
        await asyncio.to_thread(firebase_auth.get_user, "spec10x-setup-check")
    except firebase_auth.UserNotFoundError:
        pass  # The expected answer: the project exists and we may ask it
    except Exception as exc:
        return Result(
            name,
            Status.warn,
            "sign-in tokens can be verified, but accounts cannot be managed, so "
            f"deleting an account would leave its login behind: {describe(exc)}",
            f'Check that FIREBASE_PROJECT_ID ({settings.firebase_project_id}) is right, '
            'and give the service account the role "Firebase Authentication Admin".',
        )
    return Result(
        name,
        Status.ok,
        f"Firebase project {settings.firebase_project_id} answers. Also sign in once on "
        "the website, because it has its own Firebase settings",
    )


def _reachable_from_here(url: str) -> tuple[str, dict[str, str]]:
    """Signed URLs are for the browser's address of MinIO. Inside a container
    that is unreachable, so connect to the internal address and keep the host the
    signature was made for."""
    if settings.storage_backend != "minio" or not settings.minio_public_endpoint:
        return url, {}
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=settings.minio_endpoint)), {"Host": parts.netloc}


async def check_storage() -> Result:
    is_gcs = settings.storage_backend == "gcs"
    bucket = settings.gcs_bucket if is_gcs else settings.minio_bucket
    # The shape of a real upload, so that clean_orphaned_files would find it if
    # this were interrupted before deleting it
    path = f"{uuid.uuid4()}/{uuid.uuid4()}/setup-check.txt"
    content = b"Written by app.scripts.check_setup"
    origin = settings.cors_origins.split(",")[0].strip()

    try:
        signed_url = await asyncio.to_thread(storage.generate_upload_url, path, "text/plain")
    except Exception as exc:
        raise Problem(
            f"cannot create upload links for bucket {bucket}: {describe(exc)}",
            "Set GCP_SERVICE_ACCOUNT_EMAIL, and give that account the role "
            '"Service Account Token Creator" on itself.'
            if is_gcs
            else "Check the MINIO_ settings, that MinIO is running and that the bucket exists.",
        ) from exc

    url, headers = _reachable_from_here(signed_url)
    async with httpx.AsyncClient(timeout=CONNECT_TIMEOUT) as client:
        try:
            upload = await client.put(
                url, content=content, headers={**headers, "Content-Type": "text/plain"}
            )
            preflight = await client.options(
                url,
                headers={
                    **headers,
                    "Origin": origin,
                    "Access-Control-Request-Method": "PUT",
                    "Access-Control-Request-Headers": "content-type",
                },
            )
            public = await client.get(urlunsplit(urlsplit(url)._replace(query="")), headers=headers)
        except httpx.HTTPError as exc:
            raise Problem(
                f"cannot reach the storage server: {type(exc).__name__}",
                "Check the storage settings and the network.",
            ) from exc
    if upload.status_code != 200:
        raise Problem(
            f"uploading to bucket {bucket} was refused (HTTP {upload.status_code})",
            "Check that the bucket exists, and give the service account the role "
            '"Storage Object Admin" on it.',
        )

    try:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "copy.txt"
            await asyncio.to_thread(storage.download_file, path, str(target))
            if target.read_bytes() != content:
                raise Problem(f"bucket {bucket} returned different content than was stored")
    except Problem:
        raise
    except Exception as exc:
        raise Problem(
            f"the worker cannot read files from bucket {bucket}: {describe(exc)}",
            'Give the service account the role "Storage Object Admin" on the bucket.',
        ) from exc
    finally:
        # Deleting is a check of its own: without the permission, files of
        # deleted interviews would silently stay in storage.
        try:
            await asyncio.to_thread(storage.delete_file, path)
            delete_error = None
        except Exception as exc:
            delete_error = exc
    if delete_error is not None:
        raise Problem(
            f"files cannot be deleted, so deleting an interview would leave its "
            f"upload behind: {describe(delete_error)}",
            'Give the service account the role "Storage Object Admin" on the bucket, '
            f"then delete {path} by hand.",
        )

    if public.status_code == 200:
        raise Problem(
            f"anyone with a link can read uploads: bucket {bucket} is public",
            "Remove public access (allUsers) from the bucket.",
        )
    if preflight.headers.get("access-control-allow-origin") not in ("*", origin):
        raise Problem(
            f"browsers may not upload from {origin}",
            "Allow PUT with the Content-Type header from that address in the bucket's "
            "CORS settings (gsutil cors set cors.json gs://BUCKET).",
        )
    return Result(
        "File storage", Status.ok, f"bucket {bucket}: upload, read and delete work, and it is private"
    )


async def check_analysis() -> Result:
    from app.services.analysis import analyze_transcript

    async with asyncio.timeout(MODEL_TIMEOUT):
        analysis = await asyncio.to_thread(analyze_transcript, SAMPLE_INTERVIEW)
    exact = [
        insight
        for insight in analysis.insights
        if insight.quote_verified and not insight.is_interviewer_voice
    ]
    if not exact:
        return Result(
            "AI analysis",
            Status.warn,
            f"{settings.gemini_model} answers, but found nothing the customer said in a "
            "simple interview",
            "Try another GEMINI_MODEL.",
        )
    return Result(
        "AI analysis",
        Status.ok,
        f'{settings.gemini_model} found {len(exact)} insight(s), such as "{exact[0].title}"',
    )


async def check_transcription() -> Result:
    from app.services.transcription import transcribe

    name = "Transcription"
    if shutil.which("ffmpeg") is None:
        return Result(
            name,
            Status.warn,
            "not tried, because ffmpeg is not installed here. Without it the worker "
            "cannot read audio and video",
            "Build the worker from Dockerfile.worker, which includes ffmpeg, and run "
            "this check there.",
        )
    async with asyncio.timeout(MODEL_TIMEOUT):
        transcript = await asyncio.to_thread(transcribe, str(SAMPLE_RECORDING))
    missing = [word for word in ("report", "monday") if word not in transcript.casefold()]
    if missing:
        return Result(
            name,
            Status.warn,
            f"works, but did not recognize {' and '.join(missing)} in a clear recording",
            "Try another GEMINI_MODEL.",
        )
    return Result(name, Status.ok, "a sample recording was understood")


async def check_ask() -> Result:
    from app.services.embeddings import _real_embeddings
    from app.services.qa import _real_answer

    async with get_session_factory()() as db:
        try:
            tag = uuid.uuid4().hex
            user = User(
                firebase_uid=f"setup-check-{tag}",
                email=f"{tag}@setup-check.invalid",
                name="Setup check",
            )
            db.add(user)
            await db.flush()
            interview = Interview(
                user_id=user.id,
                filename="setup-check.txt",
                file_type=FileType.txt,
                storage_path="",
                status=InterviewStatus.done,
            )
            db.add(interview)
            await db.flush()
            async with asyncio.timeout(MODEL_TIMEOUT):
                [embedding] = await asyncio.to_thread(_real_embeddings, [SAMPLE_INTERVIEW])
                db.add(
                    TranscriptChunk(
                        interview_id=interview.id,
                        chunk_index=0,
                        content=SAMPLE_INTERVIEW,
                        embedding=embedding,
                    )
                )
                await db.flush()
                # "that" only makes sense with the question before it
                history = [
                    AskMessage(role=MessageRole.user, content="What slows Priya down?"),
                    AskMessage(role=MessageRole.assistant, content="Exporting reports."),
                ]
                response = await _real_answer(
                    db, user.id, "On which day of the week does that bother her?", history
                )
        finally:
            await db.rollback()

    if "monday" not in response.answer.casefold() or not response.citations:
        return Result(
            "Ask",
            Status.warn,
            "answers, but got a simple follow-up question wrong or cited nothing",
            "Try another GEMINI_MODEL.",
        )
    return Result("Ask", Status.ok, "answered a follow-up question and cited its source")


# ─── Running them ────────────────────────────────────────


async def run(name: str, check: Callable[[], Awaitable[Result]], *, is_ai: bool = False) -> Result:
    try:
        return await check()
    except Problem as exc:
        return Result(name, Status.fail, str(exc), exc.fix)
    except Exception as exc:
        return Result(
            name, Status.fail, describe(exc), explain_ai_error(exc) if is_ai else ""
        )


def show(result: Result) -> None:
    print(f"{result.status.value:<8} {result.name}: {result.detail}.")
    if result.fix:
        print(f"         Fix: {result.fix}")


async def check_all(*, skip_ai: bool = False) -> list[Result]:
    results: list[Result] = []

    def add(result: Result) -> Result:
        results.append(result)
        show(result)
        return result

    add(await run("Settings", check_settings))
    database = add(await run("Database", check_database))
    add(await run("Queue and worker", check_queue))
    add(await run("Login", check_login))
    add(await run("File storage", check_storage))

    ai_checks = [
        ("AI analysis", check_analysis),
        ("Transcription", check_transcription),
        ("Ask", check_ask),
    ]
    reason = "left out with --skip-ai" if skip_ai else ""
    if not skip_ai and settings.gcp_project_id in ("", "your-gcp-project-id"):
        reason = "GCP_PROJECT_ID is not set. The app runs without its AI features"
    for name, check in ai_checks:
        why = reason
        if not why and name == "Ask" and database.status == Status.fail:
            why = "needs the database"
        if why:
            add(Result(name, Status.skip, why))
            continue
        if add(await run(name, check, is_ai=True)).status == Status.fail:
            # The next ones would most likely fail for the same reason.
            reason = f"{name} has to work first"
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Check that everything Spec10x needs works.")
    parser.add_argument("--skip-ai", action="store_true", help="leave out the paid model calls")
    args = parser.parse_args()
    disable_sql_echo()
    # The services log their own errors. Here, the results say what matters.
    logging.disable(logging.CRITICAL)

    results = asyncio.run(check_all(skip_ai=args.skip_ai))

    def count(status: Status) -> int:
        return sum(result.status == status for result in results)

    print(
        f"\n{count(Status.ok)} of {len(results)} checks passed, "
        f"{count(Status.fail)} problem(s), {count(Status.warn)} warning(s), "
        f"{count(Status.skip)} skipped."
    )
    return 1 if count(Status.fail) else 0


if __name__ == "__main__":
    sys.exit(main())
