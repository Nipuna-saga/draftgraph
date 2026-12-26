"""WebSocket push for a running job.

Polling worked but meant the page could sit stale until the next tick, and
staring at a page that "sometimes needs a refresh" is exactly the complaint
this replaces. Two backends, chosen by deployment (backend.db.is_postgres):

- SQLite / interim runner: backend.events' in-process pub/sub. The checkpoint
  hook and this endpoint share a process, so the full payload is published
  directly — see backend/runner.py.
- Postgres / queue: backend.pg_broadcast's LISTEN/NOTIFY. The worker running
  the job is a *different* process from the one serving this connection, so
  the NOTIFY only carries "something changed" — this handler re-fetches
  current state from the jobs table and reshapes it into the same payload the
  in-process path sends, so the frontend doesn't need to know which backend
  produced it.

Message shapes (identical either way):
    {"type": "checkpoint", "job_status": str, "tasks": [...], "live_cost_usd": float,
     "live_input_tokens": int, "live_output_tokens": int}
    {"type": "done"}
"""

from __future__ import annotations

import contextlib
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from arti_core.jobs.models import UserRole
from arti_core.jobs.registry import JobNotFoundError, JobRegistry
from arti_core.state import PipelineState

from backend import events, pg_broadcast
from backend.auth import SESSION_COOKIE_NAME, verify_session_token
from backend.db import is_postgres

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ws"])


@router.websocket("/ws/jobs/{job_id}")
async def job_updates(websocket: WebSocket, job_id: str) -> None:
    # Read from this app instance's own state, not the process-wide cached
    # get_settings() — the two can differ in tests, and there's no reason to
    # prefer the cached one when app.state already has the real answer.
    settings = websocket.app.state.settings
    registry: JobRegistry = websocket.app.state.registry

    # Auth/ownership checked before accept() — a browser can open a raw
    # WebSocket to any job_id, bypassing every HTTP-level check on the REST
    # endpoints, so this mirrors deps.load_job's cookie check + 404-not-403
    # ownership rule rather than trusting the caller. Can't reuse JobDep
    # directly: FastAPI's Depends(Request) chain doesn't resolve against a
    # WebSocket connection.
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    user_id = token and verify_session_token(token, settings.session_secret)
    user = await registry.get_user_by_id(user_id) if user_id else None
    if user is None:
        await websocket.close(code=4401)
        return
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        await websocket.close(code=4404)
        return
    if user.role != UserRole.ADMIN and job.owner_id is not None and job.owner_id != user.id:
        await websocket.close(code=4404)
        return

    await websocket.accept()

    try:
        if is_postgres(settings):
            assert settings.db_url is not None
            async with pg_broadcast.subscribe(settings.db_url, job_id) as queue:
                await _relay_from_postgres(websocket, queue, registry, job_id)
        else:
            queue = events.subscribe(job_id)
            try:
                await _relay_in_process(websocket, queue)
            finally:
                events.unsubscribe(job_id, queue)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("WebSocket for job %s failed", job_id)
    finally:
        with contextlib.suppress(RuntimeError):
            await websocket.close()


async def _relay_in_process(websocket: WebSocket, queue) -> None:
    while True:
        payload = await queue.get()
        await websocket.send_json(payload)
        if payload.get("type") == "done":
            break


async def _relay_from_postgres(
    websocket: WebSocket, queue, registry: JobRegistry, job_id: str
) -> None:
    while True:
        notification = await queue.get()
        if notification.get("event") == "done":
            await websocket.send_json({"type": "done"})
            break
        if notification.get("event") == "checkpoint":
            await websocket.send_json(await _fetch_checkpoint_payload(registry, job_id))


async def _fetch_checkpoint_payload(registry: JobRegistry, job_id: str) -> dict:
    job = await registry.get_job(job_id)
    stored = await registry.load_state(job_id)
    tasks: list[dict] = []
    if stored is not None:
        tasks = [t.model_dump(mode="json") for t in PipelineState.model_validate(stored).tasks]
    return {
        "type": "checkpoint",
        "job_status": job.status.value,
        "tasks": tasks,
        "live_cost_usd": job.live_cost_usd or 0.0,
        "live_input_tokens": job.live_input_tokens or 0,
        "live_output_tokens": job.live_output_tokens or 0,
    }
