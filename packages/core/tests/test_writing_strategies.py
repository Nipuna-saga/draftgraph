"""Tests for writing strategies: single, round_robin, competitive."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_core.state import (
    AngleOption,
    ArticlePlan,
    PipelineState,
    SectionDraft,
    SectionPlan,
)
from arti_core.writing.strategy import (
    CompetitiveStrategy,
    RoundRobinStrategy,
    SingleWriterStrategy,
    WritingStrategy,
)

# ── Helpers ──────────────────────────────────────────────────────────────────


def _mock_router(roles=None):
    stub_provider = AsyncMock()
    stub_provider.complete = AsyncMock(return_value="Generated content here.")
    stub_provider.validate = AsyncMock(return_value=None)
    stub_provider.estimate_tokens = MagicMock(return_value=100)
    stub_provider.usage = {"calls": 1, "input": 100, "output": 50, "total": 150}

    router = MagicMock()
    router.get_provider = MagicMock(return_value=stub_provider)
    router.get_model = MagicMock(return_value="test-model")
    router.has_role = MagicMock(return_value=True)
    return router


def _mock_router_per_role(
    complete_by_role: dict[str, list],
    *,
    has_role: bool = True,
    get_model_raises: bool = False,
) -> MagicMock:
    """Role-keyed router: each role gets its own provider whose complete()
    follows a per-role side_effect sequence (success string or exception),
    consumed in call order — lets a specific section (by call position)
    fail while others on the same role succeed."""

    providers: dict[str, MagicMock] = {}

    def _get_provider(role: str) -> MagicMock:
        # Memoized like the real ModelRouter: repeated calls for the same
        # role return the same provider, so its side_effect list advances
        # across multiple agent instances (one per section) sharing a role.
        if role not in providers:
            provider = MagicMock()
            sequence = list(complete_by_role.get(role, ["Generated content here."]))
            provider.complete = AsyncMock(side_effect=sequence)
            providers[role] = provider
        return providers[role]

    router = MagicMock()
    router.get_provider = MagicMock(side_effect=_get_provider)
    if get_model_raises:
        router.get_model = MagicMock(side_effect=RuntimeError("no model"))
    else:
        router.get_model = MagicMock(return_value="test-model")
    router.has_role = MagicMock(return_value=has_role)
    return router


def _mock_tracker():
    tracker = MagicMock()

    async def fake_track_parallel(tasks):
        results = []
        for task in tasks:
            try:
                result = await task["coro"]
                results.append(result)
            except Exception as e:
                results.append(e)
        return results

    tracker.track_parallel = AsyncMock(side_effect=fake_track_parallel)
    return tracker


def _minimal_plan(project_path: str) -> ArticlePlan:
    return ArticlePlan(
        chosen_angle=AngleOption(
            id=1,
            title="Test",
            description="d",
            target_audience="all",
            tone="informative",
        ),
        headline_options=["H1"],
        sections=[
            SectionPlan(id="s0_intro", title="Intro", key_points=["p1"], estimated_words=200),
            SectionPlan(id="s1_body", title="Body", key_points=["p2"], estimated_words=400),
            SectionPlan(
                id="s2_conclusion",
                title="Conclusion",
                key_points=["p3"],
                estimated_words=200,
            ),
        ],
        voice_guide="Clear and direct.",
        total_target_words=800,
    )


def _make_state(tmp_path) -> PipelineState:
    project_path = str(tmp_path / "project")
    Path(project_path).mkdir(parents=True, exist_ok=True)
    (Path(project_path) / "drafts").mkdir(parents=True, exist_ok=True)
    return PipelineState(
        topic="Test Topic",
        preferences={"word_count": 800},
        project_path=project_path,
        plan=_minimal_plan(project_path),
        merged_research="Some research content.",
    )


# ── Factory tests ────────────────────────────────────────────────────────────


class TestStrategyFactory:
    def test_default_is_single(self):
        strategy = WritingStrategy.from_config({})
        assert isinstance(strategy, SingleWriterStrategy)

    def test_single_from_config(self):
        config = {"writing": {"strategy": "single"}}
        assert isinstance(WritingStrategy.from_config(config), SingleWriterStrategy)

    def test_round_robin_from_config(self):
        config = {
            "writing": {
                "strategy": "round_robin",
                "round_robin": {"writers": ["w1", "w2"]},
            }
        }
        strategy = WritingStrategy.from_config(config)
        assert isinstance(strategy, RoundRobinStrategy)
        assert strategy._writer_roles == ["w1", "w2"]

    def test_competitive_from_config(self):
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {
                    "writers": ["w1", "w2"],
                    "resolution": "merge",
                },
            }
        }
        strategy = WritingStrategy.from_config(config)
        assert isinstance(strategy, CompetitiveStrategy)
        assert strategy._writer_roles == ["w1", "w2"]
        assert strategy._resolution == "merge"

    def test_unknown_strategy_raises(self):
        with pytest.raises(ValueError, match="Unknown writing strategy"):
            WritingStrategy.from_config({"writing": {"strategy": "magic"}})


# ── SingleWriterStrategy tests ───────────────────────────────────────────────


class TestSingleWriter:
    async def test_writes_all_sections(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        strategy = SingleWriterStrategy({})
        state = await strategy.execute(
            state=state,
            tracker=tracker,
            router=router,
            prompts_dir=prompts_dir,
        )

        # All 3 sections should be written
        assert "s0_intro" in state.sections
        assert "s1_body" in state.sections
        assert "s2_conclusion" in state.sections

    async def test_assigns_section_writer_role(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        strategy = SingleWriterStrategy({})
        state = await strategy.execute(
            state=state,
            tracker=tracker,
            router=router,
            prompts_dir=prompts_dir,
        )

        for section_id in ["s0_intro", "s1_body", "s2_conclusion"]:
            assert state.section_writer_assignments[section_id] == "section_writer"

    async def test_failed_section_retried_with_fallback_success(self, tmp_path):
        state = _make_state(tmp_path)
        # s1_body fails on the primary writer; fallback succeeds for it.
        router = _mock_router_per_role(
            {
                "section_writer": [
                    "Intro content.",
                    RuntimeError("provider overloaded"),
                    "Conclusion content.",
                ],
                "section_writer_fallback": ["Fallback body content."],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        strategy = SingleWriterStrategy({})
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert state.sections["s1_body"] == "Fallback body content."
        assert state.section_writer_assignments["s1_body"] == "section_writer_fallback"
        assert state.section_writer_assignments["s0_intro"] == "section_writer"

    async def test_failed_section_fallback_also_fails(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router_per_role(
            {
                "section_writer": [
                    "Intro content.",
                    RuntimeError("provider overloaded"),
                    "Conclusion content.",
                ],
                "section_writer_fallback": [RuntimeError("fallback also down")],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        strategy = SingleWriterStrategy({})
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert "s1_body" not in state.sections
        assert "s1_body" not in state.section_writer_assignments

    async def test_failed_section_no_fallback_configured(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router_per_role(
            {
                "section_writer": [
                    "Intro content.",
                    RuntimeError("provider overloaded"),
                    "Conclusion content.",
                ],
            },
            has_role=False,
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        strategy = SingleWriterStrategy({})
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert "s1_body" not in state.sections
        assert state.sections["s0_intro"] == "Intro content."


# ── RoundRobinStrategy tests ────────────────────────────────────────────────


class TestRoundRobin:
    async def test_assigns_writers_cyclically(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        config = {
            "writing": {
                "strategy": "round_robin",
                "round_robin": {"writers": ["writer_a", "writer_b"]},
            }
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state,
            tracker=tracker,
            router=router,
            prompts_dir=prompts_dir,
        )

        # 3 sections, 2 writers → a, b, a
        assert state.section_writer_assignments["s0_intro"] == "writer_a"
        assert state.section_writer_assignments["s1_body"] == "writer_b"
        assert state.section_writer_assignments["s2_conclusion"] == "writer_a"

    async def test_single_writer_round_robin(self, tmp_path):
        """With only one writer, behaves like single strategy."""
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        config = {
            "writing": {
                "strategy": "round_robin",
                "round_robin": {"writers": ["section_writer"]},
            }
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state,
            tracker=tracker,
            router=router,
            prompts_dir=prompts_dir,
        )

        for section_id in state.sections:
            assert state.section_writer_assignments[section_id] == "section_writer"

    async def test_failed_section_retried_with_next_writer_success(self, tmp_path):
        state = _make_state(tmp_path)
        # 3 sections, 2 writers -> s0=writer_a, s1=writer_b, s2=writer_a.
        # writer_b fails for s1; retry falls to writer_a (next in cycle).
        router = _mock_router_per_role(
            {
                "writer_a": ["Intro (a).", "Conclusion (a).", "Retried body (a)."],
                "writer_b": [RuntimeError("writer_b down")],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "round_robin",
                "round_robin": {"writers": ["writer_a", "writer_b"]},
            }
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert state.sections["s1_body"] == "Retried body (a)."
        assert state.section_writer_assignments["s1_body"] == "writer_a"

    async def test_failed_section_retry_also_fails(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router_per_role(
            {
                "writer_a": ["Intro (a).", "Conclusion (a).", RuntimeError("retry also down")],
                "writer_b": [RuntimeError("writer_b down")],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "round_robin",
                "round_robin": {"writers": ["writer_a", "writer_b"]},
            }
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert "s1_body" not in state.sections

    async def test_single_writer_no_alternative_available(self, tmp_path):
        """One writer, no fallback role configured -> failed section is
        logged as unrecoverable and skipped, no retry attempted."""
        state = _make_state(tmp_path)
        router = _mock_router_per_role(
            {
                "section_writer": [
                    "Intro.",
                    RuntimeError("down"),
                    "Conclusion.",
                ],
            },
            has_role=False,
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {"strategy": "round_robin", "round_robin": {"writers": ["section_writer"]}}
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert "s1_body" not in state.sections

    async def test_single_writer_falls_back_to_fallback_role(self, tmp_path):
        """One writer, but a section_writer_fallback role IS configured ->
        used for the retry even though it's not in the round-robin cycle."""
        state = _make_state(tmp_path)
        router = _mock_router_per_role(
            {
                "section_writer": ["Intro.", RuntimeError("down"), "Conclusion."],
                "section_writer_fallback": ["Fallback body."],
            },
            has_role=True,
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {"strategy": "round_robin", "round_robin": {"writers": ["section_writer"]}}
        }
        strategy = RoundRobinStrategy(config)
        state = await strategy.execute(
            state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
        )

        assert state.sections["s1_body"] == "Fallback body."
        assert state.section_writer_assignments["s1_body"] == "section_writer_fallback"


# ── CompetitiveStrategy tests ────────────────────────────────────────────────


class TestCompetitive:
    async def test_judge_mode_collects_drafts(self, tmp_path):
        """Competitive mode should collect drafts from all writers."""
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        # Mock the judge to return a winner
        judge_result = {
            "rankings": [
                {"writer_role": "writer_a", "score": 8.5},
                {"writer_role": "writer_b", "score": 7.0},
            ],
            "winner": "writer_a",
        }

        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {
                    "writers": ["writer_a", "writer_b"],
                    "resolution": "judge",
                },
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(return_value=judge_result)
            MockJudge.return_value = mock_judge_instance

            state = await strategy.execute(
                state=state,
                tracker=tracker,
                router=router,
                prompts_dir=prompts_dir,
            )

        # All sections should have content
        assert len(state.sections) == 3

    async def test_failed_and_empty_drafts_are_skipped(self, tmp_path):
        """A writer that raises, or returns an empty string, contributes no
        draft for that section. A section left with only one surviving
        draft is used directly, without invoking the judge."""
        state = _make_state(tmp_path)
        # s0: both writers succeed -> 2 drafts, judge resolves.
        # s1: writer_a fails -> only writer_b's draft survives, used directly.
        # s2: writer_b returns empty -> only writer_a's draft survives, used directly.
        router = _mock_router_per_role(
            {
                "writer_a": ["A for s0.", RuntimeError("writer_a down"), "A for s2."],
                "writer_b": ["B for s0.", "B for s1.", ""],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "judge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(
                return_value={
                    "rankings": [
                        {"writer_role": "writer_a", "score": 8.0},
                        {"writer_role": "writer_b", "score": 6.0},
                    ],
                    "winner": "writer_a",
                }
            )
            MockJudge.return_value = mock_judge_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )
            # Judge is only invoked once — for s0, the only section with 2 drafts.
            assert mock_judge_instance.judge.await_count == 1

        assert state.sections["s0_intro"] == "A for s0."
        assert state.sections["s1_body"] == "B for s1."
        assert state.section_writer_assignments["s1_body"] == "writer_b"
        assert state.sections["s2_conclusion"] == "A for s2."
        assert state.section_writer_assignments["s2_conclusion"] == "writer_a"

    async def test_judge_failure_falls_back_to_first_draft(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "judge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(side_effect=RuntimeError("judge overloaded"))
            MockJudge.return_value = mock_judge_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )

        # Falls back to the first draft collected for each section.
        for section_id in ["s0_intro", "s1_body", "s2_conclusion"]:
            assert state.sections[section_id] == "Generated content here."
            assert state.section_writer_assignments[section_id] == "writer_a"

    async def test_judge_winner_not_found_falls_back_to_first_draft(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "judge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(
                return_value={"rankings": [], "winner": "writer_nonexistent"}
            )
            MockJudge.return_value = mock_judge_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )

        for section_id in ["s0_intro", "s1_body", "s2_conclusion"]:
            assert state.section_writer_assignments[section_id] == "writer_a"

    async def test_judge_model_lookup_failure_still_resolves(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()

        # "draft_judge" is never used for SectionWriterAgent construction, so
        # failing only that role isolates the guarded lookup at the top of
        # the judge-resolution branch without breaking writer construction.
        def _get_model(role: str) -> str:
            if role == "draft_judge":
                raise RuntimeError("no model")
            return "test-model"

        router.get_model = MagicMock(side_effect=_get_model)
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "judge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(
                return_value={
                    "rankings": [{"writer_role": "writer_a", "score": 9.0}],
                    "winner": "writer_a",
                }
            )
            MockJudge.return_value = mock_judge_instance
            # Should not raise even though every get_model() call fails.
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )

        assert len(state.sections) == 3

    async def test_judge_report_includes_strengths_and_weaknesses(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "judge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_judge.DraftJudgeAgent") as MockJudge:
            mock_judge_instance = MagicMock()
            mock_judge_instance.judge = AsyncMock(
                return_value={
                    "rankings": [
                        {
                            "writer_role": "writer_a",
                            "score": 9.0,
                            "strengths": "Great flow",
                            "weaknesses": "A bit long",
                        },
                        {"writer_role": "writer_b", "score": 6.0},
                    ],
                    "winner": "writer_a",
                }
            )
            MockJudge.return_value = mock_judge_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )

        report = (
            Path(state.project_path) / "drafts" / "competitive" / "s0_intro_judge_report.md"
        ).read_text()
        assert "Great flow" in report
        assert "A bit long" in report

    async def test_merge_mode(self, tmp_path):
        """Competitive merge mode should invoke the merger."""
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")

        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {
                    "writers": ["writer_a", "writer_b"],
                    "resolution": "merge",
                },
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_merger.DraftMergerAgent") as MockMerger:
            mock_merger_instance = MagicMock()
            mock_merger_instance.merge = AsyncMock(return_value="Merged section content.")
            MockMerger.return_value = mock_merger_instance

            state = await strategy.execute(
                state=state,
                tracker=tracker,
                router=router,
                prompts_dir=prompts_dir,
            )

        # All sections should have content
        assert len(state.sections) == 3

    async def test_merge_only_one_draft_uses_directly(self, tmp_path):
        state = _make_state(tmp_path)
        # writer_b fails for every section -> only writer_a's draft survives,
        # so merge is never invoked at all.
        router = _mock_router_per_role(
            {
                "writer_a": ["A for s0.", "A for s1.", "A for s2."],
                "writer_b": [
                    RuntimeError("down"),
                    RuntimeError("down"),
                    RuntimeError("down"),
                ],
            }
        )
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "merge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_merger.DraftMergerAgent") as MockMerger:
            mock_merger_instance = MagicMock()
            mock_merger_instance.merge = AsyncMock()
            MockMerger.return_value = mock_merger_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )
            mock_merger_instance.merge.assert_not_awaited()

        assert state.sections["s0_intro"] == "A for s0."
        assert state.section_writer_assignments["s0_intro"] == "writer_a"

    async def test_merge_failure_falls_back_to_first_draft(self, tmp_path):
        state = _make_state(tmp_path)
        router = _mock_router()
        tracker = _mock_tracker()
        prompts_dir = str(Path(__file__).resolve().parents[3] / "config" / "prompts")
        config = {
            "writing": {
                "strategy": "competitive",
                "competitive": {"writers": ["writer_a", "writer_b"], "resolution": "merge"},
            }
        }
        strategy = CompetitiveStrategy(config)

        with patch("arti_core.agents.draft_merger.DraftMergerAgent") as MockMerger:
            mock_merger_instance = MagicMock()
            mock_merger_instance.merge = AsyncMock(side_effect=RuntimeError("merger overloaded"))
            MockMerger.return_value = mock_merger_instance
            state = await strategy.execute(
                state=state, tracker=tracker, router=router, prompts_dir=prompts_dir
            )

        for section_id in ["s0_intro", "s1_body", "s2_conclusion"]:
            assert state.sections[section_id] == "Generated content here."
            assert state.section_writer_assignments[section_id] == "writer_a"

    def test_competitive_defaults(self):
        """CompetitiveStrategy with minimal config uses defaults."""
        strategy = CompetitiveStrategy({"writing": {"competitive": {}}})
        assert strategy._resolution == "judge"
        assert strategy._writer_roles == ["section_writer"]
        assert strategy._judge_role == "draft_judge"
        assert strategy._merger_role == "draft_merger"


# ── SectionDraft model tests ────────────────────────────────────────────────


class TestSectionDraft:
    def test_draft_model(self):
        draft = SectionDraft(writer_role="writer_1", content="Hello world")
        assert draft.score is None
        draft.score = 8.5
        assert draft.score == 8.5

    def test_state_section_drafts_default(self, tmp_path):
        state = PipelineState(topic="T", preferences={}, project_path=str(tmp_path))
        assert state.section_drafts == {}
        assert state.section_writer_assignments == {}

    def test_state_serialization_roundtrip(self, tmp_path):
        """State with section_drafts should serialize and deserialize."""
        project_path = str(tmp_path / "proj")
        Path(project_path).mkdir()
        state = PipelineState(
            topic="T",
            preferences={},
            project_path=project_path,
            section_drafts={
                "s0": [
                    SectionDraft(writer_role="w1", content="draft 1", score=8.0),
                    SectionDraft(writer_role="w2", content="draft 2"),
                ]
            },
            section_writer_assignments={"s0": "w1"},
        )
        state.save_to(project_path)
        loaded = PipelineState.load_from(project_path)
        assert len(loaded.section_drafts["s0"]) == 2
        assert loaded.section_drafts["s0"][0].score == 8.0
        assert loaded.section_writer_assignments["s0"] == "w1"
