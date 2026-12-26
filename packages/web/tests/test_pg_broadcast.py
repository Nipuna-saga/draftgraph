"""Tests for backend/pg_broadcast.py — Postgres LISTEN/NOTIFY.

Requires a real Postgres server (set AGENTIC_TEST_PG_DSN) since there is no
way to fake LISTEN/NOTIFY semantics meaningfully; skipped otherwise. The rest
of the web suite runs on SQLite and never touches this module.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from backend import pg_broadcast

DSN = os.getenv("AGENTIC_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_PG_DSN not set")


class TestDsnConversion:
    def test_strips_sqlalchemy_driver_suffix(self):
        assert (
            pg_broadcast._asyncpg_dsn("postgresql+asyncpg://user:pw@host/db")
            == "postgresql://user:pw@host/db"
        )


class TestNotifySubscribe:
    async def test_subscriber_receives_a_matching_notification(self):
        async with pg_broadcast.subscribe(DSN, "job-1") as queue:
            await pg_broadcast.notify(DSN, "job-1", "checkpoint")
            data = await asyncio.wait_for(queue.get(), timeout=5)
        assert data == {"job_id": "job-1", "event": "checkpoint"}

    async def test_notifications_for_other_jobs_are_filtered_out(self):
        async with pg_broadcast.subscribe(DSN, "job-a") as queue:
            await pg_broadcast.notify(DSN, "job-b", "checkpoint")
            await pg_broadcast.notify(DSN, "job-a", "done")
            # Only job-a's event arrives — if job-b's had leaked through, this
            # would be the first message received instead.
            data = await asyncio.wait_for(queue.get(), timeout=5)
        assert data == {"job_id": "job-a", "event": "done"}

    async def test_two_subscribers_to_different_jobs_are_independent(self):
        async with (
            pg_broadcast.subscribe(DSN, "job-x") as qx,
            pg_broadcast.subscribe(DSN, "job-y") as qy,
        ):
            await pg_broadcast.notify(DSN, "job-x", "checkpoint")
            await pg_broadcast.notify(DSN, "job-y", "checkpoint")
            dx = await asyncio.wait_for(qx.get(), timeout=5)
            dy = await asyncio.wait_for(qy.get(), timeout=5)
        assert dx["job_id"] == "job-x"
        assert dy["job_id"] == "job-y"
