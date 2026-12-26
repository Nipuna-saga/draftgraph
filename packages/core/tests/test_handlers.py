"""Tests for the task-graph handlers (arti_core/tasks/handlers.py) — the actual
pipeline phase logic, extracted from Orchestrator during the scheduler
refactor. Each handler is exercised directly against a HandlerContext built
from a real JobRegistry/StageTracker (sqlite in tmp_path) and a role-keyed
mock router, mirroring the pattern in test_orchestrator.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_core.jobs.registry import JobRegistry
from arti_core.jobs.stage_tracker import StageTracker
from arti_core.models.base import ResearchContext, SearchSource
from arti_core.orchestrator import Orchestrator
from arti_core.state import (
    AngleOption,
    ArticlePlan,
    ImagePrompt,
    PipelineState,
    SectionPlan,
    SupervisorVerdict,
)
from arti_core.tasks.handlers import HandlerContext
from arti_core.tasks.handlers import (
    build_handlers,
    handle_angle_gate,
    handle_build_plan,
    handle_export,
    handle_harmonize,
    handle_generate_images,
    handle_image_gate,
    handle_plan_images,
    handle_merge_research,
    handle_plan_queries,
    handle_propose_angles,
    handle_query_gate,
    handle_research,
    handle_review_round,
    handle_revise_sections,
    handle_search,
    handle_seo,
    handle_write_sections,
)
from arti_core.tasks.models import Task, TaskType
from arti_core.voting.supervisor_voting import SupervisorVoting
from arti_core.writing.strategy import SingleWriterStrategy

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_router(responses: dict[str, str | Exception | list]) -> MagicMock:
    """Role-keyed router: get_provider(role) returns a provider whose
    complete() is canned per-role, so different agents in the same test can
    return different (or failing) responses. A list value becomes a
    side_effect sequence, for agents that call complete() more than once
    (e.g. ImagePlannerAgent: prompts JSON, then placement text)."""

    def _get_provider(role: str) -> MagicMock:
        provider = MagicMock()
        canned = responses.get(role, '{"result": "ok"}')
        if isinstance(canned, list):
            provider.complete = AsyncMock(side_effect=canned)
        elif isinstance(canned, Exception):
            provider.complete = AsyncMock(side_effect=canned)
        else:
            provider.complete = AsyncMock(return_value=canned)
        provider.model = f"model-for-{role}"
        return provider

    router = MagicMock()
    router.get_provider = MagicMock(side_effect=_get_provider)
    router.get_model = MagicMock(side_effect=lambda role: f"model-for-{role}")
    router.has_role = MagicMock(return_value=True)
    return router


def _minimal_plan() -> ArticlePlan:
    return ArticlePlan(
        chosen_angle=AngleOption(
            id=1, title="Test Angle", description="desc", target_audience="all", tone="informative"
        ),
        headline_options=["Test Headline"],
        sections=[
            SectionPlan(id="s0_intro", title="Intro", key_points=["p1"], estimated_words=200),
            SectionPlan(id="s1_body", title="Body", key_points=["p2"], estimated_words=400),
        ],
        voice_guide="Clear and direct.",
        total_target_words=600,
    )


@pytest.fixture
async def registry(tmp_path):
    reg = JobRegistry(db_path=str(tmp_path / "test.db"))
    await reg.initialize()
    return reg


@pytest.fixture
async def job(registry, tmp_path):
    project_path = str(tmp_path / "project")
    Path(project_path).mkdir()
    return await registry.create_job(
        topic="Test Topic", preferences={"word_count": 600}, project_path=project_path, config={}
    )


def _make_ctx(
    registry,
    job_id: str,
    responses: dict[str, str | Exception] | None = None,
    *,
    search: MagicMock | None = None,
    query_gate=None,
    angle_gate=None,
    image_gate=None,
    researcher_configs=None,
    supervisor_configs=None,
    max_revision_rounds: int = 3,
) -> HandlerContext:
    router = _make_router(responses or {})
    orch = Orchestrator(
        registry=registry,
        router=router,
        tavily_key="fake-key",
        prompts_dir="config/prompts",
    )
    return HandlerContext(
        registry=registry,
        router=router,
        tracker=StageTracker(registry, job_id),
        search=search or MagicMock(),
        voting=SupervisorVoting(strategy="average", threshold=8.0),
        writing_strategy=SingleWriterStrategy({}),
        prompts_dir="config/prompts",
        job_id=job_id,
        max_revision_rounds=max_revision_rounds,
        query_gate=query_gate or (lambda state: _identity(state)),
        angle_gate=angle_gate or (lambda state: _pick_first_angle(state)),
        image_gate=image_gate or (lambda state: _approve_prompts(state)),
        log=lambda msg: None,
        banner=lambda name: None,
        agent_start=lambda role, label=None: None,
        agent_done=lambda role, count=None, unit="tokens", tokens=...: None,
        assemble_draft=orch._assemble_draft,
        write_article_with_images=orch._write_article_with_images,
        log_voting_breakdown=orch._log_voting_breakdown,
        researcher_configs=researcher_configs or [],
        supervisor_configs=supervisor_configs or [],
        imagen_stats={"generated": 0, "failed": 0, "model": ""},
    )


async def _identity(state):
    return state


async def _pick_first_angle(state):
    state.chosen_angle_id = state.proposed_angles[0].id if state.proposed_angles else 1
    return state


async def _approve_prompts(state):
    return state.image_prompts


def _state(project_path: str, **kwargs) -> PipelineState:
    kwargs.setdefault("preferences", {})
    return PipelineState(topic="AI in healthcare", project_path=project_path, **kwargs)


# ── handle_plan_queries / handle_query_gate ──────────────────────────────────


class TestPlanQueriesAndGate:
    async def test_plan_queries_sets_search_queries(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"query_planner": json.dumps({"queries": ["q1", "q2"]})})
        state = _state(job.project_path)
        await handle_plan_queries(Task(id="t", type=TaskType.PLAN_QUERIES), state, ctx)
        assert state.search_queries == ["q1", "q2"]
        assert (Path(job.project_path) / "plan" / "search_queries.json").exists()

    async def test_query_gate_approves_and_updates_status(self, registry, job):
        seen = {}

        async def gate(state):
            seen["called"] = True
            return state

        ctx = _make_ctx(registry, job.id, query_gate=gate)
        state = _state(job.project_path, search_queries=["q1"])
        await handle_query_gate(Task(id="t", type=TaskType.QUERY_GATE), state, ctx)
        assert seen["called"] is True
        assert state.queries_approved is True


# ── handle_search / handle_research / handle_merge_research ─────────────────


class TestResearchPhase:
    async def test_search_cache_miss_calls_tavily(self, registry, job):
        ctx_ctx = ResearchContext(
            query="q1", sources=[SearchSource(url="http://a.com", title="A", content="c")]
        )
        search = MagicMock()
        search.multi_search = AsyncMock(return_value=ctx_ctx)
        ctx = _make_ctx(registry, job.id, search=search)
        state = _state(job.project_path, search_queries=["q1"])
        await handle_search(Task(id="t", type=TaskType.SEARCH), state, ctx)
        search.multi_search.assert_awaited_once()

    async def test_search_cache_hit_skips_tavily(self, registry, job):
        from arti_core.search.cache import SearchCache

        state = _state(job.project_path, search_queries=["q1"])
        cache = SearchCache(Path(state.project_path) / "research" / "cache")
        cache.set(["q1"], ResearchContext(query="q1", sources=[]))

        search = MagicMock()
        search.multi_search = AsyncMock()
        ctx = _make_ctx(registry, job.id, search=search)
        await handle_search(Task(id="t", type=TaskType.SEARCH), state, ctx)
        search.multi_search.assert_not_awaited()

    async def test_research_raises_when_cache_missing(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, search_queries=["q1"])
        task = Task(
            id="t", type=TaskType.RESEARCH, payload={"role": "researcher_1", "provider": "qwen"}
        )
        with pytest.raises(RuntimeError, match="Search results missing"):
            await handle_research(task, state, ctx)

    async def test_research_populates_raw_research(self, registry, job):
        from arti_core.search.cache import SearchCache

        state = _state(job.project_path, search_queries=["q1"])
        cache = SearchCache(Path(state.project_path) / "research" / "cache")
        cache.set(["q1"], ResearchContext(query="q1", sources=[], raw_content="raw context"))

        ctx = _make_ctx(registry, job.id, {"researcher_1": "Researcher notes here"})
        task = Task(
            id="t", type=TaskType.RESEARCH, payload={"role": "researcher_1", "provider": "qwen"}
        )
        await handle_research(task, state, ctx)
        assert state.raw_research["qwen"] == "Researcher notes here"

    async def test_merge_research_combines_notes(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"research_merger": "Merged research document"})
        state = _state(job.project_path, raw_research={"qwen": "notes A", "google": "notes B"})
        await handle_merge_research(Task(id="t", type=TaskType.MERGE_RESEARCH), state, ctx)
        assert state.merged_research == "Merged research document"

    async def test_merge_research_drops_empty_providers(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"research_merger": "Merged"})
        state = _state(job.project_path, raw_research={"qwen": "notes", "google": ""})
        await handle_merge_research(Task(id="t", type=TaskType.MERGE_RESEARCH), state, ctx)
        assert "google" not in state.raw_research
        assert state.merged_research == "Merged"

    async def test_merge_research_raises_when_all_empty(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, raw_research={"qwen": "", "google": ""})
        with pytest.raises(RuntimeError, match="All researchers failed"):
            await handle_merge_research(Task(id="t", type=TaskType.MERGE_RESEARCH), state, ctx)


# ── handle_propose_angles / handle_angle_gate / handle_build_plan ───────────


class TestPlanningPhase:
    async def test_propose_angles_success(self, registry, job):
        angles_json = json.dumps(
            [{"id": 1, "title": "A", "description": "D", "target_audience": "G", "tone": "t"}]
        )
        ctx = _make_ctx(registry, job.id, {"planner": angles_json})
        state = _state(job.project_path, merged_research="research notes")
        await handle_propose_angles(Task(id="t", type=TaskType.PROPOSE_ANGLES), state, ctx)
        assert len(state.proposed_angles) == 1

    async def test_propose_angles_falls_back_on_primary_failure(self, registry, job):
        angles_json = json.dumps(
            [{"id": 1, "title": "A", "description": "D", "target_audience": "G", "tone": "t"}]
        )
        ctx = _make_ctx(
            registry,
            job.id,
            {"planner": RuntimeError("overloaded"), "planner_fallback": angles_json},
        )
        state = _state(job.project_path, merged_research="notes")
        await handle_propose_angles(Task(id="t", type=TaskType.PROPOSE_ANGLES), state, ctx)
        assert len(state.proposed_angles) == 1

    async def test_propose_angles_raises_without_fallback_configured(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"planner": RuntimeError("boom")})
        ctx.router.has_role = MagicMock(return_value=False)
        state = _state(job.project_path, merged_research="notes")
        with pytest.raises(RuntimeError, match="boom"):
            await handle_propose_angles(Task(id="t", type=TaskType.PROPOSE_ANGLES), state, ctx)

    async def test_propose_angles_includes_feedback_and_clears_it(self, registry, job):
        """angle_feedback (set by a rejected round) must reach the prompt and
        be consumed exactly once — left set, it would silently steer an
        unrelated later regeneration too."""
        angles_json = json.dumps(
            [{"id": 1, "title": "A", "description": "D", "target_audience": "G", "tone": "t"}]
        )
        seen_prompts = []

        def _get_provider(role):
            provider = MagicMock()

            async def _complete(*, user_prompt, **kwargs):
                seen_prompts.append(user_prompt)
                return angles_json

            provider.complete = _complete
            provider.model = "model-for-planner"
            return provider

        ctx = _make_ctx(registry, job.id, {"planner": angles_json})
        ctx.router.get_provider = MagicMock(side_effect=_get_provider)
        state = _state(
            job.project_path,
            merged_research="research notes",
            angle_feedback="focus on cost of living, not AI",
        )
        await handle_propose_angles(Task(id="t", type=TaskType.PROPOSE_ANGLES), state, ctx)

        assert any("focus on cost of living, not AI" in p for p in seen_prompts)
        assert state.angle_feedback is None

    async def test_angle_gate_updates_status_and_calls_gate(self, registry, job):
        seen = {}

        async def gate(state):
            seen["called"] = True
            state.chosen_angle_id = 1
            return state

        ctx = _make_ctx(registry, job.id, angle_gate=gate)
        state = _state(
            job.project_path,
            proposed_angles=[
                AngleOption(id=1, title="A", description="D", target_audience="G", tone="t")
            ],
        )
        emitted = await handle_angle_gate(Task(id="t", type=TaskType.ANGLE_GATE), state, ctx)
        assert seen["called"] is True
        assert emitted is None

    async def test_angle_gate_regenerate_emits_a_fresh_propose_and_gate_pair(self, registry, job):
        """Returning None means "different angles, please" — the loop lives in
        the task graph via emission, mirroring the image gate's pattern, so it
        works the same for the CLI's interactive gate and a parked web gate."""
        ctx = _make_ctx(registry, job.id, angle_gate=lambda state: _regenerate_angles())
        state = _state(
            job.project_path,
            proposed_angles=[
                AngleOption(id=1, title="A", description="D", target_audience="G", tone="t")
            ],
        )

        emitted = await handle_angle_gate(
            Task(id="t", type=TaskType.ANGLE_GATE, payload={"round": 1}), state, ctx
        )

        assert emitted is not None and len(emitted) == 2
        propose_again, gate_again = emitted
        assert propose_again.type is TaskType.PROPOSE_ANGLES
        assert gate_again.type is TaskType.ANGLE_GATE
        assert gate_again.payload["round"] == 2
        # Inserted before build_plan so a plan can't be built from a stale angle.
        assert "build_plan" in gate_again.blocks
        assert state.chosen_angle_id is None

    async def test_build_plan_constructs_article_plan(self, registry, job):
        plan_json = json.dumps(
            {
                "chosen_angle": {
                    "id": 1,
                    "title": "A",
                    "description": "D",
                    "target_audience": "G",
                    "tone": "t",
                },
                "headline_options": ["H1"],
                "sections": [
                    {"id": "s0", "title": "Intro", "key_points": ["p"], "estimated_words": 200},
                ],
                "voice_guide": "Clear",
                "total_target_words": 200,
            }
        )
        ctx = _make_ctx(registry, job.id, {"planner": plan_json})
        state = _state(
            job.project_path,
            merged_research="notes",
            chosen_angle_id=1,
            proposed_angles=[
                AngleOption(id=1, title="A", description="D", target_audience="G", tone="t")
            ],
        )
        await handle_build_plan(Task(id="t", type=TaskType.BUILD_PLAN), state, ctx)
        assert state.plan is not None
        assert len(state.plan.sections) == 1


# ── handle_write_sections / handle_seo ───────────────────────────────────────


class TestWritingPhase:
    async def test_write_sections_assembles_draft(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"section_writer": "Section content"})
        state = _state(job.project_path, plan=_minimal_plan())
        await handle_write_sections(Task(id="t", type=TaskType.WRITE_SECTIONS), state, ctx)
        assert state.assembled_draft
        assert "Section content" in state.assembled_draft

    async def test_seo_sets_report(self, registry, job):
        seo_json = json.dumps({"primary_keywords": ["ai"]})
        ctx = _make_ctx(registry, job.id, {"seo_agent": seo_json})
        state = _state(job.project_path, assembled_draft="Draft text")
        await handle_seo(Task(id="t", type=TaskType.SEO), state, ctx)
        assert state.seo_report == {"primary_keywords": ["ai"]}

    async def test_seo_logs_without_model_name_when_lookup_fails(self, registry, job):
        seo_json = json.dumps({"primary_keywords": ["ai"]})
        ctx = _make_ctx(registry, job.id, {"seo_agent": seo_json})
        # First call is Agent.__init__'s own get_model(role) — must succeed so
        # construction doesn't blow up. Only the handler's post-hoc lookup
        # (for the log line) should fail.
        ctx.router.get_model = MagicMock(
            side_effect=["model-for-seo_agent", RuntimeError("no model configured")]
        )
        state = _state(job.project_path, assembled_draft="Draft text")
        # Should not raise even though the post-hoc model-name lookup fails.
        await handle_seo(Task(id="t", type=TaskType.SEO), state, ctx)
        assert state.seo_report == {"primary_keywords": ["ai"]}


# ── handle_review_round / handle_revise_sections ─────────────────────────────


def _verdict_json(section_id: str, score: float, verdict: str) -> str:
    return json.dumps(
        {
            "sections": [
                {
                    "section_id": section_id,
                    "overall_score": score,
                    "verdict": verdict,
                    "feedback": "feedback text",
                }
            ]
        }
    )


class TestReviewAndRevision:
    async def test_review_round_all_approved_completes(self, registry, job):
        approve_all = json.dumps(
            {
                "sections": [
                    {"section_id": "s0_intro", "overall_score": 9.0, "verdict": "approve"},
                    {"section_id": "s1_body", "overall_score": 9.0, "verdict": "approve"},
                ]
            }
        )
        ctx = _make_ctx(
            registry,
            job.id,
            {"supervisor_1": approve_all},
            supervisor_configs=[("supervisor_1", "anthropic")],
        )
        state = _state(job.project_path, plan=_minimal_plan())
        emitted = await handle_review_round(
            Task(id="t", type=TaskType.REVIEW_ROUND, payload={"round": 1}), state, ctx
        )
        assert emitted is None
        assert state.revision_complete is True

    async def test_review_round_emits_revision_and_next_round(self, registry, job):
        needs_revision = json.dumps(
            {
                "sections": [
                    {
                        "section_id": "s0_intro",
                        "overall_score": 3.0,
                        "verdict": "revise",
                        "feedback": "needs work",
                    },
                    {"section_id": "s1_body", "overall_score": 9.0, "verdict": "approve"},
                ]
            }
        )
        ctx = _make_ctx(
            registry,
            job.id,
            {"supervisor_1": needs_revision},
            supervisor_configs=[("supervisor_1", "anthropic")],
        )
        state = _state(job.project_path, plan=_minimal_plan())
        emitted = await handle_review_round(
            Task(id="t", type=TaskType.REVIEW_ROUND, payload={"round": 1}), state, ctx
        )
        assert emitted is not None
        assert len(emitted) == 2
        revise_task, next_review = emitted
        assert revise_task.type == TaskType.REVISE_SECTIONS
        assert next_review.type == TaskType.REVIEW_ROUND
        assert next_review.payload["round"] == 2
        assert "harmonize" in next_review.blocks
        assert state.revision_complete is False

    async def test_review_round_stops_at_max_rounds(self, registry, job):
        needs_revision = json.dumps(
            {"sections": [{"section_id": "s0_intro", "overall_score": 2.0, "verdict": "revise"}]}
        )
        ctx = _make_ctx(
            registry,
            job.id,
            {"supervisor_1": needs_revision},
            supervisor_configs=[("supervisor_1", "anthropic")],
            max_revision_rounds=2,
        )
        state = _state(job.project_path, plan=_minimal_plan())
        emitted = await handle_review_round(
            Task(id="t", type=TaskType.REVIEW_ROUND, payload={"round": 2}), state, ctx
        )
        assert emitted is None
        assert state.revision_complete is True
        assert state.sections_to_revise == []

    async def test_revise_sections_updates_flagged_section_only(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"section_writer": "Revised content"})
        plan = _minimal_plan()
        state = _state(
            job.project_path,
            plan=plan,
            sections={"s0_intro": "Old intro", "s1_body": "Old body"},
            section_writer_assignments={"s0_intro": "section_writer", "s1_body": "section_writer"},
        )
        voting_result = {
            "section_results": {"s0_intro": {"combined_feedback": "fix it", "avg_score": 3.0}},
            "sections_to_revise": ["s0_intro"],
        }
        task = Task(
            id="t",
            type=TaskType.REVISE_SECTIONS,
            payload={"round": 1, "voting_result": voting_result},
        )
        await handle_revise_sections(task, state, ctx)
        assert state.sections["s0_intro"] == "Revised content"
        assert state.sections["s1_body"] == "Old body"
        assert len(state.revision_history) == 1

    async def test_review_round_logs_and_continues_when_a_supervisor_fails(self, registry, job):
        approve_all = json.dumps(
            {
                "sections": [
                    {"section_id": "s0_intro", "overall_score": 9.0, "verdict": "approve"},
                    {"section_id": "s1_body", "overall_score": 9.0, "verdict": "approve"},
                ]
            }
        )
        ctx = _make_ctx(
            registry,
            job.id,
            {"supervisor_1": RuntimeError("provider down"), "supervisor_2": approve_all},
            supervisor_configs=[("supervisor_1", "anthropic"), ("supervisor_2", "google")],
        )
        state = _state(job.project_path, plan=_minimal_plan())
        # Should not raise — a failed supervisor is logged and skipped, voting
        # proceeds on whichever supervisors succeeded.
        await handle_review_round(
            Task(id="t", type=TaskType.REVIEW_ROUND, payload={"round": 1}), state, ctx
        )
        assert len(state.supervisor_verdicts) == 2  # only supervisor_2's verdicts

    async def test_revise_sections_falls_back_from_merger_role(self, registry, job):
        """A section previously assigned to draft_merger/draft_judge (competitive
        mode) must revise via section_writer, not those resolution-only roles."""
        ctx = _make_ctx(registry, job.id, {"section_writer": "Revised"})
        plan = _minimal_plan()
        state = _state(
            job.project_path,
            plan=plan,
            sections={"s0_intro": "Old"},
            section_writer_assignments={"s0_intro": "draft_merger"},
        )
        voting_result = {
            "section_results": {"s0_intro": {"avg_score": 3.0}},
            "sections_to_revise": ["s0_intro"],
        }
        task = Task(
            id="t",
            type=TaskType.REVISE_SECTIONS,
            payload={"round": 1, "voting_result": voting_result},
        )
        await handle_revise_sections(task, state, ctx)
        assert state.sections["s0_intro"] == "Revised"

    async def test_revise_sections_logs_without_model_name_when_lookup_fails(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"section_writer": "Revised content"})
        # The handler's own pre-construction log-line lookup is called first
        # and must tolerate failure; SectionWriterAgent's construction-time
        # lookup comes second and must still succeed.
        ctx.router.get_model = MagicMock(
            side_effect=[RuntimeError("no model configured"), "model-for-section_writer"]
        )
        plan = _minimal_plan()
        state = _state(
            job.project_path,
            plan=plan,
            sections={"s0_intro": "Old"},
            section_writer_assignments={"s0_intro": "section_writer"},
        )
        voting_result = {
            "section_results": {"s0_intro": {"avg_score": 3.0}},
            "sections_to_revise": ["s0_intro"],
        }
        task = Task(
            id="t",
            type=TaskType.REVISE_SECTIONS,
            payload={"round": 1, "voting_result": voting_result},
        )
        await handle_revise_sections(task, state, ctx)
        assert state.sections["s0_intro"] == "Revised content"


# ── handle_harmonize / handle_export ──────────────────────────────────────────


class TestHarmonizeAndExport:
    async def test_harmonize_sets_final_article(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"tone_harmonizer": "Polished article"})
        state = _state(job.project_path, assembled_draft="Draft", plan=_minimal_plan())
        await handle_harmonize(Task(id="t", type=TaskType.HARMONIZE), state, ctx)
        assert state.final_article == "Polished article"

    async def test_harmonize_mirrors_the_article_into_the_job_row(self, registry, job):
        """The web app's /article endpoint reads this column, not the disk
        file — a web tier shouldn't need filesystem access to the job folder."""
        ctx = _make_ctx(registry, job.id, {"tone_harmonizer": "Polished article"})
        state = _state(job.project_path, assembled_draft="Draft", plan=_minimal_plan())
        await handle_harmonize(Task(id="t", type=TaskType.HARMONIZE), state, ctx)

        fetched = await registry.get_job(job.id)
        assert fetched.final_article_markdown == "Polished article"
        assert fetched.final_article_has_images is False

    async def test_export_computes_metadata(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(
            job.project_path,
            final_article="word " * 100,
            supervisor_verdicts=[
                SupervisorVerdict(
                    supervisor_id="a",
                    section_id="s0",
                    score=9.0,
                    verdict="approve",
                    feedback="",
                    plan_adherence=True,
                )
            ],
        )
        await handle_export(Task(id="t", type=TaskType.EXPORT), state, ctx)
        assert state.metadata["word_count"] == 100
        assert state.metadata["avg_supervisor_score"] == 9.0


# ── image tasks: plan → gate → generate ──────────────────────────────────────

_ONE_PROMPT = json.dumps(
    {
        "image_prompts": [
            {"id": "main", "type": "main", "title": "Hero", "prompt": "p", "placement": "top"}
        ]
    }
)
_PLACEMENT = "<!-- IMAGE:main -->\n\nBody text."


def _mock_imagen(write_file: bool = False, fail: bool = False):
    """Patch ImagenProvider. ImagePlannerAgent makes two provider calls (prompts
    JSON, then placement text), which is why routers below pass a list."""
    patcher = patch("arti_core.models.imagen_provider.ImagenProvider")
    cls = patcher.start()
    inst = MagicMock()
    inst.MODEL = "test-imagen-model"
    if fail:
        inst.generate_and_save = AsyncMock(side_effect=RuntimeError("generation failed"))
    elif write_file:

        async def fake_save(prompt, output_path, aspect_ratio):
            output_path.write_bytes(b"fake")

        inst.generate_and_save = AsyncMock(side_effect=fake_save)
    else:
        inst.generate_and_save = AsyncMock()
    cls.return_value = inst
    return patcher


class TestBuildHandlers:
    def test_build_handlers_covers_every_implemented_task_type(self):
        # RESEARCH_GAP is a defined TaskType with no handler yet — it's the
        # extension point for dynamic gap-fill research, not implemented.
        handlers = build_handlers()
        assert set(handlers.keys()) == set(TaskType) - {TaskType.RESEARCH_GAP}


class TestPlanImages:
    async def test_noop_when_images_not_requested(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, preferences={})
        assert await handle_plan_images(Task(id="t", type=TaskType.PLAN_IMAGES), state, ctx) is None
        assert state.image_prompts == []

    async def test_populates_prompts(self, registry, job):
        ctx = _make_ctx(registry, job.id, {"image_planner": [_ONE_PROMPT, _PLACEMENT]})
        state = _state(
            job.project_path, preferences={"main_image": True}, final_article="Body text."
        )
        await handle_plan_images(Task(id="t", type=TaskType.PLAN_IMAGES), state, ctx)
        assert [p.id for p in state.image_prompts] == ["main"]
        assert state.article_with_placeholders == _PLACEMENT


class TestImageGate:
    async def test_noop_when_images_not_requested(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, preferences={})
        assert await handle_image_gate(Task(id="t", type=TaskType.IMAGE_GATE), state, ctx) is None

    async def test_approval_marks_prompts_approved(self, registry, job):
        ctx = _make_ctx(registry, job.id, image_gate=_approve_prompts)
        state = _state(job.project_path, preferences={"main_image": True})
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="H", prompt="p", placement="top")
        ]
        emitted = await handle_image_gate(Task(id="t", type=TaskType.IMAGE_GATE), state, ctx)
        assert emitted is None
        assert state.image_prompts_approved is True
        assert len(state.image_prompts) == 1

    async def test_empty_approval_skips_generation(self, registry, job):
        ctx = _make_ctx(registry, job.id, image_gate=lambda state: _empty_approval())
        state = _state(job.project_path, preferences={"main_image": True})
        await handle_image_gate(Task(id="t", type=TaskType.IMAGE_GATE), state, ctx)
        assert state.image_prompts_approved is True
        assert state.image_prompts == []

    async def test_regenerate_emits_a_fresh_plan_and_gate_pair(self, registry, job):
        """Returning None means "regenerate". The loop lives in the task graph via
        emission rather than a while-loop inside the handler, so it works the same
        for the CLI's interactive gate and a parked web gate."""
        ctx = _make_ctx(registry, job.id, image_gate=lambda state: _regenerate())
        state = _state(job.project_path, preferences={"main_image": True})
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="H", prompt="p", placement="top")
        ]

        emitted = await handle_image_gate(
            Task(id="t", type=TaskType.IMAGE_GATE, payload={"round": 1}), state, ctx
        )

        assert emitted is not None and len(emitted) == 2
        plan_again, gate_again = emitted
        assert plan_again.type is TaskType.PLAN_IMAGES
        assert gate_again.type is TaskType.IMAGE_GATE
        assert gate_again.payload["round"] == 2
        # Inserted before generation so images can't be produced from stale prompts.
        assert "generate_images" in gate_again.blocks
        # Prompts cleared so the re-emitted PLAN_IMAGES isn't skipped by its guard.
        assert state.image_prompts == []
        assert state.image_prompts_approved is False


class TestGenerateImages:
    async def test_noop_when_images_not_requested(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, preferences={})
        result = await handle_generate_images(
            Task(id="t", type=TaskType.GENERATE_IMAGES), state, ctx
        )
        assert result is None

    async def test_noop_when_no_prompts_approved(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, preferences={"main_image": True})
        await handle_generate_images(Task(id="t", type=TaskType.GENERATE_IMAGES), state, ctx)
        assert state.generated_images == []

    async def test_generates_and_writes_article_with_images(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(
            job.project_path,
            preferences={"main_image": True},
            final_article="Body text.",
            article_with_placeholders=_PLACEMENT,
        )
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="Hero", prompt="p", placement="top")
        ]
        patcher = _mock_imagen(write_file=True)
        try:
            await handle_generate_images(Task(id="t", type=TaskType.GENERATE_IMAGES), state, ctx)
        finally:
            patcher.stop()

        assert len(state.generated_images) == 1
        assert ctx.imagen_stats["generated"] == 1
        final_path = Path(job.project_path) / "final" / "article_with_images.md"
        assert final_path.exists()
        assert "![Hero]" in final_path.read_text()

        fetched = await registry.get_job(job.id)
        assert fetched.final_article_has_images is True
        assert "![Hero]" in fetched.final_article_markdown

    async def test_failure_increments_failed_count(self, registry, job):
        ctx = _make_ctx(registry, job.id)
        state = _state(job.project_path, preferences={"main_image": True}, final_article="Body")
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="Hero", prompt="p", placement="top")
        ]
        patcher = _mock_imagen(fail=True)
        try:
            await handle_generate_images(Task(id="t", type=TaskType.GENERATE_IMAGES), state, ctx)
        finally:
            patcher.stop()

        assert ctx.imagen_stats["failed"] == 1
        assert state.generated_images == []


async def _empty_approval():
    return []


async def _regenerate():
    return None


async def _regenerate_angles():
    return None
