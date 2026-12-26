"""Tests for the runner's live-cost tracking, checkpoint event publishing, and
budget-triggered cancellation — the pieces that make real-time updates and
backend-enforced budgets work (backend/runner.py)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from arti_core.jobs.registry import JobRegistry
from arti_core.state import PipelineState

from backend import events, runner, slack
from backend.api.config import Settings
from backend.db import open_registry


@pytest.fixture(autouse=True)
def _clean_slate():
    runner._running.clear()
    runner._orchestrators.clear()
    yield
    runner._running.clear()
    runner._orchestrators.clear()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        pipeline_config={"agents": {}},
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
async def job(registry, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    return await registry.create_job(
        topic="T", preferences={}, project_path=str(project), config={}
    )


class _FakeOrchestrator:
    """Stands in for a real Orchestrator: exposes the same live-usage surface
    without touching providers or the scheduler."""

    def __init__(self, cost: float = 0.0, tokens: tuple[int, int] = (0, 0)):
        self._cost = cost
        self._tokens = tokens
        self.cancel_reason: str | None = None
        self.on_checkpoint = None
        self.ran_with: PipelineState | None = None

    def current_cost(self) -> float:
        return self._cost

    def current_tokens(self) -> tuple[int, int]:
        return self._tokens

    async def run(self, state, job_id):
        self.ran_with = state


class TestLiveCostAccessors:
    async def test_no_running_job_reports_nothing(self, settings, registry):
        assert await runner.live_usage(settings, registry) == {}

    async def test_reflects_the_running_jobs_orchestrator(self, settings, registry, job):
        runner._orchestrators[job.id] = _FakeOrchestrator(cost=1.23, tokens=(100, 40))
        runner._running[job.id] = asyncio.ensure_future(asyncio.sleep(10))
        try:
            assert await runner.live_usage(settings, registry) == {
                job.id: runner.LiveUsage(cost_usd=1.23, input_tokens=100, output_tokens=40)
            }
        finally:
            runner._running[job.id].cancel()

    async def test_ignores_a_finished_task(self, settings, registry, job):
        """running_job_id() only counts tasks still in flight — a done task
        must not be reported as the running job."""
        runner._orchestrators[job.id] = _FakeOrchestrator(cost=5.0)

        async def _noop():
            return None

        task = asyncio.ensure_future(_noop())
        runner._running[job.id] = task
        await task
        assert await runner.live_usage(settings, registry) == {}

    async def test_running_task_without_an_orchestrator_reports_nothing(
        self, settings, registry, job
    ):
        runner._running[job.id] = asyncio.ensure_future(asyncio.sleep(10))
        try:
            assert await runner.live_usage(settings, registry) == {}
        finally:
            runner._running[job.id].cancel()


class TestCheckpointHook:
    async def test_publishes_a_checkpoint_event(self, settings, registry, job):
        orch = _FakeOrchestrator(cost=0.5, tokens=(10, 5))
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)
        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)

        q = events.subscribe(job.id)
        try:
            await hook(job.id, state)
            payload = await asyncio.wait_for(q.get(), timeout=1)
        finally:
            events.unsubscribe(job.id, q)

        assert payload["type"] == "checkpoint"
        assert payload["live_cost_usd"] == pytest.approx(0.5)
        assert payload["live_input_tokens"] == 10
        assert payload["live_output_tokens"] == 5

    async def test_job_status_is_the_registry_status_not_the_pipeline_phase(
        self, settings, registry, job
    ):
        """job_status must be readable against the same JobStatus values the
        frontend's status badge and gate-refresh logic compare against —
        state.status is a different enum (pipeline phase: researching,
        writing, ...) that happens to never equal "awaiting_input", which
        would make a real transition into that state undetectable."""
        from arti_core.jobs.models import JobStatus
        from arti_core.state import PipelineStatus

        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
        orch = _FakeOrchestrator()
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)
        state = PipelineState(
            topic="T",
            preferences={},
            project_path=job.project_path,
            status=PipelineStatus.RESEARCHING,
        )

        q = events.subscribe(job.id)
        try:
            await hook(job.id, state)
            payload = await asyncio.wait_for(q.get(), timeout=1)
        finally:
            events.unsubscribe(job.id, q)

        assert payload["job_status"] == "awaiting_input"

    async def test_no_budget_configured_never_cancels(self, settings, registry, job):
        orch = _FakeOrchestrator(cost=999.0)
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)
        task = asyncio.ensure_future(asyncio.sleep(10))
        runner._running[job.id] = task
        try:
            await hook(
                job.id, PipelineState(topic="T", preferences={}, project_path=job.project_path)
            )
            assert not task.cancelled()
        finally:
            task.cancel()

    async def test_under_budget_does_not_cancel(self, registry, job, tmp_path):
        settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            budget_usd=20.0,
        )
        orch = _FakeOrchestrator(cost=5.0)
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)
        task = asyncio.ensure_future(asyncio.sleep(10))
        runner._running[job.id] = task
        try:
            await hook(
                job.id, PipelineState(topic="T", preferences={}, project_path=job.project_path)
            )
            assert not task.cancelled()
            assert orch.cancel_reason is None
        finally:
            task.cancel()

    async def test_over_budget_cancels_the_running_task(self, registry, job, tmp_path):
        settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            budget_usd=20.0,
        )
        orch = _FakeOrchestrator(cost=25.0)
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)

        release = asyncio.Event()
        task = asyncio.ensure_future(release.wait())
        runner._running[job.id] = task

        await hook(job.id, PipelineState(topic="T", preferences={}, project_path=job.project_path))

        assert task.cancelled() or task.cancel()
        assert orch.cancel_reason is not None
        assert "25.00" in orch.cancel_reason
        assert "20.00" in orch.cancel_reason

    async def test_already_finished_task_is_left_alone(self, registry, job, tmp_path):
        """A checkpoint firing after the run already ended (e.g. a stray final
        checkpoint) must not try to cancel a task that's already done."""
        settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            budget_usd=1.0,
        )
        orch = _FakeOrchestrator(cost=99.0)
        hook = runner._make_checkpoint_hook(settings, registry, job.id, orch)

        async def _noop():
            return None

        task = asyncio.ensure_future(_noop())
        runner._running[job.id] = task
        await task

        # Must not raise even though the task can no longer be cancelled.
        await hook(job.id, PipelineState(topic="T", preferences={}, project_path=job.project_path))


class TestStartWiresLiveTracking:
    async def test_start_new_registers_the_orchestrator_for_live_queries(
        self, settings, registry, job, monkeypatch
    ):
        fake = _FakeOrchestrator(cost=3.5)
        monkeypatch.setattr(runner, "build_orchestrator", AsyncMock(return_value=fake))

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await runner.start_new(settings, registry, job.id, state)

        assert (await runner.live_usage(settings, registry))[job.id].cost_usd == pytest.approx(3.5)
        await runner._running[job.id]
        assert fake.ran_with is state

    async def test_publishes_done_when_the_run_ends(self, settings, registry, job, monkeypatch):
        fake = _FakeOrchestrator()
        monkeypatch.setattr(runner, "build_orchestrator", AsyncMock(return_value=fake))

        q = events.subscribe(job.id)
        try:
            state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
            await runner.start_new(settings, registry, job.id, state)
            await runner._running[job.id]
            payload = await asyncio.wait_for(q.get(), timeout=1)
        finally:
            events.unsubscribe(job.id, q)

        assert payload == {"type": "done"}

    async def test_tells_slack_how_the_run_ended(self, settings, registry, job, monkeypatch):
        fake = _FakeOrchestrator()
        fake.cancel_reason = "Cancelled by user"
        monkeypatch.setattr(runner, "build_orchestrator", AsyncMock(return_value=fake))
        notify_slack = AsyncMock()
        monkeypatch.setattr(slack, "notify_session_end", notify_slack)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await runner.start_new(settings, registry, job.id, state)
        await runner._running[job.id]

        notify_slack.assert_awaited_once_with(
            settings, registry, job.id, reason="Cancelled by user"
        )


class TestQueueModeBranches:
    """These exercise the is_postgres(settings) branches without needing a
    real server: registry.list_jobs_with_live_usage and
    run_pipeline_job.defer_async are the only Postgres-specific calls here,
    and both are mockable/pure-DB-column reads."""

    @pytest.fixture
    def pg_settings(self, tmp_path) -> Settings:
        return Settings(
            db_path=str(tmp_path / "unused.db"),
            config_path=tmp_path / "default.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        )

    async def test_running_job_id_reads_from_the_db(self, pg_settings, registry, job):
        await registry.snapshot_live_usage(job.id, 1.0, 10, 5)
        assert await runner.running_job_id(pg_settings, registry) == job.id

    async def test_running_job_id_none_when_nothing_live(self, pg_settings, registry):
        assert await runner.running_job_id(pg_settings, registry) is None

    async def test_live_usage_reads_from_the_db(self, pg_settings, registry, job):
        await registry.snapshot_live_usage(job.id, 2.5, 200, 80)
        assert await runner.live_usage(pg_settings, registry) == {
            job.id: runner.LiveUsage(cost_usd=2.5, input_tokens=200, output_tokens=80)
        }

    async def test_live_usage_reports_every_worker_s_job(
        self, pg_settings, registry, job, tmp_path
    ):
        other = await registry.create_job(
            topic="Other", preferences={}, project_path=str(tmp_path / "other"), config={}
        )
        await registry.snapshot_live_usage(job.id, 2.5, 200, 80)
        await registry.snapshot_live_usage(other.id, 1.0, 50, 20)
        live = await runner.live_usage(pg_settings, registry)
        assert set(live) == {job.id, other.id}
        assert sum(u.cost_usd for u in live.values()) == pytest.approx(3.5)

    async def test_live_usage_empty_when_nothing_live(self, pg_settings, registry):
        assert await runner.live_usage(pg_settings, registry) == {}

    async def test_start_new_defers_a_task_instead_of_running_in_process(
        self, pg_settings, registry, job, monkeypatch
    ):
        deferred = {}

        class FakeTask:
            async def defer_async(self, **kwargs):
                deferred.update(kwargs)
                return 999

        monkeypatch.setattr("backend.queue_app.run_pipeline_job", FakeTask())

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await runner.start_new(pg_settings, registry, job.id, state)

        assert deferred["job_id"] == job.id
        assert deferred["kind"] == "new"
        assert deferred["state"]["topic"] == "T"
        # Nothing ran in-process — the queue path never touches these.
        assert job.id not in runner._running
        assert job.id not in runner._orchestrators
        # The deferred task's own id is recorded so a later "Stop" can find it.
        assert (await registry.get_job(job.id)).queue_job_id == 999

    async def test_start_resume_defers_a_task_with_no_state(
        self, pg_settings, registry, job, monkeypatch
    ):
        deferred = {}

        class FakeTask:
            async def defer_async(self, **kwargs):
                deferred.update(kwargs)
                return 1000

        monkeypatch.setattr("backend.queue_app.run_pipeline_job", FakeTask())

        await runner.start_resume(pg_settings, registry, job.id, job.project_path)

        assert deferred == {"job_id": job.id, "kind": "resume"}
        assert (await registry.get_job(job.id)).queue_job_id == 1000


class TestCancelJob:
    """SQLite path: cancels the in-process asyncio.Task directly (same
    mechanism the budget guard's task.cancel() already exercises).
    Postgres path is covered by tests/test_cancel_job_live.py against a real
    server — procrastinate's job_manager has no faithful mock."""

    async def test_raises_when_nothing_is_running(self, settings, registry, job):
        with pytest.raises(runner.CannotCancelError):
            await runner.cancel_job(settings, registry, job)

    async def test_raises_when_the_running_job_is_a_different_one(
        self, settings, registry, job, tmp_path
    ):
        other_project = tmp_path / "other"
        other_project.mkdir()
        other_job = await registry.create_job(
            topic="Other", preferences={}, project_path=str(other_project), config={}
        )
        runner._running[other_job.id] = asyncio.ensure_future(asyncio.sleep(10))
        try:
            with pytest.raises(runner.CannotCancelError):
                await runner.cancel_job(settings, registry, job)
        finally:
            runner._running[other_job.id].cancel()

    async def test_cancels_the_running_task_and_sets_cancel_reason(self, settings, registry, job):
        fake_orch = _FakeOrchestrator()
        runner._orchestrators[job.id] = fake_orch
        task = asyncio.ensure_future(asyncio.sleep(10))
        runner._running[job.id] = task

        await runner.cancel_job(settings, registry, job)

        assert fake_orch.cancel_reason == "Cancelled by user"
        assert task.cancelled() or task.cancel()

    async def test_raises_when_the_task_already_finished(self, settings, registry, job):
        async def _noop():
            return None

        task = asyncio.ensure_future(_noop())
        runner._running[job.id] = task
        await task

        with pytest.raises(runner.CannotCancelError):
            await runner.cancel_job(settings, registry, job)
