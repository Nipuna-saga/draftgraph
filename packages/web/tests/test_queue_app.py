"""Tests for backend/queue_app.py: the procrastinate App and its task.

build_app() must never touch the network — constructing it (even with no
AGENTIC_DB_URL configured) has to be safe at import time, since SQLite
deployments import this module for task registration but never open it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from backend import queue_app
from backend.api.config import Settings


class TestPsycopgDsn:
    def test_strips_the_sqlalchemy_driver_suffix(self):
        assert (
            queue_app._psycopg_dsn("postgresql+asyncpg://user:pw@host/db")
            == "postgresql://user:pw@host/db"
        )

    def test_plain_dsn_passes_through(self):
        assert queue_app._psycopg_dsn("postgresql://host/db") == "postgresql://host/db"


class TestBuildApp:
    def test_constructing_without_a_configured_url_does_not_raise(self, tmp_path):
        settings = Settings(db_path=str(tmp_path / "x.db"), config_path=tmp_path / "c.yaml")
        app = queue_app.build_app(settings)
        assert app is not None

    def test_uses_the_configured_url(self, tmp_path):
        settings = Settings(
            db_path=str(tmp_path / "x.db"),
            config_path=tmp_path / "c.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        )
        app = queue_app.build_app(settings)
        assert app.connector._pool_args["conninfo"] == "postgresql://user:pw@localhost/agentic"

    def test_module_level_app_is_importable(self):
        assert queue_app.app is not None
        assert "run_pipeline_job" in queue_app.app.tasks


class TestRunPipelineJobTask:
    async def test_delegates_to_worker_run_job(self, tmp_path, monkeypatch):
        """The task function is a thin wrapper: build a registry, call
        worker.run_job, dispose. Verified by monkeypatching both."""
        from backend.api import config as config_mod

        settings = Settings(
            db_path=str(tmp_path / "x.db"),
            config_path=tmp_path / "c.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

        disposed = {"called": False}

        class FakeRegistry:
            async def dispose(self):
                disposed["called"] = True

        monkeypatch.setattr("backend.db.open_registry", lambda s: FakeRegistry())

        run_job_calls = {}

        async def fake_run_job(context, settings_arg, registry, *, job_id, kind, initial_state):
            run_job_calls["job_id"] = job_id
            run_job_calls["kind"] = kind
            run_job_calls["initial_state"] = initial_state

        monkeypatch.setattr("backend.worker.run_job", fake_run_job)

        context = AsyncMock()
        await queue_app.run_pipeline_job.func(
            context, job_id="job-1", kind="new", state={"topic": "T"}
        )

        assert run_job_calls == {"job_id": "job-1", "kind": "new", "initial_state": {"topic": "T"}}
        assert disposed["called"] is True

    async def test_disposes_the_registry_even_if_run_job_raises(self, tmp_path, monkeypatch):
        from backend.api import config as config_mod

        settings = Settings(
            db_path=str(tmp_path / "x.db"),
            config_path=tmp_path / "c.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings)

        disposed = {"called": False}

        class FakeRegistry:
            async def dispose(self):
                disposed["called"] = True

        monkeypatch.setattr("backend.db.open_registry", lambda s: FakeRegistry())

        async def failing_run_job(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr("backend.worker.run_job", failing_run_job)

        with pytest.raises(RuntimeError):
            await queue_app.run_pipeline_job.func(
                AsyncMock(), job_id="job-1", kind="new", state=None
            )
        assert disposed["called"] is True
