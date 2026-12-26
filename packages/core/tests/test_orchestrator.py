"""Tests for Orchestrator pipeline logic.

Strategy: subclass Orchestrator to replace human gates and real LLM calls
with deterministic stubs so tests run without API keys.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from arti_core.jobs.models import JobStatus, StageType
from arti_core.jobs.registry import JobRegistry
from arti_core.jobs.stage_tracker import StageTracker
from arti_core.models.base import ResearchContext, SearchSource
from arti_core.orchestrator import Orchestrator
from arti_core.state import (
    AngleOption,
    ArticlePlan,
    PipelineState,
    SectionPlan,
    SupervisorVerdict,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _mock_router(roles: list[str] | None = None) -> MagicMock:
    """Return a ModelRouter mock whose get_provider() returns a stub provider."""
    stub_provider = AsyncMock()
    stub_provider.complete = AsyncMock(return_value='{"result": "ok"}')
    stub_provider.validate = AsyncMock(return_value=True)
    stub_provider.estimate_tokens = MagicMock(return_value=100)

    router = MagicMock()
    router.get_provider = MagicMock(return_value=stub_provider)
    router.get_model = MagicMock(return_value="test-model")
    router.has_role = MagicMock(return_value=True)
    return router


def _minimal_plan(project_path: str) -> ArticlePlan:
    return ArticlePlan(
        chosen_angle=AngleOption(
            id=1,
            title="Test Angle",
            description="desc",
            target_audience="all",
            tone="informative",
        ),
        headline_options=["Test Headline"],
        sections=[
            SectionPlan(id="s0_intro", title="Intro", key_points=["p1"], estimated_words=200),
            SectionPlan(id="s1_body", title="Body", key_points=["p2"], estimated_words=400),
        ],
        voice_guide="Clear and direct.",
        total_target_words=600,
    )


class StubOrchestrator(Orchestrator):
    """Orchestrator with human gates replaced by no-ops."""

    def __init__(self, registry, tmp_path):
        super().__init__(
            registry=registry,
            router=_mock_router(),
            tavily_key="fake-key",
            prompts_dir=str(Path(__file__).resolve().parents[3] / "config" / "prompts"),
        )
        self._tmp_path = tmp_path

    async def _query_review(self, state):
        # Auto-approve as-is
        return state

    async def _human_approval(self, state):
        # Always pick angle 1
        state.chosen_angle_id = state.proposed_angles[0].id if state.proposed_angles else 1
        return state


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
async def registry(tmp_path):
    db_path = str(tmp_path / "test.db")
    reg = JobRegistry(db_path=db_path)
    await reg.initialize()
    return reg


@pytest.fixture
async def job(registry, tmp_path):
    project_path = str(tmp_path / "project")
    Path(project_path).mkdir()
    return await registry.create_job(
        topic="Test Topic",
        preferences={"word_count": 600, "style": "informative"},
        project_path=project_path,
        config={},
    )


# ── Search cache tests ────────────────────────────────────────────────────────


class TestSearchCache:
    def test_roundtrip(self, tmp_path):
        from arti_core.search.cache import SearchCache

        cache = SearchCache(tmp_path / "cache")
        queries = ["query one", "query two"]
        ctx = ResearchContext(
            query="q",
            sources=[
                SearchSource(url="http://a.com", title="A", content="content A", source="tavily")
            ],
            raw_content="raw",
            cached=False,
        )
        assert not cache.has(queries)
        cache.set(queries, ctx)
        assert cache.has(queries)

        loaded = cache.get(queries)
        assert loaded is not None
        assert loaded.cached is True
        assert loaded.sources[0].url == "http://a.com"
        assert loaded.raw_content == "raw"

    def test_order_insensitive_key(self, tmp_path):
        from arti_core.search.cache import SearchCache

        cache = SearchCache(tmp_path / "cache")
        ctx = ResearchContext(query="q", sources=[], raw_content="x")
        cache.set(["a", "b"], ctx)
        # Reversed order should hit the same cache entry
        assert cache.has(["b", "a"])

    def test_cache_miss_returns_none(self, tmp_path):
        from arti_core.search.cache import SearchCache

        cache = SearchCache(tmp_path / "cache")
        assert cache.get(["nonexistent"]) is None

    def test_clear(self, tmp_path):
        from arti_core.search.cache import SearchCache

        cache = SearchCache(tmp_path / "cache")
        ctx = ResearchContext(query="q", sources=[], raw_content="x")
        cache.set(["q"], ctx)
        cache.clear()
        assert not cache.has(["q"])


# ── Voting integration ────────────────────────────────────────────────────────


class TestOrchestratorVoting:
    def test_assemble_draft(self, tmp_path):
        """_assemble_draft stitches sections in plan order."""
        state = PipelineState(
            topic="T",
            preferences={},
            project_path=str(tmp_path),
            plan=_minimal_plan(str(tmp_path)),
            sections={
                "s0_intro": "Intro content.",
                "s1_body": "Body content.",
            },
        )
        reg = MagicMock()
        orch = StubOrchestrator(reg, tmp_path)
        draft = orch._assemble_draft(state)
        assert "<!-- section:s0_intro -->" in draft
        assert "Intro content." in draft
        assert "Body content." in draft
        # Order: intro before body
        assert draft.index("s0_intro") < draft.index("s1_body")

    def test_assemble_draft_no_plan(self, tmp_path):
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        reg = MagicMock()
        orch = StubOrchestrator(reg, tmp_path)
        assert orch._assemble_draft(state) == ""


# ── Full pipeline flow (stubbed agents) ───────────────────────────────────────


class TestPipelinePhases:
    async def test_query_review_gate_auto_approves(self, registry, job, tmp_path):
        """Query review gate should set queries_approved = True."""
        state = PipelineState(
            job_id=job.id,
            topic="AI",
            preferences={},
            project_path=job.project_path,
            search_queries=["q1", "q2"],
        )
        orch = StubOrchestrator(registry, tmp_path)
        tracker_mock = MagicMock()
        tracker_mock.track = MagicMock(return_value=_make_async_ctx_manager(MagicMock()))
        state = await orch._phase_query_review(state, tracker_mock, job.id)
        assert state.queries_approved is True

    async def test_get_researcher_configs_fallback(self, registry, tmp_path):
        """If no roles are configured, falls back to researcher_1/anthropic."""
        router = MagicMock()
        router.get_provider = MagicMock(side_effect=KeyError("not found"))
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        configs = orch._get_researcher_configs()
        assert len(configs) == 1
        assert configs[0] == ("researcher_1", "anthropic")

    async def test_get_supervisor_configs_fallback(self, registry, tmp_path):
        """If no supervisor roles are configured, falls back to supervisor_1/claude."""
        router = MagicMock()
        router.get_provider = MagicMock(side_effect=KeyError("not found"))
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        configs = orch._get_supervisor_configs()
        assert len(configs) == 1
        assert configs[0] == ("supervisor_1", "anthropic")


# ── Voting result integration ─────────────────────────────────────────────────


class TestVotingIntegration:
    def test_sections_to_revise_set_on_fail(self, tmp_path):
        """After voting, sections_to_revise should reflect failing sections."""
        from arti_core.voting.supervisor_voting import SupervisorVoting

        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            SupervisorVerdict(
                supervisor_id="a",
                section_id="s0_intro",
                score=9.0,
                verdict="approve",
                feedback="",
                plan_adherence=True,
            ),
            SupervisorVerdict(
                supervisor_id="a",
                section_id="s1_body",
                score=5.0,
                verdict="revise",
                feedback="Needs work",
                plan_adherence=False,
            ),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is False
        assert "s1_body" in result["sections_to_revise"]
        assert "s0_intro" not in result["sections_to_revise"]

    def test_all_sections_approved(self, tmp_path):
        from arti_core.voting.supervisor_voting import SupervisorVoting

        voting = SupervisorVoting(strategy="average", threshold=8.0)
        verdicts = [
            SupervisorVerdict(
                supervisor_id="a",
                section_id="s0_intro",
                score=9.0,
                verdict="approve",
                feedback="",
                plan_adherence=True,
            ),
        ]
        result = voting.aggregate(verdicts)
        assert result["overall_approved"] is True
        assert result["sections_to_revise"] == []


# ── run() / resume() control flow ────────────────────────────────────────────


class TestRunResumeControlFlow:
    async def test_run_marks_paused_on_cancelled_error(self, registry, job, tmp_path, monkeypatch):
        orch = StubOrchestrator(registry, tmp_path)

        async def _boom(state, tracker, job_id):
            raise asyncio.CancelledError()

        monkeypatch.setattr(orch, "_run_pipeline", _boom)
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        with pytest.raises(asyncio.CancelledError):
            await orch.run(state, job.id)
        assert (await registry.get_job(job.id)).status == JobStatus.PAUSED

    async def test_run_marks_paused_on_keyboard_interrupt(
        self, registry, job, tmp_path, monkeypatch
    ):
        orch = StubOrchestrator(registry, tmp_path)

        async def _boom(state, tracker, job_id):
            raise KeyboardInterrupt()

        monkeypatch.setattr(orch, "_run_pipeline", _boom)
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        result = await orch.run(state, job.id)
        assert result.error == "Paused by user"
        assert (await registry.get_job(job.id)).status == JobStatus.PAUSED

    async def test_run_marks_failed_on_generic_exception(
        self, registry, job, tmp_path, monkeypatch
    ):
        orch = StubOrchestrator(registry, tmp_path)

        async def _boom(state, tracker, job_id):
            raise RuntimeError("pipeline exploded")

        monkeypatch.setattr(orch, "_run_pipeline", _boom)
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        with pytest.raises(RuntimeError, match="pipeline exploded"):
            await orch.run(state, job.id)
        job_row = await registry.get_job(job.id)
        assert job_row.status == JobStatus.FAILED
        assert job_row.error == "pipeline exploded"

    async def test_resume_noop_when_nothing_to_resume(self, registry, job, tmp_path, monkeypatch):
        orch = StubOrchestrator(registry, tmp_path)
        monkeypatch.setattr(StageTracker, "get_resume_point", AsyncMock(return_value=None))
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        result = await orch.resume(state, job.id)
        assert result is state

    async def test_resume_noop_when_already_exported(self, registry, job, tmp_path, monkeypatch):
        orch = StubOrchestrator(registry, tmp_path)
        monkeypatch.setattr(
            StageTracker, "get_resume_point", AsyncMock(return_value=StageType.EXPORT)
        )
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        result = await orch.resume(state, job.id)
        assert result is state

    async def test_resume_delegates_to_run_when_incomplete(
        self, registry, job, tmp_path, monkeypatch
    ):
        orch = StubOrchestrator(registry, tmp_path)
        monkeypatch.setattr(
            StageTracker, "get_resume_point", AsyncMock(return_value=StageType.RESEARCH)
        )
        run_mock = AsyncMock(return_value="ran")
        monkeypatch.setattr(orch, "run", run_mock)
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=job.project_path
        )
        result = await orch.resume(state, job.id)
        assert result == "ran"
        run_mock.assert_awaited_once_with(state, job.id)

    def test_default_writing_strategy_is_single_writer(self, registry):
        from arti_core.writing.strategy import SingleWriterStrategy

        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        assert isinstance(orch._writing_strategy, SingleWriterStrategy)

    def test_explicit_writing_strategy_is_used(self, registry):
        from arti_core.writing.strategy import RoundRobinStrategy

        strategy = RoundRobinStrategy({})
        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
            writing_strategy=strategy,
        )
        assert orch._writing_strategy is strategy

    async def test_run_pipeline_falls_back_to_role_name_when_model_lookup_fails(
        self, registry, job, tmp_path
    ):
        """_run_pipeline resolves each researcher's model name for the
        scheduler's per-model semaphore before building the seed graph; if
        the lookup fails, it falls back to the role name itself. Uses an
        already-fully-completed state so the scheduler has nothing to run
        and this exercises just that resolution step for real."""
        router = _mock_router()
        router.get_model = MagicMock(side_effect=RuntimeError("no model configured"))
        router._assignments = {"researcher_1": {"provider": "qwen"}}
        router.get_provider = MagicMock(return_value=AsyncMock())

        orch = StubOrchestrator(registry, tmp_path)
        orch._router = router
        state = PipelineState(
            job_id=job.id,
            topic="T",
            preferences={},
            project_path=job.project_path,
            queries_approved=True,
            merged_research="notes",
            plan=_minimal_plan(job.project_path),
            assembled_draft="draft",
            revision_complete=True,
            final_article="final",
            image_prompts_approved=True,
        )
        result = await orch.run(state, job.id)
        assert result.status.value == "complete"


# ── Human-interaction gates: core has none of its own (apps inject them) ──


class TestDefaultGates:
    @pytest.mark.parametrize(
        ("method", "name"),
        [
            ("_query_review", "query-review"),
            ("_human_approval", "angle"),
            ("_image_approval", "image"),
        ],
    )
    async def test_unwired_gate_fails_loudly(self, registry, tmp_path, method, name):
        orch = Orchestrator(
            registry=registry, router=_mock_router(), tavily_key="x", prompts_dir="config/prompts"
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        with pytest.raises(RuntimeError, match=f"No {name} gate wired"):
            await getattr(orch, method)(state)


# ── _write_article_with_images / _log_voting_breakdown edge cases ───────────


class TestOrchestratorHelperEdgeCases:
    def test_write_article_with_images_noop_when_no_generated_images(self, tmp_path):
        orch = StubOrchestrator(MagicMock(), tmp_path)
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        result = orch._write_article_with_images(state)
        assert result is None
        assert not (tmp_path / "final" / "article_with_images.md").exists()

    def test_log_voting_breakdown_noop_without_plan(self, tmp_path):
        orch = StubOrchestrator(MagicMock(), tmp_path)
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        # Should not raise even with no plan/verdicts.
        orch._log_voting_breakdown(state, {"section_results": {}, "sections_to_revise": []})

    def test_log_voting_breakdown_noop_without_verdicts(self, tmp_path):
        orch = StubOrchestrator(MagicMock(), tmp_path)
        state = PipelineState(
            topic="T",
            preferences={},
            project_path=str(tmp_path),
            plan=_minimal_plan(str(tmp_path)),
        )
        orch._log_voting_breakdown(state, {"section_results": {}, "sections_to_revise": []})


# ── Logging helpers: _agent_start / _agent_done ──────────────────────────────


class TestAgentLoggingHelpers:
    def test_phase_banner_prints_without_raising(self, registry, tmp_path):
        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._phase_banner("Some Phase")  # should not raise

    def test_agent_start_falls_back_when_model_lookup_fails(self, registry, tmp_path):
        router = MagicMock()
        router.get_model = MagicMock(side_effect=RuntimeError("no model"))
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_start("some_role")  # should not raise

    def test_agent_start_prints_model_name_on_success(self, registry, tmp_path):
        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_start("some_role", label="Some Agent")  # should not raise

    def test_agent_done_skips_token_lookup_when_tokens_is_none(self, registry, tmp_path):
        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_done("tavily", count=5, unit="sources", tokens=None)  # should not raise

    def test_agent_done_uses_explicit_token_count(self, registry, tmp_path):
        orch = Orchestrator(
            registry=registry,
            router=_mock_router(),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_done("some_role", tokens=1234)  # should not raise

    def test_agent_done_handles_missing_usage_gracefully(self, registry, tmp_path):
        router = MagicMock()
        router.get_provider = MagicMock(side_effect=RuntimeError("no provider"))
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_done("some_role")  # tokens=... default, get_provider raises internally

    def test_agent_done_auto_reads_usage_when_calls_recorded(self, registry, tmp_path):
        provider = MagicMock()
        provider.usage = {"calls": 3, "input": 1000, "output": 500}
        router = MagicMock()
        router.get_provider = MagicMock(return_value=provider)
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._agent_done("some_role")  # tokens=... default, provider has real usage


# ── Usage tracking: _save_session_usage / _print_usage_summary ──────────────


class TestUsageTracking:
    def _router_with_usage(self, rows: list[dict]) -> MagicMock:
        router = MagicMock()
        router.get_usage = MagicMock(return_value=rows)
        return router

    def test_save_session_usage_writes_new_file(self, registry, tmp_path):
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 100,
                    "output": 50,
                    "total": 150,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._save_session_usage(state)

        usage_path = tmp_path / "usage.json"
        assert usage_path.exists()
        history = json.loads(usage_path.read_text())
        assert len(history) == 1
        assert history[0]["providers"][0]["provider"] == "anthropic"

    def test_save_session_usage_recovers_from_corrupt_file(self, registry, tmp_path):
        (tmp_path / "usage.json").write_text("not valid json")
        router = self._router_with_usage([])
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._save_session_usage(state)  # should not raise
        history = json.loads((tmp_path / "usage.json").read_text())
        assert len(history) == 1  # started fresh, discarding the corrupt content

    def test_print_usage_summary_noop_with_nothing_to_report(self, registry, tmp_path):
        orch = Orchestrator(
            registry=registry,
            router=self._router_with_usage([]),
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._print_usage_summary()  # should not raise, prints nothing

    def test_print_usage_summary_prints_current_session_table(self, registry, tmp_path):
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 100,
                    "output": 50,
                    "total": 150,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        orch._imagen_stats = {"generated": 2, "failed": 1, "model": "imagen-3"}
        orch._print_usage_summary()  # should not raise

    def test_print_usage_summary_aggregates_multiple_sessions(self, registry, tmp_path):
        history = [
            {
                "providers": [
                    {
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "input": 100,
                        "output": 50,
                        "total": 150,
                        "calls": 1,
                    }
                ],
                "images": {"generated": 1, "failed": 0},
            },
            {
                "providers": [
                    {
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "input": 200,
                        "output": 100,
                        "total": 300,
                        "calls": 2,
                    }
                ],
                "images": {"generated": 0, "failed": 1},
            },
        ]
        (tmp_path / "usage.json").write_text(json.dumps(history))
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 50,
                    "output": 25,
                    "total": 75,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._print_usage_summary(state)  # should not raise, exercises the aggregation branch

    def test_print_usage_summary_returns_when_no_usage_file_exists(self, registry, tmp_path):
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 50,
                    "output": 25,
                    "total": 75,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._print_usage_summary(state)  # no usage.json on disk — should not raise

    def test_print_usage_summary_skips_aggregation_for_single_session(self, registry, tmp_path):
        history = [
            {
                "providers": [
                    {
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-5",
                        "input": 100,
                        "output": 50,
                        "total": 150,
                        "calls": 1,
                    }
                ],
                "images": {"generated": 0, "failed": 0},
            },
        ]
        (tmp_path / "usage.json").write_text(json.dumps(history))
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 50,
                    "output": 25,
                    "total": 75,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._print_usage_summary(state)  # only 1 session — no cumulative table

    def test_print_usage_summary_ignores_corrupt_history_file(self, registry, tmp_path):
        (tmp_path / "usage.json").write_text("not json")
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-4-5",
                    "input": 50,
                    "output": 25,
                    "total": 75,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="x",
            prompts_dir="config/prompts",
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        orch._print_usage_summary(state)  # should not raise


# ── Helper ────────────────────────────────────────────────────────────────────


def _make_async_ctx_manager(return_value):
    """Create an async context manager mock that yields return_value."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _cm():
        yield return_value

    return _cm()


# ── current_cost / current_tokens / on_checkpoint hook ──────────────────────


class TestLiveUsage:
    def _router_with_usage(self, rows: list[dict]) -> MagicMock:
        router = MagicMock()
        router.get_usage = MagicMock(return_value=rows)
        return router

    def test_current_cost_reflects_live_provider_counters(self, registry):
        router = self._router_with_usage(
            [
                {
                    "provider": "anthropic",
                    "model": "claude-sonnet-5",
                    "input": 1_000_000,
                    "output": 1_000_000,
                    "total": 2_000_000,
                    "calls": 1,
                }
            ]
        )
        orch = Orchestrator(registry=registry, router=router, tavily_key="x")
        # claude-sonnet-5: $2/MTok in + $10/MTok out = $12, no images generated.
        assert orch.current_cost() == pytest.approx(12.00)

    def test_current_cost_includes_generated_images(self, registry):
        router = self._router_with_usage([])
        orch = Orchestrator(registry=registry, router=router, tavily_key="x")
        orch._imagen_stats["model"] = "gemini-3.1-flash-image"
        orch._imagen_stats["generated"] = 2
        assert orch.current_cost() == pytest.approx(0.134)

    def test_current_tokens_sums_input_and_output_across_providers(self, registry):
        router = self._router_with_usage(
            [
                {
                    "provider": "a",
                    "model": "m1",
                    "input": 100,
                    "output": 20,
                    "total": 120,
                    "calls": 1,
                },
                {
                    "provider": "b",
                    "model": "m2",
                    "input": 50,
                    "output": 10,
                    "total": 60,
                    "calls": 1,
                },
            ]
        )
        orch = Orchestrator(registry=registry, router=router, tavily_key="x")
        assert orch.current_tokens() == (150, 30)

    async def test_persist_calls_on_checkpoint_hook(self, registry, tmp_path):
        router = self._router_with_usage([])
        seen: list[tuple[str, PipelineState]] = []

        async def on_checkpoint(job_id: str, state: PipelineState) -> None:
            seen.append((job_id, state))

        orch = Orchestrator(
            registry=registry, router=router, tavily_key="x", on_checkpoint=on_checkpoint
        )
        project_path = tmp_path / "project"
        project_path.mkdir()
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project_path), config={}
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(project_path))

        await orch._persist(state, job.id)

        assert seen == [(job.id, state)]

    async def test_cancel_reason_overrides_generic_cancelled_message(
        self, registry, tmp_path, monkeypatch
    ):
        router = self._router_with_usage([])
        orch = Orchestrator(registry=registry, router=router, tavily_key="x")
        orch.cancel_reason = "Budget exceeded ($20.50 spent of $20.00 allocated)"

        async def raise_cancelled(state, tracker, job_id):
            raise asyncio.CancelledError

        monkeypatch.setattr(orch, "_run_pipeline", raise_cancelled)
        project_path = tmp_path / "project"
        project_path.mkdir()
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project_path), config={}
        )
        state = PipelineState(topic="T", preferences={}, project_path=str(project_path))

        with pytest.raises(asyncio.CancelledError):
            await orch.run(state, job.id)

        assert state.error == "Budget exceeded ($20.50 spent of $20.00 allocated)"
