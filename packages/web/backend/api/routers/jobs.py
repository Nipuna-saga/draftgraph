"""Read-only job endpoints (Phase 0).

Every route here is a thin projection over `JobRegistry` and the on-disk
`state.json` — no pipeline execution, no writes. That keeps Phase 0 completely
safe for the CLI while validating the API boundary and response schemas.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from arti_core.jobs.models import JobStatus, UserRole
from arti_core.state import PipelineState

from backend.api.deps import AdminDep, CurrentUserDep, JobDep, RegistryDep
from backend.api.schemas import (
    ArticleOut,
    ArtifactOut,
    CostOut,
    ImageCost,
    JobCostEstimateOut,
    JobCreate,
    JobDetail,
    JobSummary,
    ModelCost,
    ReviewOut,
    RevisionRound,
    StageOut,
    SuggestTopicsOut,
    SuggestTopicsRequest,
    SupervisorVerdictOut,
    TaskOut,
)
from backend.costs import estimate_new_job_cost, read_usage
from backend.topics import suggest_topics

if TYPE_CHECKING:
    from arti_core.jobs.models import Job, User
    from arti_core.jobs.registry import JobRegistry

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jobs", tags=["jobs"])


async def check_budget(registry: RegistryDep) -> None:
    """Raise 402 if the configured spend ceiling is already reached.

    Checked before starting or resuming a run — not a substitute for the
    mid-run guard in backend/runner.py, which catches a job that crosses the
    ceiling while it's executing. This one stops a *new* run from starting
    when there's no budget left at all.
    """
    from backend import budget as budget_mod
    from backend.api.config import get_settings

    settings = get_settings()
    if settings.budget_usd is None:
        return
    status_ = await budget_mod.get_status(settings, registry)
    if status_.remaining is not None and status_.remaining <= 0:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            detail=(
                f"Budget exhausted: ${status_.spent:.2f} spent of "
                f"${status_.allocated:.2f} allocated"
            ),
        )


@router.get("", response_model=list[JobSummary])
async def list_jobs(
    registry: RegistryDep,
    user: CurrentUserDep,
    job_status: JobStatus | None = Query(default=None, alias="status"),
    tag: str | None = None,
    search: str | None = Query(default=None, description="Substring match on topic"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[JobSummary]:
    jobs = await registry.list_jobs(
        status=job_status,
        topic_search=search,
        tag=tag,
        limit=limit,
        offset=offset,
        owner_id=None if user.role == UserRole.ADMIN else user.id,
    )
    return [JobSummary.from_job(j) for j in jobs]


@router.get(
    "/cost-estimate",
    response_model=JobCostEstimateOut,
    responses={204: {"description": "No completed articles yet — nothing to estimate from"}},
)
async def get_job_cost_estimate(
    registry: RegistryDep,
    user: CurrentUserDep,
    word_count: int = Query(default=1200, ge=100, le=10_000),
) -> JobCostEstimateOut | Response:
    """Registered before /{job_id} on purpose — a static path segment under
    this prefix would otherwise be swallowed by that catch-all."""
    estimate = await estimate_new_job_cost(registry, user.id, word_count)
    if estimate is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return JobCostEstimateOut(
        avg_cost_usd=round(estimate.avg_cost_usd, 6),
        avg_input_tokens=estimate.avg_input_tokens,
        avg_output_tokens=estimate.avg_output_tokens,
        sample_size=estimate.sample_size,
        matched_by_word_count=estimate.matched_by_word_count,
    )


@router.post("/suggest-topics", response_model=SuggestTopicsOut)
async def suggest_article_topics(
    body: SuggestTopicsRequest, registry: RegistryDep, user: CurrentUserDep
) -> SuggestTopicsOut:
    """Registered before /{job_id} on purpose — see get_job_cost_estimate's
    note above. A one-shot LLM call for the New Article form's "Suggest a
    topic" button; not tied to any job."""
    from backend.api.config import get_settings

    settings = get_settings()
    try:
        topics = await suggest_topics(settings, registry, body.hint, body.count)
    except Exception as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, detail=f"Could not generate topic suggestions: {exc}"
        ) from exc
    return SuggestTopicsOut(topics=topics)


@router.get("/{job_id}", response_model=JobDetail)
async def get_job(job: JobDep) -> JobDetail:
    return JobDetail.from_job(job)


@router.get("/{job_id}/stages", response_model=list[StageOut])
async def get_job_stages(job: JobDep, registry: RegistryDep) -> list[StageOut]:
    stages = await registry.get_stages(job.id)
    return [StageOut.from_stage(s) for s in stages]


@router.get("/{job_id}/tasks", response_model=list[TaskOut])
async def get_job_tasks(job: JobDep, registry: RegistryDep) -> list[TaskOut]:
    """The scheduler's task-graph snapshot, read from the database.

    Reads `jobs.state` rather than the job folder's `state.json`, so this
    endpoint needs no access to the worker's filesystem — which is what lets the
    API and worker run on separate machines.

    Returns an empty list for jobs with no checkpoint, or ones that predate
    task-graph checkpointing: they ran under the old fixed-phase orchestrator and
    have no graph to show. Use `/stages` for their execution history.
    """
    stored = await registry.load_state(job.id)
    if stored is None:
        return []

    try:
        state = PipelineState.model_validate(stored)
    except Exception as exc:
        # A malformed checkpoint shouldn't 500 the dashboard — surface it as
        # something the UI can render as "unreadable".
        logger.warning("Could not parse stored state for job %s: %s", job.short_id, exc)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Stored state for job {job.short_id} could not be parsed",
        ) from exc

    return [TaskOut.from_task(t) for t in state.tasks]


@router.get("/{job_id}/cost", response_model=CostOut)
async def get_job_cost(job: JobDep) -> CostOut:
    """Token usage and spend, aggregated from the job's `usage.json`.

    Returns an all-zero breakdown (not a 404) for jobs that never reached the
    end of a run, since "no usage recorded yet" is a normal state the dashboard
    should render as $0.00 rather than an error.
    """
    usage = read_usage(job.project_path)
    return CostOut(
        per_model=[
            ModelCost(
                provider=m.provider,
                model=m.model,
                calls=m.calls,
                input_tokens=m.input_tokens,
                output_tokens=m.output_tokens,
                cost_usd=m.cost_usd,
            )
            for m in usage.per_model
        ],
        images=ImageCost(
            model=usage.images.model,
            generated=usage.images.generated,
            failed=usage.images.failed,
            cost_usd=usage.images.cost_usd,
        ),
        sessions=usage.sessions,
        total_input_tokens=usage.total_input_tokens,
        total_output_tokens=usage.total_output_tokens,
        total_cost_usd=round(usage.total_cost_usd, 6),
    )


# ── Write path (interim in-process runner; the Phase 5 queue replaces the
#    execution mechanics, not these endpoints' contracts) ─────────────────────


@router.post("", response_model=JobDetail, status_code=status.HTTP_201_CREATED)
async def create_job(registry: RegistryDep, user: CurrentUserDep, body: JobCreate) -> JobDetail:
    """Create a job and start it — enqueued on Postgres (concurrent jobs run
    across however many worker processes are up), or as a background task in
    this process on SQLite (409 if one's already running — the interim
    runner's one-at-a-time limit, not a limit the queue path shares).

    The run parks at the first human gate (query review); poll
    GET /jobs/{id}/gate to render it.
    """
    return JobDetail.from_job(await start_job(registry, user, body))


async def start_job(registry: JobRegistry, user: User, body: JobCreate) -> Job:
    """create_job's work, shared with Slack's /write (routers/slack.py) so a
    job started there goes through the same checks. Raises HTTPException
    (409 busy, 402 budget) for the caller to report."""
    from arti_core.state import PipelineState, PipelineStatus

    from backend import runner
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
    await check_budget(registry)

    project_path = _new_project_path(settings.projects_dir, body.topic)
    preferences = body.to_preferences()

    job = await registry.create_job(
        topic=body.topic,
        preferences=preferences,
        project_path=str(project_path),
        config=settings.pipeline_config,
        owner_id=user.id,
    )
    state = PipelineState(
        job_id=job.id,
        topic=body.topic,
        preferences=preferences,
        project_path=str(project_path),
        status=PipelineStatus.IDLE,
    )
    await runner.start_new(settings, registry, job.id, state)
    return job


@router.post("/{job_id}/resume", response_model=JobDetail, status_code=status.HTTP_202_ACCEPTED)
async def resume_job(job: JobDep, registry: RegistryDep) -> JobDetail:
    """Resume a paused or failed job from its checkpoint.

    Jobs parked at a gate resume through POST /jobs/{id}/gate instead — without
    an answer they would immediately park again, so this returns 409 and points
    there. 409 likewise for completed/running jobs, which have nothing to resume.
    """
    from backend import runner
    from backend.api.config import get_settings
    from backend.db import is_postgres

    if job.status == JobStatus.AWAITING_INPUT:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is waiting on a gate — answer it via POST /jobs/{{id}}/gate",
        )
    if job.status not in (JobStatus.PAUSED, JobStatus.FAILED):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is {job.status.value}; only paused or failed jobs can resume",
        )

    settings = get_settings()
    if not is_postgres(settings):
        running = await runner.running_job_id(settings, registry)
        if running is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Job {running} is currently running; try again when it parks or finishes",
            )
    await check_budget(registry)

    await runner.start_resume(settings, registry, job.id, job.project_path)
    return JobDetail.from_job(job)


@router.post("/{job_id}/cancel", response_model=JobDetail, status_code=status.HTTP_202_ACCEPTED)
async def cancel_running_job(job: JobDep, registry: RegistryDep) -> JobDetail:
    """Stop a running job. Cooperative, not instant: it takes effect at the
    next checkpoint (between stages), same mechanism the budget guard
    already uses — so the response's status may still read RUNNING; poll or
    watch the socket for it to actually flip to PAUSED."""
    from backend import runner
    from backend.api.config import get_settings

    if job.status != JobStatus.RUNNING:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is {job.status.value}; only a running job can be stopped",
        )

    settings = get_settings()
    try:
        await runner.cancel_job(settings, registry, job)
    except runner.CannotCancelError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return JobDetail.from_job(job)


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job: JobDep, registry: RegistryDep, _admin: AdminDep) -> None:
    """Admin-only: permanently remove a job's DB record, gates, stages, and
    project folder (article, research, images — everything on disk). Blocked
    while the job is actively running since a worker mid-run still has that
    row's id in memory and would fail trying to check it in."""
    if job.status == JobStatus.RUNNING:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is currently running; cancel or wait for it to finish first",
        )
    await registry.delete_job(job.id, delete_files=True)


def _new_project_path(projects_dir: Path, topic: str) -> Path:
    """Timestamped folder like the CLI's, so web and CLI jobs sit side by side."""
    from datetime import datetime

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = "".join(c if c.isalnum() else "_" for c in topic.lower())[:40]
    path = projects_dir / f"{ts}_{slug}"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ── Final article ─────────────────────────────────────────────────────────────


@router.get("/{job_id}/article", response_model=ArticleOut)
async def get_job_article(job: JobDep) -> ArticleOut:
    """The finished article's markdown, preferring the with-images variant.

    Reads `jobs.final_article_markdown` first — the pipeline mirrors it there
    on harmonize/export, so this needs no filesystem access to the job folder
    (the point: the worker running the job and the API serving this request
    are not guaranteed to be the same machine). Falls back to disk for jobs
    that finished before that column existed.
    """
    if job.final_article_markdown is not None:
        return ArticleOut(
            markdown=job.final_article_markdown, has_images=job.final_article_has_images
        )

    final_dir = Path(job.project_path) / "final"
    for name in ("article_with_images.md", "article.md"):
        path = final_dir / name
        if path.exists():
            return ArticleOut(
                markdown=path.read_text(),
                has_images=name == "article_with_images.md",
            )
    raise HTTPException(
        status.HTTP_404_NOT_FOUND,
        detail=f"Job {job.short_id} has no exported article yet",
    )


@router.get("/{job_id}/images/{file_name}")
async def get_job_image(job: JobDep, file_name: str) -> FileResponse:
    """Serve one generated image from the job folder.

    `file_name` is matched against the actual directory listing rather than
    joined into a path, so traversal sequences can never resolve outside it.
    """
    images_dir = Path(job.project_path) / "images"
    if images_dir.is_dir():
        for candidate in images_dir.iterdir():
            if candidate.name == file_name and candidate.suffix in (".png", ".jpg", ".webp"):
                return FileResponse(candidate)
    raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"No image {file_name!r}")


@router.get("/{job_id}/artifact", response_model=ArtifactOut)
async def get_job_artifact(job: JobDep, path: str = Query(...)) -> ArtifactOut:
    """Raw content of one output file inside the job folder — what a stage's
    `output_path` (from GET /jobs/{id}/stages) points at, e.g.
    "research/merged.md" or "plan/angles.json". Answers "what did
    Research: researcher_2 actually produce" without needing filesystem
    access to the job folder.

    `path` is resolved against the job's own project_path and rejected if it
    would land outside it (same traversal concern as the images endpoint,
    generalized here since output_path spans several subdirectories rather
    than one fixed one).
    """
    base = Path(job.project_path).resolve()
    target = (base / path).resolve()
    if not target.is_relative_to(base) or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"No artifact at {path!r}")

    try:
        content = target.read_text()
    except UnicodeDecodeError:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail="Artifact is not text"
        ) from None
    return ArtifactOut(path=path, content=content)


@router.get("/{job_id}/review", response_model=ReviewOut)
async def get_job_review(job: JobDep, registry: RegistryDep) -> ReviewOut:
    """Reviewer voting and revision history — the "why" behind a
    review_round/revise_sections node in the task graph. Empty (not 404) for
    a job with no checkpoint yet."""
    stored = await registry.load_state(job.id)
    if stored is None:
        return ReviewOut(verdicts=[], revision_history=[])

    try:
        state = PipelineState.model_validate(stored)
    except Exception as exc:
        logger.warning("Could not parse stored state for job %s: %s", job.short_id, exc)
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Stored state for job {job.short_id} could not be parsed",
        ) from exc

    return ReviewOut(
        verdicts=[SupervisorVerdictOut(**v.model_dump()) for v in state.supervisor_verdicts],
        revision_history=[RevisionRound(**r) for r in state.revision_history],
    )
