"""
Alembic Environment Configuration

This connects Alembic to our SQLAlchemy models for auto-generating migrations.
"""

from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from alembic import context

# Import our models so Alembic can detect them
from app.models import *  # noqa: F401, F403
from app.core.database import Base

# Alembic Config object
config = context.config

# Set up logging from alembic.ini
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

import os

# Target metadata for auto-generation
target_metadata = Base.metadata

# Override sqlalchemy.url if DATABASE_URL is set in environment
db_url = os.environ.get("DATABASE_URL")
if db_url:
    # The app's URL names the async driver, which migrations cannot use.
    db_url = db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    # Escape % for ConfigParser interpolation
    db_url = db_url.replace("%", "%%")
    config.set_main_option("sqlalchemy.url", db_url)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode — generates SQL without connecting to DB."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode — connects to DB and applies changes."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
