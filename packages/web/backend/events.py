"""In-process pub/sub for pushing job updates to WebSocket clients.

Deliberately in-memory: the interim runner is single-process (backend/runner.py),
so there's exactly one place events originate and no need for Redis pub/sub yet.
Replaced by a real broker (Postgres LISTEN/NOTIFY or Redis) alongside the
worker tier in Phase 5/8, at which point WS handlers subscribe to that instead
of this module — the frontend contract (message shapes) doesn't change.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

_subscribers: dict[str, set[asyncio.Queue]] = defaultdict(set)


def subscribe(job_id: str) -> asyncio.Queue:
    """Register interest in a job's events. Caller must unsubscribe."""
    q: asyncio.Queue = asyncio.Queue()
    _subscribers[job_id].add(q)
    return q


def unsubscribe(job_id: str, q: asyncio.Queue) -> None:
    _subscribers[job_id].discard(q)
    if not _subscribers[job_id]:
        _subscribers.pop(job_id, None)


def publish(job_id: str, payload: dict[str, Any]) -> None:
    """Fan out to every subscriber of this job. Silently a no-op if nobody's
    listening — the checkpoint hook fires unconditionally either way."""
    for q in _subscribers.get(job_id, ()):
        q.put_nowait(payload)
