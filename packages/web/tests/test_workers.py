"""Tests for backend/workers.py — live procrastinate worker status.

The DB-touching tests require a real Postgres server (set AGENTIC_TEST_PG_DSN)
since procrastinate_workers/procrastinate_jobs only exist there — skipped
otherwise. The rest of the web suite runs on SQLite and never touches this
module.
"""

from __future__ import annotations

import json
import os

import asyncpg
import pytest
from arti_core.jobs.registry import JobRegistry

from backend import workers

DSN = os.getenv("AGENTIC_TEST_PG_DSN")


class TestDsnConversion:
    def test_strips_sqlalchemy_driver_suffix(self):
        assert (
            workers._asyncpg_dsn("postgresql+asyncpg://user:pw@host/db")
            == "postgresql://user:pw@host/db"
        )


@pytest.mark.skipif(not DSN, reason="AGENTIC_TEST_PG_DSN not set")
class TestListWorkerStatus:
    @pytest.fixture
    async def registry(self) -> JobRegistry:
        db_url = f"postgresql+asyncpg://{DSN.partition('://')[2]}"
        reg = JobRegistry(url=db_url)
        await reg.initialize()
        return reg

    @pytest.fixture
    async def pg(self):
        conn = await asyncpg.connect(workers._asyncpg_dsn(DSN))
        try:
            yield conn
        finally:
            await conn.close()

    async def _insert_worker(self, pg) -> int:
        row = await pg.fetchrow("INSERT INTO procrastinate_workers DEFAULT VALUES RETURNING id")
        return row["id"]

    async def _insert_doing_job(self, pg, worker_id: int, job_id: str) -> int:
        row = await pg.fetchrow(
            """
            INSERT INTO procrastinate_jobs (queue_name, task_name, status, worker_id, args)
            VALUES ('default', 'run_pipeline_job', 'doing', $1, $2)
            RETURNING id
            """,
            worker_id,
            json.dumps({"kind": "resume", "job_id": job_id}),
        )
        return row["id"]

    async def _cleanup(self, pg, worker_ids: list[int], job_ids: list[int]) -> None:
        if job_ids:
            await pg.execute("DELETE FROM procrastinate_jobs WHERE id = ANY($1)", job_ids)
        if worker_ids:
            await pg.execute("DELETE FROM procrastinate_workers WHERE id = ANY($1)", worker_ids)

    async def test_idle_worker_has_no_current_job(self, pg, registry):
        worker_id = await self._insert_worker(pg)
        try:
            statuses = await workers.list_worker_status(DSN, registry)
            mine = next(s for s in statuses if s.worker_id == worker_id)
            assert mine.current_job is None
            assert mine.alive is True
        finally:
            await self._cleanup(pg, [worker_id], [])

    async def test_worker_running_a_job_reports_its_topic_stage_and_owner(
        self, pg, registry, tmp_path
    ):
        from arti_core.jobs.models import JobStatus, StageType, UserRole

        from backend.auth import hash_password

        owner = await registry.create_user(
            email="worker-test-owner@example.com",
            password_hash=hash_password("password123"),
            role=UserRole.USER,
        )
        project = tmp_path / "proj"
        project.mkdir()
        job = await registry.create_job(
            topic="Worker visibility test",
            preferences={"word_count": 1200},
            project_path=str(project),
            config={},
            owner_id=owner.id,
        )
        await registry.update_job_status(job.id, JobStatus.RUNNING)
        stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
        await registry.start_stage(stage.id)

        worker_id = await self._insert_worker(pg)
        pg_job_id = await self._insert_doing_job(pg, worker_id, job.id)
        try:
            statuses = await workers.list_worker_status(DSN, registry)
            mine = next(s for s in statuses if s.worker_id == worker_id)
            assert mine.current_job is not None
            assert mine.current_job.id == job.id
            assert mine.current_job.topic == "Worker visibility test"
            assert mine.current_job.current_stage == "Research"
            assert mine.current_job.status == "running"
            assert mine.current_job.owner_email == "worker-test-owner@example.com"
        finally:
            await self._cleanup(pg, [worker_id], [pg_job_id])
            await registry.delete_job(job.id, delete_files=True)
            await pg.execute("DELETE FROM users WHERE id = $1", owner.id)

    async def test_job_deleted_after_being_claimed_reads_as_idle(self, pg, registry, tmp_path):
        project = tmp_path / "proj2"
        project.mkdir()
        job = await registry.create_job(
            topic="Will be deleted",
            preferences={},
            project_path=str(project),
            config={},
        )
        worker_id = await self._insert_worker(pg)
        pg_job_id = await self._insert_doing_job(pg, worker_id, job.id)
        await registry.delete_job(job.id, delete_files=True)
        try:
            statuses = await workers.list_worker_status(DSN, registry)
            mine = next(s for s in statuses if s.worker_id == worker_id)
            assert mine.current_job is None
        finally:
            await self._cleanup(pg, [worker_id], [pg_job_id])
