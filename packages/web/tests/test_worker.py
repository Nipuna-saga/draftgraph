"""Tests for backend/worker.py's job-running logic.

pg_broadcast.notify is monkeypatched throughout — it needs a real Postgres
connection, which is exercised separately in the real-Postgres verification
pass, not in this fast unit suite. What's under test here is the
orchestration: which hooks fire, in what order, and how CancelledError gets
translated for procrastinate.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import procrastinate
import pytest
from arti_core.jobs.registry import JobRegistry
from arti_core.state import PipelineState

from backend import pg_broadcast, slack, worker
from backend.api.config import Settings


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "unused.db"),
        config_path=tmp_path / "default.yaml",
        db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        pipeline_config={"agents": {}},
    )


@pytest.fixture
async def registry(tmp_path) -> JobRegistry:
    reg = JobRegistry(db_path=str(tmp_path / "jobs.db"))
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
    def __init__(self, cost: float = 0.0, tokens: tuple[int, int] = (0, 0)):
        self._cost = cost
        self._tokens = tokens
        self.cancel_reason: str | None = None
        self.on_checkpoint = None
        self.ran_with: PipelineState | None = None
        self._raise: BaseException | None = None

    def current_cost(self) -> float:
        return self._cost

    def current_tokens(self) -> tuple[int, int]:
        return self._tokens

    async def run(self, state, job_id):
        self.ran_with = state
        if self._raise is not None:
            raise self._raise


def _context(*, should_abort: bool = False) -> MagicMock:
    ctx = MagicMock()
    ctx.should_abort.return_value = should_abort
    return ctx


class TestRunJobHappyPath:
    async def test_new_job_runs_with_the_given_state(self, settings, registry, job, monkeypatch):
        fake = _FakeOrchestrator()
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))
        notified: list[tuple[str, str]] = []

        async def _notify(dsn, jid, event):
            notified.append((jid, event))

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await worker.run_job(
            _context(),
            settings,
            registry,
            job_id=job.id,
            kind="new",
            initial_state=state.model_dump(mode="json"),
        )

        assert fake.ran_with.topic == "T"
        assert notified[-1] == (job.id, "done")

    async def test_resume_loads_state_from_checkpoint(self, settings, registry, job, monkeypatch):
        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        state.search_queries = ["from-checkpoint"]
        await registry.save_state(job.id, state.model_dump(mode="json"))

        fake = _FakeOrchestrator()
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        await worker.run_job(
            _context(), settings, registry, job_id=job.id, kind="resume", initial_state=None
        )

        assert fake.ran_with.search_queries == ["from-checkpoint"]

    async def test_clears_live_usage_when_the_run_ends(self, settings, registry, job, monkeypatch):
        await registry.snapshot_live_usage(job.id, 1.0, 10, 5)
        fake = _FakeOrchestrator()
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await worker.run_job(
            _context(),
            settings,
            registry,
            job_id=job.id,
            kind="new",
            initial_state=state.model_dump(mode="json"),
        )

        fetched = await registry.get_job(job.id)
        assert fetched.live_cost_usd is None

    async def test_tells_slack_how_the_session_ended(self, settings, registry, job, monkeypatch):
        fake = _FakeOrchestrator()
        fake.cancel_reason = "Budget exceeded"
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))
        monkeypatch.setattr(pg_broadcast, "notify", AsyncMock())
        notify_slack = AsyncMock()
        monkeypatch.setattr(slack, "notify_session_end", notify_slack)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await worker.run_job(
            _context(),
            settings,
            registry,
            job_id=job.id,
            kind="new",
            initial_state=state.model_dump(mode="json"),
        )

        notify_slack.assert_awaited_once_with(settings, registry, job.id, reason="Budget exceeded")


class TestCheckpointHook:
    async def test_snapshots_live_usage_and_notifies(self, settings, registry, job, monkeypatch):
        fake = _FakeOrchestrator(cost=1.5, tokens=(200, 80))
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))
        notified = []

        async def _notify(dsn, jid, event):
            notified.append((jid, event))

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        await worker.run_job(
            _context(),
            settings,
            registry,
            job_id=job.id,
            kind="new",
            initial_state=state.model_dump(mode="json"),
        )
        # The checkpoint hook is bound but never fired by this fake (run()
        # doesn't call it) — invoke it directly to test its own behavior.
        await fake.on_checkpoint(job.id, state)

        fetched = await registry.get_job(job.id)
        assert fetched.live_cost_usd == pytest.approx(1.5)
        assert fetched.live_input_tokens == 200
        assert "checkpoint" in [e for _, e in notified]


class TestBudgetCancellation:
    async def test_over_budget_raises_job_aborted(self, registry, job, tmp_path, monkeypatch):
        settings = Settings(
            db_path=str(tmp_path / "x.db"),
            config_path=tmp_path / "default.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
            budget_usd=5.0,
        )
        await registry.save_final_article(job.id, "x", has_images=False)  # unrelated, just touch DB

        class OverBudgetOrchestrator(_FakeOrchestrator):
            async def run(self, state, job_id):
                self.ran_with = state
                assert self.on_checkpoint is not None
                await self.on_checkpoint(job_id, state)

        fake = OverBudgetOrchestrator(cost=10.0)
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        with pytest.raises(procrastinate.exceptions.JobAborted):
            await worker.run_job(
                _context(),
                settings,
                registry,
                job_id=job.id,
                kind="new",
                initial_state=state.model_dump(mode="json"),
            )
        assert "5.00" in fake.cancel_reason

    async def test_other_workers_live_spend_counts_toward_the_ceiling(
        self, registry, job, tmp_path, monkeypatch
    ):
        """This job alone (1.0) is well under the 5.0 ceiling, but another
        worker's in-flight job has spent 4.5 — together they're over, so this
        job must stop. Checking only its own session would let it carry on."""
        settings = Settings(
            db_path=str(tmp_path / "x.db"),
            config_path=tmp_path / "default.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
            budget_usd=5.0,
        )
        other = await registry.create_job(
            topic="Other", preferences={}, project_path=str(tmp_path / "other"), config={}
        )
        await registry.snapshot_live_usage(other.id, 4.5, 100, 50)

        class CheckpointingOrchestrator(_FakeOrchestrator):
            async def run(self, state, job_id):
                self.ran_with = state
                assert self.on_checkpoint is not None
                await self.on_checkpoint(job_id, state)

        fake = CheckpointingOrchestrator(cost=1.0)
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        with pytest.raises(procrastinate.exceptions.JobAborted):
            await worker.run_job(
                _context(),
                settings,
                registry,
                job_id=job.id,
                kind="new",
                initial_state=state.model_dump(mode="json"),
            )
        assert "5.50 spent of $5.00" in fake.cancel_reason

    async def test_should_abort_raises_job_aborted(self, settings, registry, job, monkeypatch):
        class AbortingOrchestrator(_FakeOrchestrator):
            async def run(self, state, job_id):
                self.ran_with = state
                assert self.on_checkpoint is not None
                await self.on_checkpoint(job_id, state)

        fake = AbortingOrchestrator()
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        with pytest.raises(procrastinate.exceptions.JobAborted):
            await worker.run_job(
                _context(should_abort=True),
                settings,
                registry,
                job_id=job.id,
                kind="new",
                initial_state=state.model_dump(mode="json"),
            )

    async def test_bare_cancelled_error_never_escapes_run_job(
        self, settings, registry, job, monkeypatch
    ):
        """A run cancelled some other way (not via our own budget/abort checks)
        must still come out as JobAborted — never a bare CancelledError, which
        procrastinate's dispatch loop would treat as real task cancellation."""
        import asyncio

        class DirectlyCancelledOrchestrator(_FakeOrchestrator):
            async def run(self, state, job_id):
                raise asyncio.CancelledError("stopped externally")

        fake = DirectlyCancelledOrchestrator()
        monkeypatch.setattr(worker, "build_orchestrator", AsyncMock(return_value=fake))

        async def _notify(*a, **k):
            return None

        monkeypatch.setattr(pg_broadcast, "notify", _notify)

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        with pytest.raises(procrastinate.exceptions.JobAborted):
            await worker.run_job(
                _context(),
                settings,
                registry,
                job_id=job.id,
                kind="new",
                initial_state=state.model_dump(mode="json"),
            )
