"""Tests for the /ws/jobs/{id} WebSocket push endpoint."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from arti_core.jobs.models import UserRole

from backend import events
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password

_ADMIN_EMAIL = "admin@test.com"
_ADMIN_PASSWORD = "admin-password-123"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(db_path=str(tmp_path / "jobs.db"), config_path=tmp_path / "default.yaml")


@pytest.fixture
def sync_client(settings) -> TestClient:
    # WebSocket testing needs a sync client — httpx's ASGI transport (used
    # elsewhere in this suite) doesn't support the WS upgrade. The `with`
    # block runs the app's lifespan (creates app.state.registry), which
    # ws.py's Postgres-mode branch now reads directly.
    with TestClient(create_app(settings)) as client:
        yield client


def _seed_admin_and_job(db_path: str, project_path: str = "/tmp/x") -> str:
    """Create an admin user + a real job synchronously (a separate JobRegistry
    instance against the same SQLite file — same pattern as the Postgres-mode
    test below), returning the job's id. ws.py now looks up the job and
    checks ownership before accepting the connection, so tests need a real
    job id, not an arbitrary string."""

    async def _run() -> str:
        from arti_core.jobs.registry import JobRegistry

        reg = JobRegistry(db_path=db_path)
        await reg.initialize()
        admin = await reg.create_user(
            email=_ADMIN_EMAIL, password_hash=hash_password(_ADMIN_PASSWORD), role=UserRole.ADMIN
        )
        job = await reg.create_job(
            topic="T",
            preferences={},
            project_path=project_path,
            config={},
            owner_id=admin.id,
        )
        return job.id

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_run())
    finally:
        loop.close()


class TestJobUpdatesSocket:
    def test_forwards_published_events_until_done(self, sync_client, settings):
        job_id = _seed_admin_and_job(settings.db_path)
        login = sync_client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert login.status_code == 200

        with sync_client.websocket_connect(f"/ws/jobs/{job_id}") as ws:
            events.publish(job_id, {"type": "checkpoint", "job_status": "running"})
            assert ws.receive_json() == {"type": "checkpoint", "job_status": "running"}

            events.publish(job_id, {"type": "done"})
            assert ws.receive_json() == {"type": "done"}

    def test_events_for_other_jobs_are_not_delivered(self, sync_client, settings):
        job_id = _seed_admin_and_job(settings.db_path)
        login = sync_client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert login.status_code == 200

        with sync_client.websocket_connect(f"/ws/jobs/{job_id}") as ws:
            events.publish("some-other-job", {"type": "checkpoint"})
            events.publish(job_id, {"type": "done"})
            # Only this job's event arrives — if the other job's had leaked
            # in, this would be the first message received instead.
            assert ws.receive_json() == {"type": "done"}

    def test_disconnect_cleans_up_the_subscription(self, sync_client, settings):
        job_id = _seed_admin_and_job(settings.db_path)
        login = sync_client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert login.status_code == 200

        with sync_client.websocket_connect(f"/ws/jobs/{job_id}"):
            assert job_id in events._subscribers
        assert job_id not in events._subscribers

    def test_unauthenticated_connection_is_rejected(self, sync_client, settings):
        job_id = _seed_admin_and_job(settings.db_path)
        # Starlette raises a bare WebSocketDisconnect on rejection, hence Exception below.
        with pytest.raises(Exception), sync_client.websocket_connect(f"/ws/jobs/{job_id}"):  # noqa: B017
            pass

    def test_nonexistent_job_is_rejected(self, sync_client, settings):
        _seed_admin_and_job(settings.db_path)
        login = sync_client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert login.status_code == 200

        with pytest.raises(Exception), sync_client.websocket_connect("/ws/jobs/does-not-exist"):  # noqa: B017
            pass

    def test_another_users_job_is_rejected(self, sync_client, settings):
        job_id = _seed_admin_and_job(settings.db_path)

        async def _make_other_user() -> None:
            from arti_core.jobs.registry import JobRegistry

            reg = JobRegistry(db_path=settings.db_path)
            await reg.create_user(
                email="other@test.com",
                password_hash=hash_password("other-password"),
                role=UserRole.USER,
            )

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_make_other_user())
        finally:
            loop.close()

        login = sync_client.post(
            "/api/auth/login", json={"email": "other@test.com", "password": "other-password"}
        )
        assert login.status_code == 200

        with pytest.raises(Exception), sync_client.websocket_connect(f"/ws/jobs/{job_id}"):  # noqa: B017
            pass


# ── Postgres mode: NOTIFY carries only "something changed", the handler
#    re-fetches state from the jobs table ────────────────────────────────────


@pytest.fixture
def pg_settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "unused.db"),
        config_path=tmp_path / "default.yaml",
        db_url="postgresql+asyncpg://user:pw@localhost/agentic",
    )


@pytest.fixture
def pg_sync_client(pg_settings) -> TestClient:
    # Deliberately not entered via `with` — that would run the real lifespan,
    # which would try to open a real connection to pg_settings' (fake) DSN.
    # Route registration doesn't need the lifespan, so building the client
    # this way and setting app.state by hand below is enough for this test.
    return TestClient(create_app(pg_settings))


class _FakeSubscription:
    """Stands in for pg_broadcast.subscribe's async context manager, handing
    back a plain asyncio.Queue the test controls directly."""

    def __init__(self, queue):
        self._queue = queue

    async def __aenter__(self):
        return self._queue

    async def __aexit__(self, *exc):
        return False


class TestJobUpdatesSocketPostgresMode:
    def test_checkpoint_notification_triggers_a_db_fetch(
        self, pg_sync_client, pg_settings, monkeypatch
    ):
        import asyncio

        from backend import pg_broadcast

        async def _seed():
            from arti_core.jobs.registry import JobRegistry

            # A real (local) SQLite file, not pg_settings.db_url — is_postgres()
            # only cares about db_url being set, not what backs app.state.registry,
            # so this avoids ever dialing the fake Postgres host in db_url.
            reg = JobRegistry(db_path=str(pg_settings.db_path))
            await reg.initialize()
            admin = await reg.create_user(
                email=_ADMIN_EMAIL,
                password_hash=hash_password(_ADMIN_PASSWORD),
                role=UserRole.ADMIN,
            )
            job = await reg.create_job(
                topic="T", preferences={}, project_path="/tmp/x", config={}, owner_id=admin.id
            )
            await reg.snapshot_live_usage(job.id, 1.5, 20, 10)
            return reg, job.id

        loop = asyncio.new_event_loop()
        registry, job_id = loop.run_until_complete(_seed())
        loop.close()

        pg_sync_client.app.state.registry = registry

        login = pg_sync_client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert login.status_code == 200

        queue: asyncio.Queue = asyncio.Queue()
        queue.put_nowait({"job_id": job_id, "event": "checkpoint"})
        queue.put_nowait({"job_id": job_id, "event": "done"})

        monkeypatch.setattr(pg_broadcast, "subscribe", lambda dsn, jid: _FakeSubscription(queue))

        with pg_sync_client.websocket_connect(f"/ws/jobs/{job_id}") as ws:
            checkpoint = ws.receive_json()
            done = ws.receive_json()

        assert checkpoint["type"] == "checkpoint"
        assert checkpoint["live_cost_usd"] == pytest.approx(1.5)
        assert checkpoint["live_input_tokens"] == 20
        assert done == {"type": "done"}
