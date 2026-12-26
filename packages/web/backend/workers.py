"""Live status of procrastinate worker processes, for the admin view.

Reads procrastinate's own tables (procrastinate_workers, procrastinate_jobs)
directly — there's no procrastinate API for "what is each worker doing right
now", and this is the only place that information lives. Postgres-only:
SQLite deployments run jobs in-process (backend/runner.py) with no worker
fleet to report on.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import asyncpg
from arti_core.jobs.models import StageStatus
from arti_core.jobs.registry import JobNotFoundError, JobRegistry

# procrastinate's worker heartbeat is frequent (a few seconds); this gives
# real margin before calling a worker stale rather than just tripping
# between two ordinary heartbeats.
_STALE_AFTER_SECONDS = 30


def _asyncpg_dsn(sqlalchemy_url: str) -> str:
    """ "postgresql+asyncpg://..." -> "postgresql://..." — asyncpg.connect()
    wants a plain DSN, not a SQLAlchemy "+driver" URL."""
    scheme, _, rest = sqlalchemy_url.partition("://")
    return f"{scheme.split('+', 1)[0]}://{rest}"


@dataclass
class WorkerJob:
    id: str
    short_id: str
    topic: str
    status: str
    current_stage: str | None
    owner_email: str | None


@dataclass
class WorkerStatus:
    worker_id: int
    last_heartbeat: datetime
    alive: bool
    current_job: WorkerJob | None


async def _current_stage_label(registry: JobRegistry, job_id: str) -> str | None:
    """The job's own current stage, e.g. "Research" or "Revision Round 2".

    Job.current_stage is never actually set by the orchestrator during a
    real run (only JobStatus is) — the stages table, written by
    StageTracker on every stage start/complete, is the real live signal
    (it's what JobDetail's own stage timeline already reads). Prefers a
    RUNNING stage; falls back to the most recently created one (e.g. between
    one stage completing and the next one starting) so this doesn't flicker
    to "no stage" for the normal gaps between stages.
    """
    stages = await registry.get_stages(job_id)
    if not stages:
        return None
    running = next((s for s in reversed(stages) if s.status == StageStatus.RUNNING), None)
    return (running or stages[-1]).stage_label


async def _owner_email(registry: JobRegistry, owner_id: str | None) -> str | None:
    """None for a job with no owner (pre-auth or CLI-created), not an error."""
    if owner_id is None:
        return None
    user = await registry.get_user_by_id(owner_id)
    return user.email if user else None


async def list_worker_status(dsn: str, registry: JobRegistry) -> list[WorkerStatus]:
    """One row per procrastinate worker process (each maps 1:1 to a `worker`
    container replica) — idle, or the job it's currently running along with
    that job's own current_stage, for "which part of which job" visibility
    without tailing logs."""
    conn = await asyncpg.connect(_asyncpg_dsn(dsn))
    try:
        rows = await conn.fetch(
            """
            SELECT w.id AS worker_id, w.last_heartbeat, j.args->>'job_id' AS job_id
            FROM procrastinate_workers w
            LEFT JOIN procrastinate_jobs j
                ON j.worker_id = w.id AND j.status = 'doing'
            ORDER BY w.id
            """
        )
    finally:
        await conn.close()

    now = datetime.now(UTC)
    statuses = []
    for row in rows:
        current_job = None
        if row["job_id"] is not None:
            try:
                job = await registry.get_job(row["job_id"])
                current_job = WorkerJob(
                    id=job.id,
                    short_id=job.short_id,
                    topic=job.topic,
                    status=job.status.value,
                    current_stage=await _current_stage_label(registry, job.id),
                    owner_email=await _owner_email(registry, job.owner_id),
                )
            except JobNotFoundError:
                # Job was deleted (e.g. an admin's delete) between the two
                # queries — reads as idle rather than erroring the whole page.
                pass
        statuses.append(
            WorkerStatus(
                worker_id=row["worker_id"],
                last_heartbeat=row["last_heartbeat"],
                alive=(now - row["last_heartbeat"]).total_seconds() < _STALE_AFTER_SECONDS,
                current_job=current_job,
            )
        )
    return statuses
