"""Tests for StageTracker.get_resume_point — used by Orchestrator.resume()
to find where a paused/failed job should pick back up."""

from __future__ import annotations

import pytest

from arti_core.jobs.models import JobStatus, StageType
from arti_core.jobs.registry import JobRegistry
from arti_core.jobs.stage_tracker import StageTracker


@pytest.fixture
async def registry(tmp_path):
    reg = JobRegistry(db_path=str(tmp_path / "test.db"))
    await reg.initialize()
    return reg


@pytest.fixture
async def job(registry):
    return await registry.create_job(
        topic="Test topic", preferences={}, project_path="/tmp/test_project", config={}
    )


class TestTrackParallelOutputPath:
    """output_path is caller-supplied metadata pointing at a file the caller
    already wrote (or writes right after) — e.g. one file per section in a
    parallel writing round. track_parallel must record it per-stage even
    though every task shares the same call, so each becomes its own
    inspectable artifact rather than all pointing at the same path."""

    async def test_output_path_is_recorded_per_stage(self, registry, job):
        tracker = StageTracker(registry, job.id)

        async def _write(text: str) -> str:
            return text

        await tracker.track_parallel(
            [
                {
                    "type": StageType.WRITING,
                    "label": "Write: Intro",
                    "coro": _write("intro content"),
                    "output_path": "drafts/v1/section_0.md",
                },
                {
                    "type": StageType.WRITING,
                    "label": "Write: Body",
                    "coro": _write("body content"),
                    "output_path": "drafts/v1/section_1.md",
                },
            ]
        )

        stages = await registry.get_stages(job.id)
        by_label = {s.stage_label: s.output_path for s in stages}
        assert by_label["Write: Intro"] == "drafts/v1/section_0.md"
        assert by_label["Write: Body"] == "drafts/v1/section_1.md"

    async def test_output_path_defaults_to_none_when_omitted(self, registry, job):
        tracker = StageTracker(registry, job.id)

        async def _run() -> str:
            return "no artifact for this one"

        await tracker.track_parallel(
            [{"type": StageType.SEO, "label": "SEO Analysis", "coro": _run()}]
        )


class _FakeProvider:
    """Stands in for LLMProvider — only the last-call usage properties
    StageTracker actually reads, set directly rather than via a real
    complete() call."""

    def __init__(self, input_tokens: int, output_tokens: int):
        self.last_input_tokens = input_tokens
        self.last_output_tokens = output_tokens


class _FakeRouter:
    """Stands in for ModelRouter — just enough to exercise
    StageTracker's auto-derivation of model_used/tokens."""

    def __init__(self, assignments: dict[str, tuple[str, _FakeProvider]]):
        # role -> (model, provider)
        self._assignments = assignments

    def has_role(self, role: str) -> bool:
        return role in self._assignments

    def get_model(self, role: str) -> str:
        return self._assignments[role][0]

    def get_provider(self, role: str) -> _FakeProvider:
        return self._assignments[role][1]


class TestAutoUsageCapture:
    """StageTracker(router=...) auto-derives model_used and input/output
    tokens from the provider a role actually used — no handler needs to
    pass them by hand."""

    async def test_track_auto_fills_model_and_tokens_for_a_known_role(self, registry, job):
        provider = _FakeProvider(input_tokens=120, output_tokens=45)
        router = _FakeRouter({"researcher_1": ("claude-sonnet-5", provider)})
        tracker = StageTracker(registry, job.id, router=router)

        async with tracker.track(
            StageType.RESEARCH, "Research", agent_role="researcher_1"
        ) as stage:
            stage.set_output("notes")

        stages = await registry.get_stages(job.id)
        assert stages[0].model_used == "claude-sonnet-5"
        assert stages[0].input_tokens == 120
        assert stages[0].output_tokens == 45
        assert stages[0].tokens_used == 165

    async def test_explicit_model_used_wins_over_auto_derived(self, registry, job):
        provider = _FakeProvider(input_tokens=10, output_tokens=5)
        router = _FakeRouter({"planner": ("claude-sonnet-5", provider)})
        tracker = StageTracker(registry, job.id, router=router)

        async with tracker.track(
            StageType.PLANNING, "Plan", agent_role="planner", model_used="explicit-override"
        ) as stage:
            stage.set_output("plan")

        stages = await registry.get_stages(job.id)
        assert stages[0].model_used == "explicit-override"

    async def test_no_router_leaves_tokens_at_default(self, registry, job):
        tracker = StageTracker(registry, job.id)  # no router

        async with tracker.track(
            StageType.RESEARCH, "Research", agent_role="researcher_1"
        ) as stage:
            stage.set_output("notes")

        stages = await registry.get_stages(job.id)
        assert stages[0].input_tokens == 0
        assert stages[0].output_tokens == 0
        assert stages[0].model_used is None

    async def test_no_agent_role_is_untouched_even_with_a_router(self, registry, job):
        router = _FakeRouter({})
        tracker = StageTracker(registry, job.id, router=router)

        async with tracker.track(StageType.HUMAN_APPROVAL, "Angle Approval (Human)") as stage:
            stage.set_output(None)

        stages = await registry.get_stages(job.id)
        assert stages[0].input_tokens == 0
        assert stages[0].output_tokens == 0
        assert stages[0].model_used is None

    async def test_unrecognized_role_is_ignored_gracefully(self, registry, job):
        router = _FakeRouter({})  # "researcher_1" not in assignments
        tracker = StageTracker(registry, job.id, router=router)

        async with tracker.track(
            StageType.RESEARCH, "Research", agent_role="researcher_1"
        ) as stage:
            stage.set_output("notes")

        stages = await registry.get_stages(job.id)
        assert stages[0].input_tokens == 0
        assert stages[0].model_used is None

    async def test_track_parallel_captures_usage_per_task(self, registry, job):
        provider_a = _FakeProvider(input_tokens=100, output_tokens=20)
        provider_b = _FakeProvider(input_tokens=50, output_tokens=10)
        router = _FakeRouter(
            {
                "researcher_1": ("model-a", provider_a),
                "researcher_2": ("model-b", provider_b),
            }
        )
        tracker = StageTracker(registry, job.id, router=router)

        async def _run(name: str) -> str:
            return name

        await tracker.track_parallel(
            [
                {
                    "type": StageType.RESEARCH,
                    "label": "Research 1",
                    "agent_role": "researcher_1",
                    "coro": _run("r1"),
                },
                {
                    "type": StageType.RESEARCH,
                    "label": "Research 2",
                    "agent_role": "researcher_2",
                    "coro": _run("r2"),
                },
            ]
        )

        stages = await registry.get_stages(job.id)
        by_label = {s.stage_label: s for s in stages}
        assert by_label["Research 1"].input_tokens == 100
        assert by_label["Research 1"].model_used == "model-a"
        assert by_label["Research 2"].input_tokens == 50
        assert by_label["Research 2"].model_used == "model-b"

        stages = await registry.get_stages(job.id)
        assert stages[0].output_path is None


class TestGetResumePoint:
    async def test_returns_failed_stage(self, registry, job):
        stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
        await registry.start_stage(stage.id)
        await registry.fail_stage(stage.id, "boom")

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result == StageType.RESEARCH

    async def test_returns_running_stage(self, registry, job):
        stage = await registry.create_stage(job.id, StageType.WRITING, "Writing")
        await registry.start_stage(stage.id)

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result == StageType.WRITING

    async def test_returns_never_started_pending_stage(self, registry, job):
        await registry.create_stage(job.id, StageType.PLANNING, "Planning")

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result == StageType.PLANNING

    async def test_prioritizes_earliest_incomplete_stage(self, registry, job):
        s1 = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
        await registry.start_stage(s1.id)
        await registry.complete_stage(s1.id)
        s2 = await registry.create_stage(job.id, StageType.PLANNING, "Planning")
        await registry.start_stage(s2.id)
        await registry.fail_stage(s2.id, "boom")

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result == StageType.PLANNING

    async def test_returns_human_approval_when_job_awaiting_input(self, registry, job):
        stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
        await registry.start_stage(stage.id)
        await registry.complete_stage(stage.id)
        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result == StageType.HUMAN_APPROVAL

    async def test_returns_none_when_everything_completed(self, registry, job):
        stage = await registry.create_stage(job.id, StageType.EXPORT, "Export")
        await registry.start_stage(stage.id)
        await registry.complete_stage(stage.id)

        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result is None

    async def test_returns_none_with_no_stages_at_all(self, registry, job):
        tracker = StageTracker(registry, job.id)
        result = await tracker.get_resume_point()
        assert result is None
