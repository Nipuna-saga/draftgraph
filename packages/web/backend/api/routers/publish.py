"""Publishing a completed job's article to the site — see backend/publish.py.

Opening the PR and merging it are admin-only: the site is the operator's own
public blog, so publishing to it is an operator decision, not something any
invited account can do. Reading a job's publication status follows the
job's normal visibility (its owner, or an admin).
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from arti_core.jobs.models import JobStatus

from backend import publish as publish_mod
from backend.api.deps import AdminDep, JobDep, RegistryDep
from backend.api.schemas import PublicationOut

router = APIRouter(prefix="/jobs", tags=["publish"])


def _settings():
    # Local import, resolved at call time so tests can monkeypatch
    # backend.api.config.get_settings — same pattern as jobs.py.
    from backend.api.config import get_settings

    settings = get_settings()
    if not settings.publish_enabled:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Publishing isn't configured (AGENTIC_PUBLISH_REPO / AGENTIC_PUBLISH_GITHUB_TOKEN)",
        )
    return settings


@router.get("/{job_id}/publication", response_model=PublicationOut | None)
async def get_publication(job: JobDep, registry: RegistryDep) -> PublicationOut | None:
    """The job's latest publication, refreshed from GitHub — null if it has
    never been published. Polled by the job page while a preview builds."""
    publication = await registry.get_latest_publication(job.id)
    if publication is None:
        return None
    settings = _settings()
    try:
        publication = await publish_mod.refresh_publication(settings, registry, publication)
    except publish_mod.PublishError as exc:
        # Stale is better than nothing here: GitHub being briefly unreachable
        # shouldn't hide what we already know about the PR.
        publish_mod.logger.warning("Could not refresh publication for %s: %s", job.short_id, exc)
    return PublicationOut.from_publication(publication)


@router.post(
    "/{job_id}/publication", response_model=PublicationOut, status_code=status.HTTP_201_CREATED
)
async def open_publication(job: JobDep, admin: AdminDep, registry: RegistryDep) -> PublicationOut:
    """Open a PR on the site repo for this article. Vercel then builds a
    preview of it; nothing goes live until POST .../publication/merge."""
    settings = _settings()
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Job {job.short_id} is {job.status.value}; only completed jobs can be published",
        )
    try:
        publication, warnings = await publish_mod.open_publication(settings, registry, job, admin)
    except publish_mod.PublishValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.errors) from exc
    except publish_mod.PublishConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except publish_mod.PublishError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return PublicationOut.from_publication(publication, warnings)


@router.post("/{job_id}/publication/merge", response_model=PublicationOut)
async def merge_publication(job: JobDep, admin: AdminDep, registry: RegistryDep) -> PublicationOut:
    """Merge the PR — puts the article live. The explicit human approval step."""
    settings = _settings()
    publication = await registry.get_latest_publication(job.id)
    if publication is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail=f"Job {job.short_id} has no open publication"
        )
    try:
        publication = await publish_mod.merge_publication(settings, registry, publication)
    except publish_mod.PublishConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except publish_mod.PublishError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return PublicationOut.from_publication(publication)
