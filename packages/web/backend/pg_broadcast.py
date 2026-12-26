"""Postgres LISTEN/NOTIFY: cross-process job event fanout.

backend/events.py's in-memory pub/sub only works within one process — fine
for the interim runner (job execution and the WS endpoint share a process by
construction) but not once a job runs in a separate procrastinate worker
process from the one serving WebSocket connections. This is the real
mechanism for that case.

Chosen over Redis pub/sub for the same reason the queue itself is Postgres-
backed (docs/productionization_plan.md §8): zero new infrastructure, and it's
already how procrastinate wakes idle workers internally.

Notifications carry only `{"job_id", "event"}` — not the full checkpoint
payload. Postgres caps a NOTIFY payload at 8000 bytes, which a task graph
with long error messages could exceed; subscribers re-fetch current state
from the jobs table instead; NOTIFY is purely a "something changed, go look"
signal, not the payload itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

logger = logging.getLogger(__name__)

CHANNEL = "agentic_job_events"


def _asyncpg_dsn(sqlalchemy_url: str) -> str:
    """ "postgresql+asyncpg://..." -> "postgresql://..." — asyncpg.connect()
    wants a plain DSN, not a SQLAlchemy "+driver" URL."""
    scheme, _, rest = sqlalchemy_url.partition("://")
    return f"{scheme.split('+', 1)[0]}://{rest}"


async def notify(dsn: str, job_id: str, event: str) -> None:
    """Send one notification. Opens and closes its own connection — called
    once per checkpoint, rare enough that a dedicated pool isn't worth it."""
    conn = await asyncpg.connect(_asyncpg_dsn(dsn))
    try:
        payload = json.dumps({"job_id": job_id, "event": event})
        await conn.execute("SELECT pg_notify($1, $2)", CHANNEL, payload)
    finally:
        await conn.close()


@asynccontextmanager
async def subscribe(dsn: str, job_id: str) -> AsyncIterator[asyncio.Queue]:
    """Yields a queue of {"job_id", "event"} dicts for one job's
    notifications. Holds a dedicated connection for the LISTEN, released on
    exit — every channel subscriber gets its own connection, same as
    events.py gives every subscriber its own in-memory queue."""
    conn = await asyncpg.connect(_asyncpg_dsn(dsn))
    queue: asyncio.Queue = asyncio.Queue()

    def _on_notify(_conn: object, _pid: int, _channel: str, payload: str) -> None:
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            logger.warning("Malformed notify payload on %s: %r", CHANNEL, payload)
            return
        if data.get("job_id") == job_id:
            queue.put_nowait(data)

    await conn.add_listener(CHANNEL, _on_notify)
    try:
        yield queue
    finally:
        await conn.remove_listener(CHANNEL, _on_notify)
        await conn.close()
