"""
Spec10x Backend — Application Configuration
"""

import os
from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # App
    app_env: str = "development"
    app_secret_key: str = "change-me-in-production"
    backend_url: str = "http://localhost:8000"
    frontend_url: str = "http://localhost:3000"
    cors_origins: str = "http://localhost:3000"
    # Reject uploads and Ask questions beyond the plan's limits (hosted offering)
    enforce_plan_limits: bool = False

    # Database
    database_url: str = "postgresql+asyncpg://spec10x:spec10x_local@localhost:5432/spec10x"
    database_url_sync: str = "postgresql://spec10x:spec10x_local@localhost:5432/spec10x"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Storage (MinIO for local, GCS for prod)
    storage_backend: str = "minio"
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "spec10x-uploads"
    minio_use_ssl: bool = False
    # Host the *browser* uses for signed URLs, when it differs from
    # minio_endpoint (docker compose: the API reaches MinIO at minio:9000, the
    # browser at localhost:9000). Empty means both use minio_endpoint.
    minio_public_endpoint: str = ""
    minio_region: str = "us-east-1"  # Only used to sign public-endpoint URLs
    gcs_bucket: str = "spec10x-uploads"
    gcp_service_account_email: str = ""

    # Firebase Auth
    firebase_project_id: str = ""
    firebase_service_account_path: str = "./firebase-service-account.json"

    # GCP / Vertex AI
    gcp_project_id: str = ""
    gcp_location: str = "global"
    gemini_model: str = "gemini-3.1-flash-lite"  # Model for analysis + Q&A
    google_application_credentials: str = ""  # Path to GCP service account JSON

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore"
    }


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # Debug: Print key settings to Cloud Run logs
    import logging
    temp_logger = logging.getLogger("app.config")
    temp_logger.info(f"Loaded Settings: project={settings.gcp_project_id}, location={settings.gcp_location}, model={settings.gemini_model}")
    
    # Push GOOGLE_APPLICATION_CREDENTIALS into the OS environment so that
    # google-auth / google-genai can discover it via Application Default
    # Credentials (ADC). pydantic-settings reads .env but does NOT export
    # values as real environment variables.
    if settings.google_application_credentials and not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
        creds_path = os.path.abspath(settings.google_application_credentials)
        if os.path.isfile(creds_path):
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = creds_path
    # Docker Compose mounts an empty file when no credentials were given. Without
    # this, AI features fail with a JSON error instead of "credentials not found".
    env_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if env_path and os.path.exists(env_path) and os.path.getsize(env_path) == 0:
        del os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    return settings

