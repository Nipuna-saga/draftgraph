"""Runs pipeline jobs, choosing an execution path by dialect.

Postgres deployments enqueue onto the procrastinate-backed queue
(backend/queue_app.py); a separate `python -m backend.worker` process claims
and runs them — see backend/worker.py for that path's checkpoint handling
(live-cost snapshot to the DB, Postgres LISTEN/NOTIFY broadcast, cooperative
budget cancellation).

SQLite deployments (local dev, most of the test suite — procrastinate has no
SQLite connector) keep the interim in-process runner: resuming a job spawns an
asyncio.Task in this process, one at a time, with its own in-memory checkpoint
hook. This module is the single place that decides which path a call uses, so
neither path leaks into the API routers.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from arti_core.orchestrator import Orchestrator
from arti_core.state import PipelineState

from backend import budget, events, slack
from backend.db import is_postgres
from backend.orchestrator_factory import build_orchestrator, load_state

if TYPE_CHECKING:
    from arti_core.jobs.models import Job
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings

logger = logging.getLogger(__name__)

# In-process path only: one running job per API process, keyed tracking rather
# than a bare flag so callers can report *which* job is running.
_running: dict[str, asyncio.Task] = {}
# The live Orchestrator for the in-process job, so current_cost()/
# current_tokens() are queryable without waiting for usage.json.
_orchestrators: dict[str, Orchestrator] = {}


class JobAlreadyRunningError(Exception):
    pass


def _in_process_running_job_id() -> str | None:
    for job_id, task in _running.items():
        if not task.done():
            return job_id
    return None


def _make_checkpoint_hook(
    settings: Settings, registry: JobRegistry, job_id: str, orch: Orchestrator
):
    """In-process path only — the queue path's equivalent lives in
    backend/worker.py, since it needs the DB snapshot + Postgres NOTIFY
    instead of an in-memory dict and pub/sub."""

    async def _on_checkpoint(_job_id: str, state: PipelineState) -> None:
        live_cost = orch.current_cost()
        in_tok, out_tok = orch.current_tokens()
        # The registry's JobStatus (created/running/awaiting_input/...), not
        # state.status — that's PipelineState's own phase enum (researching,
        # writing, ...), a different set of values the frontend's status
        # badge and gate/status-transition logic don't know how to read.
        job = await registry.get_job(job_id)
        events.publish(
            job_id,
            {
                "type": "checkpoint",
                "job_status": job.status.value,
                "tasks": [t.model_dump(mode="json") for t in state.tasks],
                "live_cost_usd": round(live_cost, 6),
                "live_input_tokens": in_tok,
                "live_output_tokens": out_tok,
            },
        )

        if settings.budget_usd is None:
            return
        spent = await budget.compute_spent(registry, {job_id: live_cost})
        if spent < settings.budget_usd:
            return

        orch.cancel_reason = (
            f"Budget exceeded (${spent:.2f} spent of ${settings.budget_usd:.2f} allocated)"
        )
        task = _running.get(job_id)
        if task is not None and not task.done():
            logger.warning("Cancelling job %s: %s", job_id, orch.cancel_reason)
            task.cancel()

    return _on_checkpoint


@dataclass(frozen=True)
class LiveUsage:
    """A running job's in-flight session: spend not yet in its usage.json."""

    cost_usd: float
    input_tokens: int
    output_tokens: int


async def live_usage(settings: Settings, registry: JobRegistry) -> dict[str, LiveUsage]:
    """In-flight usage of every running job, keyed by job id; empty when
    nothing runs. On Postgres each worker process may be running a job, so
    this can hold several — totals must sum them all. In-process (SQLite)
    there's at most one."""
    if is_postgres(settings):
        return {
            job.id: LiveUsage(
                cost_usd=job.live_cost_usd or 0.0,
                input_tokens=job.live_input_tokens or 0,
                output_tokens=job.live_output_tokens or 0,
            )
            for job in await registry.list_jobs_with_live_usage()
        }
    job_id = _in_process_running_job_id()
    orch = _orchestrators.get(job_id) if job_id is not None else None
    if job_id is None or orch is None:
        return {}
    in_tok, out_tok = orch.current_tokens()
    return {job_id: LiveUsage(orch.current_cost(), in_tok, out_tok)}


async def running_job_id(settings: Settings, registry: JobRegistry) -> str | None:
    """A job currently executing, if any — across whichever process is
    actually running it. On Postgres that's the oldest of possibly several,
    so it answers "is anything running", never "how much is being spent"
    (that's live_usage)."""
    if is_postgres(settings):
        return next(iter(await live_usage(settings, registry)), None)
    return _in_process_running_job_id()


async def start_new(
    settings: Settings, registry: JobRegistry, job_id: str, state: PipelineState
) -> None:
    """Kick off a fresh job with the state the create endpoint built."""
    if is_postgres(settings):
        from backend.queue_app import run_pipeline_job

        queue_job_id = await run_pipeline_job.defer_async(
            job_id=job_id, kind="new", state=state.model_dump(mode="json")
        )
        await registry.set_queue_job_id(job_id, queue_job_id)
        return
    await _start_in_process(settings, registry, job_id, initial_state=state)


async def start_resume(
    settings: Settings, registry: JobRegistry, job_id: str, project_path: str
) -> None:
    """Kick off a background resume of a parked or paused job."""
    if is_postgres(settings):
        from backend.queue_app import run_pipeline_job

        queue_job_id = await run_pipeline_job.defer_async(job_id=job_id, kind="resume")
        await registry.set_queue_job_id(job_id, queue_job_id)
        return
    await _start_in_process(settings, registry, job_id, project_path=project_path)


class CannotCancelError(Exception):
    pass


async def cancel_job(settings: Settings, registry: JobRegistry, job: Job) -> None:
    """Cooperatively stops a running job.

    Postgres path: sets abort_requested on the deferred task via
    procrastinate, which the worker's on_checkpoint already polls
    (context.should_abort()) — same mechanism the budget guard uses, just
    triggered by a person instead of a spend ceiling. Only takes effect at
    the next checkpoint (between stages), not mid-LLM-call. If the queued
    task has already ended without our own status catching up (an orphaned
    RUNNING job — see the comment below), self-heals to PAUSED instead of
    raising, since there's nothing left to actually cancel.

    SQLite path: cancels the in-process asyncio.Task directly — orch.run()
    already handles asyncio.CancelledError by persisting PAUSED status (see
    arti_core/orchestrator.py), the same path the budget guard's task.cancel()
    already exercises.
    """
    if is_postgres(settings):  # pragma: no cover — needs a real procrastinate
        # server (job_manager has no faithful mock); covered by
        # tests/test_cancel_job_live.py, gated on AGENTIC_TEST_PG_DSN like
        # test_pg_broadcast.py/test_workers.py already are.
        from backend.queue_app import app

        if job.queue_job_id is None:
            raise CannotCancelError(f"Job {job.short_id} has no recorded queue job id")
        cancelled = await app.job_manager.cancel_job_by_id_async(job.queue_job_id, abort=True)
        if not cancelled:
            # cancel_job_by_id_async only returns False when the queue task
            # is no longer in todo/doing — i.e. it already ended (most
            # commonly an ungraceful worker restart killing the process
            # mid-run, before it could persist PAUSED back to our own jobs
            # table: see arti_core/orchestrator.py's CancelledError handler, which
            # never gets to run if the process is SIGKILLed instead of
            # cooperatively cancelled). There's nothing left to abort, and
            # leaving our own status at RUNNING forever would make this job
            # permanently stuck — neither Resume nor Delete accept a
            # RUNNING job, and a second Stop would hit this exact branch
            # again. Self-heal to PAUSED instead of erroring.
            from arti_core.jobs.models import JobStatus

            await registry.update_job_status(
                job.id,
                JobStatus.PAUSED,
                error="Orphaned: the worker process ended without reporting back",
            )
        return

    task = _running.get(job.id)
    if task is None or task.done():
        raise CannotCancelError(f"Job {job.short_id} is not currently running in this process")
    orch = _orchestrators.get(job.id)
    if orch is not None:
        orch.cancel_reason = "Cancelled by user"
    task.cancel()


async def _start_in_process(
    settings: Settings,
    registry: JobRegistry,
    job_id: str,
    *,
    initial_state: PipelineState | None = None,
    project_path: str = "",
) -> None:
    """SQLite path: run a job in the background — returns as soon as the
    orchestrator is built (one quick DB read for model_settings overrides),
    not once the job finishes; progress is observable through the job's
    status and checkpoint, which the orchestrator persists as it goes."""
    current = _in_process_running_job_id()
    if current is not None:
        raise JobAlreadyRunningError(f"Job {current} is already running in this process")

    orch = await build_orchestrator(settings, registry, job_id)
    orch.on_checkpoint = _make_checkpoint_hook(settings, registry, job_id, orch)
    _orchestrators.clear()  # drop the previous job's orchestrator
    _orchestrators[job_id] = orch

    async def _run() -> None:
        try:
            state = initial_state or await load_state(registry, job_id, project_path)
            await orch.run(state, job_id)
        except Exception:
            # The orchestrator already recorded the failure on the job; this log
            # is for the server operator, not the user.
            logger.exception("Background run of job %s failed", job_id)
        finally:
            events.publish(job_id, {"type": "done"})
            await slack.notify_session_end(settings, registry, job_id, reason=orch.cancel_reason)

    _running.clear()  # drop finished task handles
    _running[job_id] = asyncio.create_task(_run())
