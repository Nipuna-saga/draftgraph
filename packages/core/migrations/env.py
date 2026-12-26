"""Alembic environment, configured for the async engine and both dialects.

URL resolution order:
  1. AGENTIC_DB_URL  — a full SQLAlchemy URL (used for Postgres)
  2. AGENTIC_DB      — a plain SQLite file path, wrapped into a URL
  3. data/jobs.db    — the CLI default

Existing SQLite databases were created by `JobRegistry.initialize()` rather than
Alembic, so they have no `alembic_version` table. Adopt them with:

    alembic stamp head

which records the current revision without re-running the initial migration
against tables that already exist.
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from arti_core.jobs.schema import metadata_obj

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = metadata_obj


def _resolve_url() -> str:
    url = os.getenv("AGENTIC_DB_URL")
    if url:
        return url
    db_path = os.getenv("AGENTIC_DB", "data/jobs.db")
    return f"sqlite+aiosqlite:///{db_path}"


def run_migrations_offline() -> None:
    """Emit SQL to stdout instead of running it (`alembic upgrade head --sql`)."""
    context.configure(
        url=_resolve_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # SQLite cannot ALTER most columns in place, so batch mode is required
        # for future column changes to work on the CLI's database.
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _resolve_url()

    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
