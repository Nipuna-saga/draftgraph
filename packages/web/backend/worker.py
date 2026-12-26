"""The real Phase 5 execution engine: a standalone worker process.

Run separately from the API:

    python -m backend.worker

Claims jobs deferred by backend.queue_app.run_pipeline_job via procrastinate
(Postgres SELECT ... FOR UPDATE SKIP LOCKED under the hood) and runs them to
completion, parking, or cancellation — the API process only ever enqueues.

Unlike the interim in-process runner (backend/runner.py, still the SQLite/
local-dev path), this process shares no memory with the API: progress is
communicated entirely through the database (jobs.live_cost_usd etc., set by
snapshot_live_usage) and Postgres LISTEN/NOTIFY (backend/pg_broadcast.py),
never through Python objects.
"""

from __future__ import annotations

import asyncio
import logging

import procrastinate
from arti_core.jobs.registry import JobRegistry
from arti_core.state import PipelineState

from backend import budget as budget_mod
from backend import pg_broadcast, slack
from backend.api.config import Settings
from backend.orchestrator_factory import build_orchestrator, load_state

logger = logging.getLogger(__name__)


async def run_job(
    context: procrastinate.JobContext,
    settings: Settings,
    registry: JobRegistry,
    *,
    job_id: str,
    kind: str,
    initial_state: dict | None,
) -> None:
    """Executes one pipeline session for `job_id`. Raises
    procrastinate.exceptions.JobAborted if the run stopped early (budget or a
    cooperative cancellation request) — never a bare asyncio.CancelledError,
    which procrastinate's dispatch loop would treat as real task cancellation
    rather than "this job paused, resumable later"."""
    assert settings.db_url is not None  # only called when is_postgres(settings)
    dsn = settings.db_url

    orch = await build_orchestrator(settings, registry, job_id)

    async def on_checkpoint(_job_id: str, state: PipelineState) -> None:
        live_cost = orch.current_cost()
        in_tok, out_tok = orch.current_tokens()
        await registry.snapshot_live_usage(job_id, live_cost, in_tok, out_tok)
        await pg_broadcast.notify(dsn, job_id, "checkpoint")

        if settings.budget_usd is not None:
            # Every worker's in-flight spend, not just this job's (whose
            # snapshot was written just above): with several workers running
            # at once, checking only our own session would let the total
            # overshoot the ceiling by everyone else's.
            spent = (await budget_mod.get_status(settings, registry)).spent
            if spent >= settings.budget_usd:
                orch.cancel_reason = (
                    f"Budget exceeded (${spent:.2f} spent of ${settings.budget_usd:.2f} allocated)"
                )
                raise asyncio.CancelledError(orch.cancel_reason)

        # Cooperative external cancellation (a future "stop this job" button
        # would call procrastinate's own cancel_job_by_id_async(..., abort=True)
        # — that's what should_abort() reflects here) uses the same signal.
        if context.should_abort():
            orch.cancel_reason = orch.cancel_reason or "Cancelled"
            raise asyncio.CancelledError(orch.cancel_reason)

    orch.on_checkpoint = on_checkpoint

    if kind == "new":
        assert initial_state is not None, "kind='new' requires the initial PipelineState"
        state = PipelineState.model_validate(initial_state)
    else:
        job = await registry.get_job(job_id)
        state = await load_state(registry, job_id, job.project_path)

    try:
        await orch.run(state, job_id)
    except asyncio.CancelledError:
        # orch.run() already persisted PAUSED status + cancel_reason. Translate
        # to procrastinate's own vocabulary rather than letting a bare
        # CancelledError escape this function — see the module/function
        # docstrings for why that distinction matters here.
        raise procrastinate.exceptions.JobAborted(orch.cancel_reason or "Cancelled") from None
    finally:
        await registry.clear_live_usage(job_id)
        await pg_broadcast.notify(dsn, job_id, "done")
        await slack.notify_session_end(settings, registry, job_id, reason=orch.cancel_reason)


async def _main() -> None:  # pragma: no cover — the real process entrypoint;
    # starting an actual infinite worker loop isn't something a unit test
    # should do. The mechanism it wraps (app.open_async + run_worker_async
    # claiming and running a real deferred task) was verified against a
    # throwaway Postgres server while landing Phase 5.
    logging.basicConfig(level=logging.INFO)
    from backend.queue_app import app

    async with app.open_async():
        logger.info("Worker started, listening for jobs")
        # Defaults already match what we want: concurrency=1 (one job at a
        # time per process — run more worker processes for real concurrency),
        # listen_notify=True (near-instant pickup via Postgres NOTIFY rather
        # than polling fetch_job_polling_interval).
        await app.run_worker_async()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(_main())
