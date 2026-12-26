"""FastAPI dependencies: registry access, current user, and job lookup."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from arti_core.jobs.models import Job, User, UserRole
from arti_core.jobs.registry import AmbiguousJobIdError, JobNotFoundError, JobRegistry

from backend.auth import SESSION_COOKIE_NAME, verify_session_token


def get_registry(request: Request) -> JobRegistry:
    """The process-wide registry, created during app startup.

    `JobRegistry` opens a connection per call rather than holding one, so a
    single instance is safe to share across requests.
    """
    return request.app.state.registry


RegistryDep = Annotated[JobRegistry, Depends(get_registry)]


async def get_current_user(request: Request, registry: RegistryDep) -> User:
    """Resolve the signed session cookie into a User, or 401.

    Deliberately generic on failure (missing cookie, tampered/expired token,
    or a user id that no longer exists all get the same "Not authenticated")
    so nothing about *why* auth failed leaks to the client.
    """
    token = request.cookies.get(SESSION_COOKIE_NAME)
    settings = request.app.state.settings
    user_id = token and verify_session_token(token, settings.session_secret)
    user = await registry.get_user_by_id(user_id) if user_id else None
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]


async def get_current_admin(user: CurrentUserDep) -> User:
    if user.role != UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


AdminDep = Annotated[User, Depends(get_current_admin)]


async def load_job(job_id: str, registry: RegistryDep, user: CurrentUserDep) -> Job:
    """Resolve a full or partial job id, mapping registry errors to HTTP status.

    Also enforces per-user ownership (Phase 4): a job owned by someone else
    404s exactly like a nonexistent job — never 403 — so the API never
    confirms that an id exists to someone who shouldn't see it. Admins bypass
    this and can load any job. Jobs with no owner (pre-auth or CLI-created)
    stay reachable by id for any logged-in user; they just won't show up in a
    non-admin's job list, which filters strictly by owner_id.
    """
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AmbiguousJobIdError as exc:
        # A partial id matching several jobs is the client's problem to
        # disambiguate, not a server error — 409 with the candidate list.
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if user.role != UserRole.ADMIN and job.owner_id is not None and job.owner_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"No job found matching '{job_id}'")
    return job


JobDep = Annotated[Job, Depends(load_job)]
