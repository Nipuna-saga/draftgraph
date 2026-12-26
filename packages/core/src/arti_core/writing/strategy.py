from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.agents.section_writer import SectionWriterAgent
from arti_core.jobs.models import StageType
from arti_core.state import SectionDraft

if TYPE_CHECKING:
    from arti_core.jobs.stage_tracker import StageTracker
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState, SectionPlan

logger = logging.getLogger(__name__)


class WritingStrategy(ABC):
    """Abstract base for section-writing strategies."""

    @abstractmethod
    async def execute(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        log_fn=None,
        agent_start_fn=None,
    ) -> PipelineState:
        """Run the writing phase, populating state.sections."""
        ...

    @staticmethod
    def from_config(config: dict) -> WritingStrategy:
        """Factory: read writing.strategy from config, return the right impl."""
        writing_cfg = config.get("writing", {})
        strategy_name = writing_cfg.get("strategy", "single")

        if strategy_name == "single":
            return SingleWriterStrategy(config)
        elif strategy_name == "round_robin":
            return RoundRobinStrategy(config)
        elif strategy_name == "competitive":
            return CompetitiveStrategy(config)
        else:
            raise ValueError(f"Unknown writing strategy: {strategy_name}")


# ---------------------------------------------------------------------------
# Single writer (current default behavior)
# ---------------------------------------------------------------------------


class SingleWriterStrategy(WritingStrategy):
    """One writer per section, with optional fallback on failure."""

    def __init__(self, config: dict):
        self._config = config

    async def execute(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        log_fn=None,
        agent_start_fn=None,
    ) -> PipelineState:
        assert state.plan is not None
        _log = log_fn or (lambda msg: None)
        _start = agent_start_fn or (lambda role, label=None: None)

        writer_tasks = []
        for section_plan in state.plan.sections:
            _start("section_writer", label=f"Write: {section_plan.title} [parallel]")
            agent = SectionWriterAgent(
                role="section_writer",
                router=router,
                prompts_dir=prompts_dir,
                section_plan=section_plan,
                merged_research=state.merged_research,
                voice_guide=state.plan.voice_guide,
            )
            writer_tasks.append(
                {
                    "type": StageType.WRITING,
                    "label": f"Write: {section_plan.title}",
                    "agent_role": "section_writer",
                    "coro": agent.run(state),
                    "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
                }
            )

        results = await tracker.track_parallel(writer_tasks)

        # Log results and collect failures
        failed_sections: list[SectionPlan] = []
        for i, section_plan in enumerate(state.plan.sections):
            if isinstance(results[i], Exception):
                _log(
                    f"  [yellow]\u26a0 {section_plan.title}: failed "
                    f"({results[i].__class__.__name__}) \u2014 will retry with fallback[/yellow]"
                )
                failed_sections.append(section_plan)
            else:
                state.section_writer_assignments[section_plan.id] = "section_writer"
                _log(f"  [green]\u2713[/green] {section_plan.title}: done")

        # Retry with fallback
        if failed_sections and router.has_role("section_writer_fallback"):
            fallback_model = router.get_model("section_writer_fallback")
            _log(
                f"\n  [cyan]Retrying {len(failed_sections)} section(s) "
                f"with fallback writer ({fallback_model})...[/cyan]"
            )
            fallback_tasks = []
            for section_plan in failed_sections:
                _start(
                    "section_writer_fallback",
                    label=f"Fallback Write: {section_plan.title}",
                )
                agent = SectionWriterAgent(
                    role="section_writer_fallback",
                    router=router,
                    prompts_dir=prompts_dir,
                    section_plan=section_plan,
                    merged_research=state.merged_research,
                    voice_guide=state.plan.voice_guide,
                )
                fallback_tasks.append(
                    {
                        "type": StageType.WRITING,
                        "label": f"Fallback Write: {section_plan.title}",
                        "agent_role": "section_writer_fallback",
                        "coro": agent.run(state),
                        "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
                    }
                )
            fallback_results = await tracker.track_parallel(fallback_tasks)
            for section_plan, result in zip(failed_sections, fallback_results):
                if isinstance(result, Exception):
                    _log(
                        f"  [red]\u2717 {section_plan.title}: fallback also failed \u2014 {result}[/red]"
                    )
                else:
                    state.section_writer_assignments[section_plan.id] = "section_writer_fallback"
                    _log(f"  [green]\u2713[/green] {section_plan.title}: done (fallback)")
        elif failed_sections:
            for sp in failed_sections:
                _log(f"  [red]\u2717 {sp.title}: failed, no fallback configured[/red]")

        return state


# ---------------------------------------------------------------------------
# Round-robin: cycle writers across sections
# ---------------------------------------------------------------------------


class RoundRobinStrategy(WritingStrategy):
    """Distribute sections across multiple writer models in round-robin order."""

    def __init__(self, config: dict):
        self._config = config
        writing_cfg = config.get("writing", {})
        rr_cfg = writing_cfg.get("round_robin", {})
        self._writer_roles: list[str] = rr_cfg.get("writers", ["section_writer"])

    async def execute(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        log_fn=None,
        agent_start_fn=None,
    ) -> PipelineState:
        assert state.plan is not None
        _log = log_fn or (lambda msg: None)
        _start = agent_start_fn or (lambda role, label=None: None)

        n_writers = len(self._writer_roles)
        writer_tasks = []

        for i, section_plan in enumerate(state.plan.sections):
            role = self._writer_roles[i % n_writers]
            state.section_writer_assignments[section_plan.id] = role

            try:
                model = router.get_model(role)
            except Exception:
                model = role
            _start(role, label=f"Write: {section_plan.title} [{role}]")
            _log(f"  [dim]  assigned to {role} ({model})[/dim]")

            agent = SectionWriterAgent(
                role=role,
                router=router,
                prompts_dir=prompts_dir,
                section_plan=section_plan,
                merged_research=state.merged_research,
                voice_guide=state.plan.voice_guide,
            )
            writer_tasks.append(
                {
                    "type": StageType.WRITING,
                    "label": f"Write: {section_plan.title} ({role})",
                    "agent_role": role,
                    "coro": agent.run(state),
                    "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
                }
            )

        results = await tracker.track_parallel(writer_tasks)

        failed_sections: list[SectionPlan] = []
        for i, section_plan in enumerate(state.plan.sections):
            if isinstance(results[i], Exception):
                _log(
                    f"  [yellow]\u26a0 {section_plan.title}: failed "
                    f"({results[i].__class__.__name__})[/yellow]"
                )
                failed_sections.append(section_plan)
            else:
                _log(f"  [green]\u2713[/green] {section_plan.title}: done")

        # On failure, try the next writer in the cycle as fallback
        if failed_sections:
            _log(
                f"\n  [cyan]Retrying {len(failed_sections)} failed section(s) with next writer...[/cyan]"
            )
            retry_tasks = []
            for section_plan in failed_sections:
                original_role = state.section_writer_assignments[section_plan.id]
                original_idx = self._writer_roles.index(original_role)
                fallback_role = self._writer_roles[(original_idx + 1) % n_writers]

                # Skip if only one writer available
                if fallback_role == original_role and router.has_role("section_writer_fallback"):
                    fallback_role = "section_writer_fallback"
                elif fallback_role == original_role:
                    _log(f"  [red]\u2717 {section_plan.title}: no alternative writer[/red]")
                    continue

                state.section_writer_assignments[section_plan.id] = fallback_role
                agent = SectionWriterAgent(
                    role=fallback_role,
                    router=router,
                    prompts_dir=prompts_dir,
                    section_plan=section_plan,
                    merged_research=state.merged_research,
                    voice_guide=state.plan.voice_guide,
                )
                retry_tasks.append(
                    {
                        "type": StageType.WRITING,
                        "label": f"Retry Write: {section_plan.title} ({fallback_role})",
                        "agent_role": fallback_role,
                        "coro": agent.run(state),
                        "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
                    }
                )

            if retry_tasks:
                retry_results = await tracker.track_parallel(retry_tasks)
                for section_plan, result in zip(failed_sections, retry_results):
                    if isinstance(result, Exception):
                        _log(f"  [red]\u2717 {section_plan.title}: retry also failed[/red]")
                    else:
                        _log(f"  [green]\u2713[/green] {section_plan.title}: done (retry)")

        return state


# ---------------------------------------------------------------------------
# Competitive: multiple writers per section, then judge or merge
# ---------------------------------------------------------------------------


class CompetitiveStrategy(WritingStrategy):
    """Multiple writers write each section; resolve via judge or merge."""

    def __init__(self, config: dict):
        self._config = config
        writing_cfg = config.get("writing", {})
        comp_cfg = writing_cfg.get("competitive", {})
        self._writer_roles: list[str] = comp_cfg.get("writers", ["section_writer"])
        self._resolution: str = comp_cfg.get("resolution", "judge")
        self._judge_role: str = comp_cfg.get("judge_role", "draft_judge")
        self._merger_role: str = comp_cfg.get("merger_role", "draft_merger")

    async def execute(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        log_fn=None,
        agent_start_fn=None,
    ) -> PipelineState:
        assert state.plan is not None
        _log = log_fn or (lambda msg: None)
        _start = agent_start_fn or (lambda role, label=None: None)

        n_writers = len(self._writer_roles)
        _log(
            f"  [cyan]Competitive mode: {n_writers} writers per section, "
            f"resolution={self._resolution}[/cyan]"
        )

        # Phase A: All writers write all sections in parallel
        # Use generate() instead of run() so writers don't overwrite each other
        # in state.sections — we collect drafts independently.
        all_tasks = []
        task_map: list[tuple[str, str]] = []  # (section_id, writer_role) per task

        for section_plan in state.plan.sections:
            for role in self._writer_roles:
                try:
                    model = router.get_model(role)
                except Exception:
                    model = role
                _start(role, label=f"Write: {section_plan.title} [{role}]")

                agent = SectionWriterAgent(
                    role=role,
                    router=router,
                    prompts_dir=prompts_dir,
                    section_plan=section_plan,
                    merged_research=state.merged_research,
                    voice_guide=state.plan.voice_guide,
                )
                all_tasks.append(
                    {
                        "type": StageType.WRITING,
                        "label": f"Write: {section_plan.title} ({role})",
                        "agent_role": role,
                        "coro": agent.generate(),
                        "output_path": f"drafts/competitive/{section_plan.id}_{role}.md",
                    }
                )
                task_map.append((section_plan.id, role))

        results = await tracker.track_parallel(all_tasks)

        # Collect drafts per section — each result is a content string
        for (section_id, writer_role), result in zip(task_map, results):
            if isinstance(result, Exception):
                _log(f"  [yellow]\u26a0 {section_id} ({writer_role}): failed[/yellow]")
                continue

            # result is the generated text (str), not a PipelineState
            if not result:
                continue

            draft = SectionDraft(writer_role=writer_role, content=result)
            state.section_drafts.setdefault(section_id, []).append(draft)

            # Write each draft to disk immediately so they're inspectable
            drafts_dir = Path(state.project_path) / "drafts" / "competitive"
            drafts_dir.mkdir(parents=True, exist_ok=True)
            try:
                model = router.get_model(writer_role)
            except Exception:
                model = writer_role
            (drafts_dir / f"{section_id}_{writer_role}.md").write_text(result)

            _log(
                f"  [green]\u2713[/green] {section_id} ({writer_role} / [dim]{model}[/dim]): draft collected"
            )

        # Phase B: Resolve — judge or merge each section
        if self._resolution == "judge":
            try:
                judge_model = router.get_model(self._judge_role)
                _log(f"\n  [cyan]Resolving drafts (judge)[/cyan] [dim]({judge_model})[/dim]")
            except Exception:
                _log("\n  [cyan]Resolving drafts (judge)...[/cyan]")
            await self._resolve_judge(state, tracker, router, prompts_dir, _log)
        else:
            _log(f"\n  [cyan]Resolving drafts ({self._resolution})...[/cyan]")
            await self._resolve_merge(state, tracker, router, prompts_dir, _log)

        return state

    async def _resolve_judge(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        _log,
    ) -> None:
        from arti_core.agents.draft_judge import DraftJudgeAgent

        assert state.plan is not None

        judge_tasks = []
        judge_sections: list[SectionPlan] = []

        for section_plan in state.plan.sections:
            drafts = state.section_drafts.get(section_plan.id, [])
            if len(drafts) < 2:
                # Only one draft — use it directly
                if drafts:
                    state.sections[section_plan.id] = drafts[0].content
                    state.section_writer_assignments[section_plan.id] = drafts[0].writer_role
                    _log(f"  [dim]{section_plan.title}: only 1 draft, using directly[/dim]")
                continue

            judge = DraftJudgeAgent(
                router=router,
                prompts_dir=prompts_dir,
                section_plan=section_plan,
                drafts=drafts,
                voice_guide=state.plan.voice_guide,
            )
            judge_tasks.append(
                {
                    "type": StageType.WRITING,
                    "label": f"Judge: {section_plan.title}",
                    "agent_role": self._judge_role,
                    "coro": judge.judge(),
                    "output_path": f"drafts/competitive/{section_plan.id}_judge_report.md",
                }
            )
            judge_sections.append(section_plan)

        if judge_tasks:
            results = await tracker.track_parallel(judge_tasks)
            for section_plan, result in zip(judge_sections, results):
                if isinstance(result, Exception):
                    _log(f"  [red]\u2717 Judge failed for {section_plan.title}: {result}[/red]")
                    # Fall back to first draft
                    drafts = state.section_drafts.get(section_plan.id, [])
                    if drafts:
                        state.sections[section_plan.id] = drafts[0].content
                        state.section_writer_assignments[section_plan.id] = drafts[0].writer_role
                    continue

                winner_role = result.get("winner", "")
                drafts = state.section_drafts.get(section_plan.id, [])

                # Update scores on drafts and collect rankings with model names
                rankings = result.get("rankings", [])
                for ranking in rankings:
                    for draft in drafts:
                        if draft.writer_role == ranking.get("writer_role"):
                            draft.score = ranking.get("score", 0)
                    # Attach model name to ranking for display/disk
                    try:
                        ranking["model"] = router.get_model(ranking["writer_role"])
                    except Exception:
                        ranking["model"] = ranking["writer_role"]

                # Find winner draft
                winner_draft = next((d for d in drafts if d.writer_role == winner_role), None)
                winner_ranking: dict = next(
                    (r for r in rankings if r.get("writer_role") == winner_role), {}
                )
                winner_model = winner_ranking.get("model", winner_role)
                winner_strengths = winner_ranking.get("strengths", "")

                if winner_draft:
                    state.sections[section_plan.id] = winner_draft.content
                    state.section_writer_assignments[section_plan.id] = winner_role
                    _log(
                        f"  [green]\u2713[/green] {section_plan.title}: "
                        f"winner = {winner_role} ([dim]{winner_model}[/dim], score {winner_draft.score})"
                    )
                    if winner_strengths:
                        _log(f"    [dim]\u2514 {winner_strengths}[/dim]")

                    # Save judge report to disk
                    drafts_dir = Path(state.project_path) / "drafts" / "competitive"
                    drafts_dir.mkdir(parents=True, exist_ok=True)
                    report_lines = [f"# Judge Report: {section_plan.title}\n"]
                    report_lines.append(
                        f"**Winner:** {winner_role} ({winner_model}) — score {winner_draft.score}\n"
                    )
                    if winner_strengths:
                        report_lines.append(f"**Why:** {winner_strengths}\n")
                    report_lines.append("\n## All Rankings\n")
                    for r in sorted(rankings, key=lambda x: x.get("score", 0), reverse=True):
                        report_lines.append(
                            f"### {r['writer_role']} ({r.get('model', '')}) — score {r.get('score', '?')}\n"
                        )
                        if r.get("strengths"):
                            report_lines.append(f"**Strengths:** {r['strengths']}\n")
                        if r.get("weaknesses"):
                            report_lines.append(f"**Weaknesses:** {r['weaknesses']}\n")
                    (drafts_dir / f"{section_plan.id}_judge_report.md").write_text(
                        "".join(report_lines)
                    )
                elif drafts:
                    state.sections[section_plan.id] = drafts[0].content
                    state.section_writer_assignments[section_plan.id] = drafts[0].writer_role
                    _log(
                        f"  [yellow]{section_plan.title}: winner not found, using first draft[/yellow]"
                    )

    async def _resolve_merge(
        self,
        state: PipelineState,
        tracker: StageTracker,
        router: ModelRouter,
        prompts_dir: str,
        _log,
    ) -> None:
        from arti_core.agents.draft_merger import DraftMergerAgent

        assert state.plan is not None

        merge_tasks = []
        merge_sections: list[SectionPlan] = []

        for section_plan in state.plan.sections:
            drafts = state.section_drafts.get(section_plan.id, [])
            if len(drafts) < 2:
                if drafts:
                    state.sections[section_plan.id] = drafts[0].content
                    state.section_writer_assignments[section_plan.id] = drafts[0].writer_role
                    _log(f"  [dim]{section_plan.title}: only 1 draft, using directly[/dim]")
                continue

            merger = DraftMergerAgent(
                router=router,
                prompts_dir=prompts_dir,
                section_plan=section_plan,
                drafts=drafts,
                voice_guide=state.plan.voice_guide,
            )
            merge_tasks.append(
                {
                    "type": StageType.WRITING,
                    "label": f"Merge: {section_plan.title}",
                    "agent_role": self._merger_role,
                    "coro": merger.merge(),
                    "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
                }
            )
            merge_sections.append(section_plan)

        if merge_tasks:
            results = await tracker.track_parallel(merge_tasks)
            for section_plan, result in zip(merge_sections, results):
                if isinstance(result, Exception):
                    _log(f"  [red]\u2717 Merge failed for {section_plan.title}: {result}[/red]")
                    drafts = state.section_drafts.get(section_plan.id, [])
                    if drafts:
                        state.sections[section_plan.id] = drafts[0].content
                        state.section_writer_assignments[section_plan.id] = drafts[0].writer_role
                    continue

                # result is the merged text string
                state.sections[section_plan.id] = result
                state.section_writer_assignments[section_plan.id] = self._merger_role

                # Save merged version
                version = state.current_version
                drafts_dir = Path(state.project_path) / "drafts" / f"v{version}"
                drafts_dir.mkdir(parents=True, exist_ok=True)
                (drafts_dir / f"{section_plan.id}.md").write_text(result)

                _log(
                    f"  [green]\u2713[/green] {section_plan.title}: merged from {len(state.section_drafts.get(section_plan.id, []))} drafts"
                )
