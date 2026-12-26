"""Gate endpoints: the write path that lets a browser answer a parked job.

GET  /jobs/{id}/gate   — the pending question, or 204 if the job isn't waiting
POST /jobs/{id}/gate   — record the answer and resume the job in the background

Answer shapes are documented in backend/gates.py. Resolution and resume are two
steps rather than one transaction for now; the Postgres-queue worker tier
(pipeline plan §8) collapses them into a single transactional enqueue.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Response, status
from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.jobs.models import JobStatus

from backend import runner
from backend.api.deps import JobDep, RegistryDep
from backend.api.routers.jobs import check_budget
from backend.api.schemas import GateAnswer, GateOut

if TYPE_CHECKING:
    from arti_core.jobs.gates import Gate
    from arti_core.jobs.models import Job
    from arti_core.jobs.registry import JobRegistry

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jobs", tags=["gates"])


@router.get(
    "/{job_id}/gate",
    response_model=GateOut,
    responses={204: {"description": "Job is not waiting on any decision"}},
)
async def get_pending_gate(job: JobDep, registry: RegistryDep) -> GateOut | Response:
    """The decision this job is parked on, with the payload the UI renders
    (proposed queries, angles, or image prompts)."""
    for kind in GateKind:
        gate = await registry.find_gate(job.id, kind, GateStatus.PENDING)
        if gate is not None:
            return GateOut.from_gate(gate)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{job_id}/gate", response_model=GateOut)
async def answer_gate(job: JobDep, registry: RegistryDep, answer: GateAnswer) -> GateOut:
    """Record the human's answer and kick off a background resume.

    The resumed run re-enters the parked gate task, which consumes the answer
    and continues — see backend/gates.py for the parking protocol.
    """
    return GateOut.from_gate(await submit_answer(registry, job, answer))


async def submit_answer(
    registry: JobRegistry, job: Job, answer: GateAnswer, *, gate_id: str | None = None
) -> Gate:
    """answer_gate's work, shared with Slack's gate buttons (routers/slack.py)
    so both go through the same checks. `gate_id`, when given, must be the
    pending gate's — a button from an earlier, already-answered question
    gets a 409 rather than answering whatever is pending now. Raises
    HTTPException (409, 422, 402) for the caller to report."""
    pending = None
    for kind in GateKind:
        pending = await registry.find_gate(job.id, kind, GateStatus.PENDING)
        if pending is not None:
            break
    if pending is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is not waiting on a gate",
        )
    if gate_id is not None and pending.id != gate_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="That question was already answered — this job has moved on",
        )

    problem = answer.validate_for(GateKind(pending.kind))
    if problem is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=problem)

    # Local import, resolved at call time — see check_budget's comment.
    from backend.api.config import get_settings
    from backend.db import is_postgres

    settings = get_settings()
    if not is_postgres(settings):
        running = await runner.running_job_id(settings, registry)
        if running is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Job {running} is currently running; try again when it parks or finishes",
            )
    if job.status in (JobStatus.AWAITING_INPUT, JobStatus.PAUSED):
        # Only gate on budget when this answer would actually spawn a run —
        # recording the answer itself costs nothing.
        await check_budget(registry)

    await registry.resolve_gate(pending.id, answer.model_dump(exclude_none=True))

    if job.status in (JobStatus.AWAITING_INPUT, JobStatus.PAUSED):
        await runner.start_resume(settings, registry, job.id, job.project_path)

    resolved = await registry.find_gate(job.id, pending.kind, GateStatus.RESOLVED)
    # The background run may already have consumed it — either way the answer
    # was durably recorded, so report the gate as resolved.
    return resolved or pending.model_copy(
        update={"answer": answer.model_dump(exclude_none=True), "status": GateStatus.RESOLVED}
    )
