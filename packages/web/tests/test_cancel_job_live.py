"""Tests for backend/runner.py::cancel_job's Postgres path against a real
server (set AGENTIC_TEST_PG_DSN) — procrastinate's job_manager has no
faithful mock, so this exercises the real cancel_job_by_id_async(abort=True)
call and checks abort_requested actually flips in the database. Skipped
otherwise; the SQLite (in-process) path is covered by
tests/test_runner_live.py::TestCancelJob.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import asyncpg
import pytest
from arti_core.jobs.models import JobStatus
from arti_core.jobs.registry import JobRegistry

from backend import queue_app, runner
from backend.api.config import Settings

DSN = os.getenv("AGENTIC_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_PG_DSN not set")


@pytest.fixture
def settings() -> Settings:
    db_url = f"postgresql+asyncpg://{DSN.partition('://')[2]}"
    return Settings(db_path="unused", config_path=Path("unused"), db_url=db_url)


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = JobRegistry(url=settings.db_url)
    await reg.initialize()
    return reg


@pytest.fixture(autouse=True)
async def _real_queue_app(settings, monkeypatch):
    """queue_app.app is a module-level singleton built once at import time
    from get_settings() — swap it for one actually pointed at DSN, opened
    for the duration of each test (in production this happens once at
    FastAPI's lifespan startup; see backend/api/app.py)."""
    real_app = queue_app.build_app(settings)
    monkeypatch.setattr(queue_app, "app", real_app)
    async with real_app.open_async():
        yield


@pytest.fixture
async def pg():
    conn = await asyncpg.connect(f"postgresql://{DSN.partition('://')[2]}")
    try:
        yield conn
    finally:
        await conn.close()


async def _insert_doing_job(pg, job_id: str) -> int:
    row = await pg.fetchrow(
        """
        INSERT INTO procrastinate_jobs (queue_name, task_name, status, args)
        VALUES ('default', 'run_pipeline_job', 'doing', $1)
        RETURNING id
        """,
        json.dumps({"kind": "resume", "job_id": job_id}),
    )
    return row["id"]


class TestCancelJobPostgres:
    async def test_sets_abort_requested_on_the_real_procrastinate_job(
        self, settings, registry, pg, tmp_path
    ):
        project = tmp_path / "proj"
        project.mkdir()
        job = await registry.create_job(
            topic="Cancel me", preferences={}, project_path=str(project), config={}
        )
        pg_job_id = await _insert_doing_job(pg, job.id)
        await registry.set_queue_job_id(job.id, pg_job_id)
        job = await registry.get_job(job.id)

        try:
            await runner.cancel_job(settings, registry, job)
            row = await pg.fetchrow(
                "SELECT abort_requested FROM procrastinate_jobs WHERE id = $1", pg_job_id
            )
            assert row["abort_requested"] is True
        finally:
            await pg.execute("DELETE FROM procrastinate_jobs WHERE id = $1", pg_job_id)
            await registry.delete_job(job.id, delete_files=True)

    async def test_self_heals_to_paused_when_the_queue_job_id_is_unknown(
        self, settings, registry, tmp_path
    ):
        """An unknown/already-terminal queue_job_id (e.g. a worker was
        SIGKILLed mid-run, orphaning this job at RUNNING forever) must not
        leave the job permanently stuck — self-heals to PAUSED so Resume/
        Delete become possible again, same as a real production incident
        this fix was written for."""
        project = tmp_path / "proj2"
        project.mkdir()
        job = await registry.create_job(
            topic="No queue job", preferences={}, project_path=str(project), config={}
        )
        await registry.update_job_status(job.id, JobStatus.RUNNING)
        await registry.set_queue_job_id(job.id, 2**31 - 1)  # never deferred
        job = await registry.get_job(job.id)

        try:
            await runner.cancel_job(settings, registry, job)
            fetched = await registry.get_job(job.id)
            assert fetched.status == JobStatus.PAUSED
            assert fetched.error is not None
        finally:
            await registry.delete_job(job.id, delete_files=True)

    async def test_raises_when_no_queue_job_id_was_ever_recorded(
        self, settings, registry, tmp_path
    ):
        project = tmp_path / "proj3"
        project.mkdir()
        job = await registry.create_job(
            topic="Never deferred", preferences={}, project_path=str(project), config={}
        )
        try:
            with pytest.raises(runner.CannotCancelError):
                await runner.cancel_job(settings, registry, job)
        finally:
            await registry.delete_job(job.id, delete_files=True)
