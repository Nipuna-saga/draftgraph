from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from arti_core.agents.draft_judge import DraftJudgeAgent
from arti_core.agents.draft_merger import DraftMergerAgent
from arti_core.agents.image_planner import ImagePlannerAgent
from arti_core.agents.planner import PlannerAgent
from arti_core.agents.query_planner import QueryPlannerAgent
from arti_core.agents.research_merger import ResearchMergerAgent
from arti_core.agents.researcher import ResearcherAgent, format_sources
from arti_core.agents.section_writer import SectionWriterAgent
from arti_core.agents.seo_agent import SEOAgent
from arti_core.agents.supervisor import SupervisorAgent
from arti_core.agents.tone_harmonizer import ToneHarmonizerAgent
from arti_core.models.base import ResearchContext, SearchSource
from arti_core.state import AngleOption, ArticlePlan, PipelineState, SectionDraft, SectionPlan

# ── Helpers ───────────────────────────────────────────────────────────────────


def make_mock_router(response: str = "mock response") -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(return_value=response)
    provider.model = "claude-sonnet-4-5-20250514"

    router = MagicMock()
    router.get_provider.return_value = provider
    router.get_model.return_value = "claude-sonnet-4-5-20250514"
    return router


def make_state(tmp_path: Path, **kwargs) -> PipelineState:
    return PipelineState(
        topic="AI in healthcare",
        preferences={"word_count": 1200, "style": "informative"},
        project_path=str(tmp_path),
        **kwargs,
    )


def make_prompts_dir(tmp_path: Path, *roles: str) -> str:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir(exist_ok=True)
    for role in roles:
        (prompts_dir / f"{role}.txt").write_text(f"System prompt for {role}")
    return str(prompts_dir)


# ── Base Agent ────────────────────────────────────────────────────────────────


def test_base_agent_loads_prompt(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    assert "query_planner" in agent.system_prompt


def test_base_agent_missing_prompt_raises(tmp_path):
    router = make_mock_router()
    with pytest.raises(FileNotFoundError):
        QueryPlannerAgent(router, str(tmp_path))  # no prompts dir


def test_parse_json_plain(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    result = agent._parse_json('{"key": "value"}')
    assert result == {"key": "value"}


def test_parse_json_strips_markdown_fences(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    result = agent._parse_json('```json\n{"key": "value"}\n```')
    assert result == {"key": "value"}


def test_parse_json_raises_on_empty_text(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    with pytest.raises(ValueError, match="empty/None response"):
        agent._parse_json("")
    with pytest.raises(ValueError, match="empty/None response"):
        agent._parse_json(None)


def test_parse_json_extracts_object_from_surrounding_prose(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    result = agent._parse_json('Sure, here is the JSON: {"key": "value"} — hope that helps!')
    assert result == {"key": "value"}


def test_parse_json_extracts_array_from_surrounding_prose(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    result = agent._parse_json("Here you go: [1, 2, 3] enjoy")
    assert result == [1, 2, 3]


def test_parse_json_raises_clear_error_when_unparseable(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    with pytest.raises(json.JSONDecodeError, match="Could not extract valid JSON"):
        agent._parse_json("This is just plain prose, no JSON here at all.")


def test_parse_json_skips_malformed_object_candidate(tmp_path):
    """A {...}-shaped substring that itself fails to parse is skipped, not
    treated as a fatal error — extraction keeps looking (then gives up)."""
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    with pytest.raises(json.JSONDecodeError, match="Could not extract valid JSON"):
        agent._parse_json("prefix {this is not valid json} suffix")


def test_parse_json_dict_raises_on_bare_array(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    router = make_mock_router()
    agent = QueryPlannerAgent(router, prompts_dir)
    with pytest.raises(ValueError, match="Expected a JSON object, got list"):
        agent._parse_json_dict("[1, 2, 3]")


# ── QueryPlannerAgent ─────────────────────────────────────────────────────────


async def test_query_planner_sets_state_queries(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    response = json.dumps({"queries": ["query 1", "query 2", "query 3"]})
    router = make_mock_router(response)

    agent = QueryPlannerAgent(router, prompts_dir)
    state = make_state(tmp_path)
    await agent.run(state)

    assert state.search_queries == ["query 1", "query 2", "query 3"]


async def test_query_planner_saves_to_disk(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "query_planner")
    response = json.dumps({"queries": ["q1", "q2"]})
    router = make_mock_router(response)

    agent = QueryPlannerAgent(router, prompts_dir)
    state = make_state(tmp_path)
    await agent.run(state)

    saved = json.loads((tmp_path / "plan" / "search_queries.json").read_text())
    assert saved["queries"] == ["q1", "q2"]


# ── ResearcherAgent ───────────────────────────────────────────────────────────


async def test_researcher_stores_notes_in_state(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "researcher")
    router = make_mock_router("Research notes here")
    context = ResearchContext(
        query="AI healthcare",
        sources=[SearchSource(url="http://example.com", title="Example")],
        raw_content="Article content...",
    )
    agent = ResearcherAgent("researcher_1", "anthropic", router, prompts_dir, context)
    state = make_state(tmp_path)
    await agent.run(state)

    assert state.raw_research["anthropic"] == "Research notes here"


async def test_researcher_saves_to_disk(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "researcher")
    router = make_mock_router("Notes")
    context = ResearchContext(query="test", raw_content="content")
    agent = ResearcherAgent("researcher_1", "google", router, prompts_dir, context)
    state = make_state(tmp_path)
    await agent.run(state)

    assert (tmp_path / "research" / "google_synthesis.md").read_text() == "Notes"


async def test_researcher_prompt_includes_every_source(tmp_path):
    """One long page used to fill the whole prompt and hide the other sources."""
    prompts_dir = make_prompts_dir(tmp_path, "researcher")
    router = make_mock_router("Notes")
    sources = [SearchSource(url="http://long.com", title="Long", content="x" * 500_000)]
    sources += [
        SearchSource(url=f"http://s{i}.com", title=f"S{i}", content=f"fact {i}") for i in range(45)
    ]
    context = ResearchContext(query="q", sources=sources)
    agent = ResearcherAgent("researcher_1", "google", router, prompts_dir, context)
    await agent.run(make_state(tmp_path))

    prompt = router.get_provider.return_value.complete.call_args.kwargs["user_prompt"]
    for source in sources:
        assert source.url in prompt
    assert "fact 44" in prompt
    assert len(prompt) < 130_000


def test_format_sources_puts_key_passages_before_page_text():
    source = SearchSource(url="u", title="T", snippet="key passage", content="page " * 100)

    text = format_sources([source], max_chars=20)

    assert "key passage" in text
    assert text.index("key passage") < text.index("page")


def test_format_sources_does_not_repeat_a_snippet_used_as_content():
    source = SearchSource(url="u", title="T", snippet="only this", content="only this")

    assert format_sources([source]).count("only this") == 1


def test_format_sources_gives_unused_space_to_longer_sources():
    short = SearchSource(url="a", title="A", content="s" * 10)
    long = SearchSource(url="b", title="B", content="l" * 1000)

    text = format_sources([long, short], max_chars=100)

    assert text.count("s" * 10) == 1
    assert "l" * 90 in text
    assert "l" * 91 not in text


def test_format_sources_drops_menus_and_images_but_keeps_link_text():
    page = "* [Home](/) [Shop](/shop)\n![logo](x.png)\nRead [the report](http://r.com) today."
    source = SearchSource(url="u", title="T", content=page)

    text = format_sources([source])

    assert "Read the report today." in text
    assert "Shop" not in text
    assert "logo" not in text


# ── ResearchMergerAgent ───────────────────────────────────────────────────────


async def test_research_merger_combines_notes(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "research_merger")
    router = make_mock_router("Merged research")
    agent = ResearchMergerAgent(router, prompts_dir)
    state = make_state(
        tmp_path,
        raw_research={"anthropic": "Notes A", "google": "Notes B"},
    )
    await agent.run(state)

    assert state.merged_research == "Merged research"
    assert (tmp_path / "research" / "merged.md").read_text() == "Merged research"


async def test_research_merger_skips_empty_provider_notes(tmp_path):
    """A provider entry with empty notes contributes nothing to the merge
    prompt, but doesn't stop the other providers' notes from being used."""
    prompts_dir = make_prompts_dir(tmp_path, "research_merger")
    router = make_mock_router("merged")
    agent = ResearchMergerAgent(router, prompts_dir)
    state = make_state(
        tmp_path,
        raw_research={"anthropic": "Real notes", "google": ""},
    )
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Real notes" in user_prompt
    assert "Researcher: google" not in user_prompt


async def test_research_merger_passes_all_notes_to_provider(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "research_merger")
    router = make_mock_router("merged")
    agent = ResearchMergerAgent(router, prompts_dir)
    state = make_state(
        tmp_path,
        raw_research={"anthropic": "A notes", "google": "B notes", "openai": "C notes"},
    )
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs["user_prompt"] if call_args.kwargs else call_args[0][1]
    assert "A notes" in user_prompt
    assert "B notes" in user_prompt
    assert "C notes" in user_prompt


async def test_research_merger_does_not_cut_long_notes(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "research_merger")
    router = make_mock_router("merged")
    notes = "n" * 30_000 + " last finding"
    agent = ResearchMergerAgent(router, prompts_dir)
    await agent.run(make_state(tmp_path, raw_research={"openai": notes}))

    prompt = router.get_provider.return_value.complete.call_args.kwargs["user_prompt"]
    assert "last finding" in prompt


# ── PlannerAgent ──────────────────────────────────────────────────────────────


async def test_planner_propose_angles(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    angles_json = json.dumps(
        [
            {
                "id": 1,
                "title": "Angle A",
                "description": "Desc A",
                "target_audience": "General",
                "tone": "informative",
            },
            {
                "id": 2,
                "title": "Angle B",
                "description": "Desc B",
                "target_audience": "Tech",
                "tone": "technical",
            },
            {
                "id": 3,
                "title": "Angle C",
                "description": "Desc C",
                "target_audience": "Patients",
                "tone": "conversational",
            },
        ]
    )
    router = make_mock_router(angles_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research content")
    angles = await agent.propose_angles(state)

    assert len(angles) == 3
    assert state.proposed_angles == angles
    assert (tmp_path / "plan" / "angles.json").exists()


async def test_planner_build_plan(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    plan_json = json.dumps(
        {
            "chosen_angle": {
                "id": 1,
                "title": "Angle A",
                "description": "D",
                "target_audience": "G",
                "tone": "informative",
            },
            "headline_options": ["Headline 1", "Headline 2"],
            "sections": [
                {
                    "id": "section_0_intro",
                    "title": "Intro",
                    "key_points": ["Point A", "Point B"],
                    "estimated_words": 200,
                },
                {
                    "id": "section_1_body",
                    "title": "Body",
                    "key_points": ["Point C"],
                    "estimated_words": 800,
                },
            ],
            "voice_guide": "Friendly and clear.",
            "total_target_words": 1200,
        }
    )
    router = make_mock_router(plan_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    angle = AngleOption(id=1, title="A", description="D", target_audience="G", tone="inf")
    plan = await agent.build_plan(state, angle)

    assert isinstance(plan, ArticlePlan)
    assert len(plan.sections) == 2
    assert state.plan == plan
    assert (tmp_path / "plan" / "chosen_plan.json").exists()


async def test_planner_build_plan_fills_in_section_fields_the_model_omitted(tmp_path):
    """A model occasionally drops key_points/estimated_words for one section
    in an otherwise valid plan (seen in production) — this must not crash
    the whole job, since every downstream consumer treats both as optional/
    approximate."""
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    plan_json = json.dumps(
        {
            "chosen_angle": {
                "id": 1,
                "title": "Angle A",
                "description": "D",
                "target_audience": "G",
                "tone": "informative",
            },
            "headline_options": ["Headline 1"],
            "sections": [
                {
                    "id": "section_0_intro",
                    "title": "Intro",
                    "key_points": ["Point A"],
                    "estimated_words": 200,
                },
                # Missing key_points and estimated_words entirely.
                {"id": "section_1_incomplete", "title": "Incomplete"},
            ],
            "voice_guide": "Friendly and clear.",
            "total_target_words": 1000,
        }
    )
    router = make_mock_router(plan_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    angle = AngleOption(id=1, title="A", description="D", target_audience="G", tone="inf")

    plan = await agent.build_plan(state, angle)

    incomplete = plan.sections[1]
    assert incomplete.key_points == []
    assert incomplete.estimated_words == 500  # 1000 // 2 sections


async def test_planner_propose_angles_handles_wrapped_response(tmp_path):
    """Some models return {"angles": [...]} instead of a bare array."""
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    angles_json = json.dumps(
        {
            "angles": [
                {
                    "id": 1,
                    "title": "Angle A",
                    "description": "D",
                    "target_audience": "G",
                    "tone": "informative",
                }
            ]
        }
    )
    router = make_mock_router(angles_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    angles = await agent.propose_angles(state)
    assert len(angles) == 1
    assert angles[0].title == "Angle A"


async def test_planner_build_plan_injects_missing_chosen_angle(tmp_path):
    """If the model's plan response omits chosen_angle, the planner injects
    the one the human actually picked rather than leaving it unset."""
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    plan_json = json.dumps(
        {
            "headline_options": ["Headline 1"],
            "sections": [
                {
                    "id": "section_0_intro",
                    "title": "Intro",
                    "key_points": ["Point A"],
                    "estimated_words": 200,
                },
            ],
            "voice_guide": "Friendly and clear.",
            "total_target_words": 1200,
        }
    )
    router = make_mock_router(plan_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    angle = AngleOption(
        id=7, title="Chosen Angle", description="D", target_audience="G", tone="inf"
    )
    plan = await agent.build_plan(state, angle)

    assert plan.chosen_angle.id == 7
    assert plan.chosen_angle.title == "Chosen Angle"


async def test_planner_run_proposes_angles_only(tmp_path):
    """run() is a convenience wrapper — only proposes angles, doesn't build
    the full plan (the orchestrator calls build_plan separately after the
    human picks one)."""
    prompts_dir = make_prompts_dir(tmp_path, "planner")
    angles_json = json.dumps(
        [{"id": 1, "title": "A", "description": "D", "target_audience": "G", "tone": "inf"}]
    )
    router = make_mock_router(angles_json)
    agent = PlannerAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    result = await agent.run(state)

    assert result is state
    assert len(state.proposed_angles) == 1
    assert state.plan is None


# ── SectionWriterAgent ────────────────────────────────────────────────────────


async def test_section_writer_first_draft(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "section_writer")
    router = make_mock_router("Section content here")
    section = SectionPlan(
        id="section_0_intro",
        title="Introduction",
        key_points=["Hook", "Overview"],
        estimated_words=200,
    )
    agent = SectionWriterAgent(
        "section_writer",
        router,
        prompts_dir,
        section_plan=section,
        merged_research="Research notes",
        voice_guide="Clear and friendly",
    )
    state = make_state(tmp_path, current_version=1)
    await agent.run(state)

    assert state.sections["section_0_intro"] == "Section content here"
    assert (tmp_path / "drafts" / "v1" / "section_0_intro.md").read_text() == "Section content here"


async def test_section_writer_revision_includes_feedback(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "section_writer")
    router = make_mock_router("Revised content")
    section = SectionPlan(
        id="section_1_body",
        title="Body",
        key_points=["Detail A"],
        estimated_words=400,
    )
    agent = SectionWriterAgent(
        "section_writer",
        router,
        prompts_dir,
        section_plan=section,
        merged_research="Research",
        voice_guide="Neutral",
        feedback="Add more statistics",
        previous_content="Old content",
        other_sections={"section_0_intro": "Intro text"},
    )
    state = make_state(tmp_path, current_version=2)
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Add more statistics" in user_prompt
    assert "Old content" in user_prompt
    assert "Intro text" in user_prompt


# ── SEOAgent ──────────────────────────────────────────────────────────────────


async def test_seo_agent_sets_report(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "seo_agent")
    seo_json = json.dumps(
        {
            "primary_keyword": "AI healthcare",
            "secondary_keywords": ["AI diagnosis", "medical AI"],
            "title_tag": "AI in Healthcare 2025",
            "meta_description": "A look at AI transforming healthcare.",
            "search_intent": "informational",
        }
    )
    router = make_mock_router(seo_json)
    agent = SEOAgent(router, prompts_dir)
    state = make_state(tmp_path, merged_research="Research")
    await agent.run(state)

    assert state.seo_report["primary_keyword"] == "AI healthcare"
    assert (tmp_path / "seo" / "seo_report.json").exists()


async def test_seo_agent_uses_draft_when_available(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "seo_agent")
    router = make_mock_router('{"primary_keyword": "test"}')
    agent = SEOAgent(router, prompts_dir)
    state = make_state(tmp_path, assembled_draft="Full article draft text")
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Full article draft text" in user_prompt


async def test_seo_agent_uses_plan_outline_when_no_draft_yet(tmp_path):
    """Before writing starts (no assembled_draft), SEO analysis falls back
    to the plan's section outline plus research, not just raw research."""
    prompts_dir = make_prompts_dir(tmp_path, "seo_agent")
    router = make_mock_router('{"primary_keyword": "test"}')
    agent = SEOAgent(router, prompts_dir)
    plan = ArticlePlan(
        chosen_angle=AngleOption(id=1, title="T", description="D", target_audience="A", tone="t"),
        headline_options=[],
        sections=[
            SectionPlan(
                id="s0", title="Intro Section", key_points=["p1", "p2"], estimated_words=200
            )
        ],
        voice_guide="Clear",
        total_target_words=200,
    )
    state = make_state(tmp_path, merged_research="Research notes", plan=plan)
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Intro Section" in user_prompt
    assert "Article outline" in user_prompt


# ── SupervisorAgent ───────────────────────────────────────────────────────────


async def test_supervisor_parses_verdicts(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "supervisor")
    review_json = json.dumps(
        {
            "sections": [
                {
                    "section_id": "section_0_intro",
                    "overall_score": 8.5,
                    "verdict": "approve",
                    "feedback": "",
                    "scores": {
                        "plan_adherence": 9,
                        "quality": 8,
                        "accuracy": 8,
                        "flow": 9,
                    },
                },
                {
                    "section_id": "section_1_body",
                    "overall_score": 6.0,
                    "verdict": "revise",
                    "feedback": "Needs more data",
                    "scores": {
                        "plan_adherence": 6,
                        "quality": 6,
                        "accuracy": 7,
                        "flow": 5,
                    },
                },
            ],
            "overall": {
                "coherence_score": 7.5,
                "redundancy_issues": None,
                "seo_adherence": "partial",
                "completeness": "good",
            },
        }
    )
    router = make_mock_router(review_json)
    agent = SupervisorAgent("supervisor_1", "claude", router, prompts_dir)
    plan = ArticlePlan(
        chosen_angle=AngleOption(id=1, title="T", description="D", target_audience="A", tone="t"),
        headline_options=["H1"],
        sections=[],
        voice_guide="v",
        total_target_words=1200,
    )
    state = make_state(tmp_path, assembled_draft="Draft text", plan=plan)
    await agent.run(state)

    assert len(state.supervisor_verdicts) == 2
    assert state.supervisor_verdicts[0].verdict == "approve"
    assert state.supervisor_verdicts[1].verdict == "revise"
    assert state.supervisor_verdicts[1].feedback == "Needs more data"


async def test_supervisor_saves_review_file(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "supervisor")
    review_json = json.dumps(
        {
            "sections": [
                {
                    "section_id": "s0",
                    "overall_score": 9.0,
                    "verdict": "approve",
                    "feedback": "",
                    "scores": {
                        "plan_adherence": 9,
                        "quality": 9,
                        "accuracy": 9,
                        "flow": 9,
                    },
                }
            ],
            "overall": {
                "coherence_score": 9.0,
                "redundancy_issues": None,
                "seo_adherence": "good",
                "completeness": "complete",
            },
        }
    )
    router = make_mock_router(review_json)
    agent = SupervisorAgent("supervisor_1", "claude", router, prompts_dir)
    plan = ArticlePlan(
        chosen_angle=AngleOption(id=1, title="T", description="D", target_audience="A", tone="t"),
        headline_options=[],
        sections=[],
        voice_guide="v",
        total_target_words=1200,
    )
    state = make_state(tmp_path, assembled_draft="Draft", plan=plan, current_version=1)
    await agent.run(state)

    assert (tmp_path / "reviews" / "v1_supervisor_claude.json").exists()


# ── ToneHarmonizerAgent ───────────────────────────────────────────────────────


async def test_tone_harmonizer_sets_final_article(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "tone_harmonizer")
    router = make_mock_router("Polished article text")
    agent = ToneHarmonizerAgent(router, prompts_dir)
    plan = ArticlePlan(
        chosen_angle=AngleOption(id=1, title="T", description="D", target_audience="A", tone="t"),
        headline_options=[],
        sections=[],
        voice_guide="Clear and engaging",
        total_target_words=1200,
    )
    state = make_state(tmp_path, assembled_draft="Draft text", plan=plan)
    await agent.run(state)

    assert state.final_article == "Polished article text"
    assert (tmp_path / "final" / "article.md").read_text() == "Polished article text"


async def test_tone_harmonizer_passes_voice_guide(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "tone_harmonizer")
    router = make_mock_router("Polished")
    agent = ToneHarmonizerAgent(router, prompts_dir)
    plan = ArticlePlan(
        chosen_angle=AngleOption(id=1, title="T", description="D", target_audience="A", tone="t"),
        headline_options=[],
        sections=[],
        voice_guide="Conversational and warm",
        total_target_words=1200,
    )
    state = make_state(tmp_path, assembled_draft="Draft", plan=plan)
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Conversational and warm" in user_prompt


# ── DraftJudgeAgent ───────────────────────────────────────────────────────────


def _make_section_plan() -> SectionPlan:
    return SectionPlan(
        id="section_0_intro",
        title="Intro",
        key_points=["Hook", "Overview"],
        estimated_words=200,
    )


def _make_drafts() -> list[SectionDraft]:
    return [
        SectionDraft(writer_role="section_writer", content="Draft A content"),
        SectionDraft(writer_role="section_writer_2", content="Draft B content"),
    ]


async def test_draft_judge_returns_winner_from_response(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "draft_judge")
    verdict = json.dumps(
        {
            "rankings": [
                {"writer_role": "section_writer", "score": 6.0},
                {"writer_role": "section_writer_2", "score": 9.0},
            ],
            "winner": "section_writer_2",
        }
    )
    router = make_mock_router(verdict)
    agent = DraftJudgeAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    result = await agent.judge()

    assert result["winner"] == "section_writer_2"
    assert len(result["rankings"]) == 2


async def test_draft_judge_infers_winner_when_missing(tmp_path):
    """If the model omits "winner", pick the highest-scoring ranking."""
    prompts_dir = make_prompts_dir(tmp_path, "draft_judge")
    verdict = json.dumps(
        {
            "rankings": [
                {"writer_role": "section_writer", "score": 4.0},
                {"writer_role": "section_writer_2", "score": 8.5},
            ]
        }
    )
    router = make_mock_router(verdict)
    agent = DraftJudgeAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    result = await agent.judge()

    assert result["winner"] == "section_writer_2"


async def test_draft_judge_run_is_noop(tmp_path):
    """run() exists only to satisfy the Agent ABC — judge() is the real entry point."""
    prompts_dir = make_prompts_dir(tmp_path, "draft_judge")
    router = make_mock_router("{}")
    agent = DraftJudgeAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    state = make_state(tmp_path)
    result = await agent.run(state)
    assert result is state


async def test_draft_judge_prompt_includes_all_drafts(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "draft_judge")
    router = make_mock_router(json.dumps({"rankings": [], "winner": ""}))
    agent = DraftJudgeAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    await agent.judge()

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Draft A content" in user_prompt
    assert "Draft B content" in user_prompt


# ── DraftMergerAgent ──────────────────────────────────────────────────────────


async def test_draft_merger_returns_merged_text(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "draft_merger")
    router = make_mock_router("Merged section content")
    agent = DraftMergerAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    result = await agent.merge()
    assert result == "Merged section content"


async def test_draft_merger_run_is_noop(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "draft_merger")
    router = make_mock_router("text")
    agent = DraftMergerAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    state = make_state(tmp_path)
    result = await agent.run(state)
    assert result is state


async def test_draft_merger_prompt_includes_all_drafts(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "draft_merger")
    router = make_mock_router("Merged")
    agent = DraftMergerAgent(
        router, prompts_dir, _make_section_plan(), _make_drafts(), voice_guide="Clear"
    )
    await agent.merge()

    call_args = router.get_provider.return_value.complete.call_args
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "Draft A content" in user_prompt
    assert "Draft B content" in user_prompt


# ── ImagePlannerAgent ─────────────────────────────────────────────────────────


def _make_image_planner_router(prompts_json: str, placement_text: str) -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(side_effect=[prompts_json, placement_text])
    provider.model = "claude-sonnet-4-5-20250514"

    router = MagicMock()
    router.get_provider.return_value = provider
    router.get_model.return_value = "claude-sonnet-4-5-20250514"
    return router


async def test_image_planner_generates_prompts_and_places_tags(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "image_planner")
    prompts_json = json.dumps(
        {
            "image_prompts": [
                {
                    "id": "main",
                    "type": "main",
                    "title": "Hero",
                    "prompt": "A hero image",
                    "placement": "Article header",
                },
                {
                    "id": "content_1",
                    "type": "content",
                    "title": "Diagram",
                    "prompt": "A diagram",
                    "placement": "After: intro",
                },
            ]
        }
    )
    placement_text = "<!-- IMAGE:main -->\n\nArticle body.\n\n<!-- IMAGE:content_1 -->"
    router = _make_image_planner_router(prompts_json, placement_text)

    agent = ImagePlannerAgent(router, prompts_dir, main_image=True, content_images=1)
    state = make_state(tmp_path, final_article="Article body.")
    result = await agent.run(state)

    assert len(result.image_prompts) == 2
    assert result.image_prompts[0].id == "main"
    assert result.article_with_placeholders == placement_text
    assert (tmp_path / "images" / "prompts.json").exists()
    assert (tmp_path / "images" / "article_with_placeholders.md").read_text() == placement_text


async def test_image_planner_requests_correct_image_counts(tmp_path):
    prompts_dir = make_prompts_dir(tmp_path, "image_planner")
    prompts_json = json.dumps({"image_prompts": []})
    router = _make_image_planner_router(prompts_json, "placed")

    agent = ImagePlannerAgent(router, prompts_dir, main_image=True, content_images=2)
    state = make_state(tmp_path, final_article="Body text")
    await agent.run(state)

    call_args = router.get_provider.return_value.complete.call_args_list[0]
    user_prompt = call_args.kwargs.get("user_prompt") or call_args[0][1]
    assert "1 main/hero image" in user_prompt
    assert "content image #1" in user_prompt
    assert "content image #2" in user_prompt
