"""The procrastinate app and the job-running task it dispatches to workers.

Only meaningful against real Postgres (backend.db.is_postgres) — procrastinate
has no SQLite connector. backend/runner.py routes here instead of the
in-process asyncio.Task path when the deployment is Postgres-backed; run the
worker with:

    python -m backend.worker
"""

from __future__ import annotations

import logging

import procrastinate

from backend.api.config import Settings, get_settings

logger = logging.getLogger(__name__)


def _psycopg_dsn(sqlalchemy_url: str) -> str:
    """ "postgresql+asyncpg://..." -> "postgresql://..." — procrastinate's
    connector is psycopg3-based and doesn't understand SQLAlchemy's "+driver"
    suffix (same conversion backend.pg_broadcast needs for asyncpg)."""
    scheme, _, rest = sqlalchemy_url.partition("://")
    return f"{scheme.split('+', 1)[0]}://{rest}"


_UNCONFIGURED_DSN = "postgresql://unconfigured/unconfigured"


def build_app(settings: Settings | None = None) -> procrastinate.App:
    """Constructing this never connects to Postgres (psycopg_pool connects
    lazily, on first use) — deliberate, so importing this module doesn't
    require AGENTIC_DB_URL to be set. SQLite deployments (backend.db.
    is_postgres() is False) import this module for its task registration but
    never call open_async()/run_worker_async() on the result, so the
    placeholder DSN below is never dialed."""
    settings = settings or get_settings()
    dsn = _psycopg_dsn(settings.db_url) if settings.db_url else _UNCONFIGURED_DSN
    connector = procrastinate.PsycopgConnector(conninfo=dsn)
    return procrastinate.App(connector=connector)


# Module-level so both the API process (deferring tasks) and `python -m
# backend.worker` (consuming them) share one configured app with the same
# registered task — procrastinate's own convention (PROCRASTINATE_APP points
# at a module path like this one).
app = build_app()


@app.task(name="run_pipeline_job", pass_context=True, retry=False)
async def run_pipeline_job(
    context: procrastinate.JobContext,
    *,
    job_id: str,
    kind: str,
    state: dict | None = None,
) -> None:
    """Runs one pipeline session: fresh start, resume, or gate-triggered
    continuation. `kind` is "new" (`state` carries the full initial
    PipelineState) or "resume" (`state` is None — loaded from the checkpoint).

    retry=False is deliberate: a job that failed or was cancelled for budget
    should not be silently retried by procrastinate. Resuming is the user's
    explicit action via POST /jobs/{id}/resume or answering a gate, not
    something that should happen automatically.
    """
    from backend.db import open_registry
    from backend.worker import run_job

    settings = get_settings()
    registry = open_registry(settings)
    try:
        await run_job(context, settings, registry, job_id=job_id, kind=kind, initial_state=state)
    finally:
        await registry.dispose()
