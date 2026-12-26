from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.jobs.models import JobStatus, StageType
from arti_core.jobs.stage_tracker import StageTracker
from arti_core.search.tavily_search import TavilySearch
from arti_core.state import PipelineState, PipelineStatus, SupervisorVerdict
from arti_core.tasks.graph import build_seed_graph
from arti_core.tasks.handlers import HandlerContext, build_handlers
from arti_core.tasks.models import TaskType
from arti_core.tasks.scheduler import Budgets, Scheduler
from arti_core.utils.pricing import calc_cost, calc_image_cost
from arti_core.voting.supervisor_voting import SupervisorVoting

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry
    from arti_core.models.router import ModelRouter
    from arti_core.writing.strategy import WritingStrategy

logger = logging.getLogger(__name__)

# Cap on image plan→approve rounds. Each round is a human pressing "regenerate",
# so this only exists as a backstop against an automated gate looping forever.
_MAX_IMAGE_ROUNDS = 10
# Same idea for angle propose→approve rounds.
_MAX_ANGLE_ROUNDS = 10


@dataclass
class GateCallables:
    """The three human-decision points, injectable per deployment mode.

    Always supplied by the app driving the pipeline — the core never picks a
    UI itself. The CLI passes interactive terminal prompts (arti_cli.
    terminal_gates); the web app passes database-backed callables that park
    the job (scheduler.TaskParked) until the answer arrives via the API.
    """

    query_gate: Callable[[PipelineState], Awaitable[PipelineState]]
    # None signals "ask for different angles" — see handle_angle_gate.
    angle_gate: Callable[[PipelineState], Awaitable[PipelineState | None]]
    image_gate: Callable[[PipelineState], Awaitable[list | None]]


class Orchestrator:
    """Runs the full article generation pipeline.

    Constructor args:
        registry        — JobRegistry for stage tracking
        router          — ModelRouter with all roles configured
        tavily_key      — Tavily API key for search
        prompts_dir     — path to config/prompts/
        max_revision_rounds — cap on supervisor → revision loops (default 3)
        voting_strategy — "average" | "majority" | "unanimous"
        voting_threshold — minimum avg score to approve a section (default 8.0)
        max_concurrent_search — Tavily concurrent requests (default 3)
    """

    def __init__(
        self,
        registry: JobRegistry,
        router: ModelRouter,
        tavily_key: str,
        prompts_dir: str = "config/prompts",
        max_revision_rounds: int = 3,
        voting_strategy: str = "average",
        voting_threshold: float = 8.0,
        max_concurrent_search: int = 3,
        writing_strategy: WritingStrategy | None = None,
        gates: GateCallables | None = None,
        on_checkpoint: Callable[[str, PipelineState], Awaitable[None]] | None = None,
    ):
        self._registry = registry
        # Public and mutable: a caller that needs a reference to this instance
        # inside the callback (the web app's checkpoint hook calls back into
        # current_cost()) can only get one after construction.
        self.on_checkpoint = on_checkpoint
        # Set by a caller (e.g. the web app's budget guard) right before
        # cancelling the run, so the CancelledError branch below can report why
        # rather than the generic "Cancelled".
        self.cancel_reason: str | None = None
        self._gates = gates or GateCallables(
            query_gate=self._query_review,
            angle_gate=self._human_approval,
            image_gate=self._image_approval,
        )
        self._router = router
        self._prompts_dir = prompts_dir
        self._max_revision_rounds = max_revision_rounds
        self._voting = SupervisorVoting(strategy=voting_strategy, threshold=voting_threshold)
        self._search = TavilySearch(api_key=tavily_key, max_concurrent=max_concurrent_search)
        from rich.console import Console

        self._con = Console()
        self._imagen_stats: dict = {"generated": 0, "failed": 0, "model": ""}

        if writing_strategy is None:
            from arti_core.writing.strategy import SingleWriterStrategy

            self._writing_strategy: WritingStrategy = SingleWriterStrategy({})
        else:
            self._writing_strategy = writing_strategy

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    async def run(self, state: PipelineState, job_id: str) -> PipelineState:
        """Run the full pipeline. Handles Ctrl+C by saving state and pausing."""
        tracker = StageTracker(self._registry, job_id, router=self._router)
        await self._registry.update_job_status(job_id, JobStatus.RUNNING)

        try:
            state = await self._run_pipeline(state, tracker, job_id)
            if state.status is PipelineStatus.AWAITING_APPROVAL:
                # Parked at a gate rather than finished — the job listing should
                # say why it stopped, and `resume` continues it.
                await self._registry.update_job_status(job_id, JobStatus.AWAITING_INPUT)
            else:
                await self._registry.update_job_status(job_id, JobStatus.COMPLETED)
        except asyncio.CancelledError:
            state.status = PipelineStatus.ERROR
            state.error = self.cancel_reason or "Cancelled"
            await self._persist(state, job_id)
            await self._registry.update_job_status(job_id, JobStatus.PAUSED)
            raise
        except KeyboardInterrupt:
            state.status = PipelineStatus.ERROR
            state.error = "Paused by user"
            await self._persist(state, job_id)
            await self._registry.update_job_status(job_id, JobStatus.PAUSED)
        except Exception as exc:
            state.status = PipelineStatus.ERROR
            state.error = str(exc)
            await self._persist(state, job_id)
            await self._registry.update_job_status(job_id, JobStatus.FAILED, error=str(exc))
            raise

        return state

    async def resume(self, state: PipelineState, job_id: str) -> PipelineState:
        """Resume a paused or partially-completed job from its checkpoint."""
        tracker = StageTracker(self._registry, job_id, router=self._router)
        resume_from = await tracker.get_resume_point()

        # Patch: if checkpoint shows we're past query review, skip it
        if resume_from is None or resume_from == StageType.EXPORT:
            # Nothing to do
            return state

        return await self.run(state, job_id)

    # ------------------------------------------------------------------
    # Pipeline phases
    # ------------------------------------------------------------------

    async def _run_pipeline(
        self, state: PipelineState, tracker: StageTracker, job_id: str
    ) -> PipelineState:
        """Build the task graph and drive it with the scheduler.

        The graph reproduces the 8-phase pipeline; phases already completed
        per the state's checkpoint guards are seeded as COMPLETED. The
        review→revision loop enters the graph via task emission (bounded by
        max_revision_rounds in the handler, with scheduler budgets as backstop).
        """
        researcher_configs = self._get_researcher_configs()
        researchers = []
        for role, provider_name in researcher_configs:
            try:
                model = self._router.get_model(role)
            except Exception:
                model = role
            researchers.append((role, provider_name, model))

        ctx = HandlerContext(
            registry=self._registry,
            router=self._router,
            tracker=tracker,
            search=self._search,
            voting=self._voting,
            writing_strategy=self._writing_strategy,
            prompts_dir=self._prompts_dir,
            job_id=job_id,
            max_revision_rounds=self._max_revision_rounds,
            query_gate=self._gates.query_gate,
            angle_gate=self._gates.angle_gate,
            image_gate=self._gates.image_gate,
            log=self._log,
            banner=self._phase_banner,
            agent_start=self._agent_start,
            agent_done=self._agent_done,
            assemble_draft=self._assemble_draft,
            write_article_with_images=self._write_article_with_images,
            log_voting_breakdown=self._log_voting_breakdown,
            researcher_configs=researcher_configs,
            supervisor_configs=self._get_supervisor_configs(),
            imagen_stats=self._imagen_stats,
        )

        scheduler = Scheduler(
            handlers=build_handlers(),
            ctx=ctx,
            budgets=Budgets(
                max_tasks_per_type={
                    TaskType.REVIEW_ROUND.value: self._max_revision_rounds + 1,
                    TaskType.REVISE_SECTIONS.value: self._max_revision_rounds,
                    # Image/angle "regenerate" each re-emit a plan/propose+gate
                    # pair, so cap them the same way the revision loop is
                    # capped. Generous because each round is a deliberate
                    # human decision, not automatic retrying.
                    TaskType.PLAN_IMAGES.value: _MAX_IMAGE_ROUNDS,
                    TaskType.IMAGE_GATE.value: _MAX_IMAGE_ROUNDS,
                    TaskType.PROPOSE_ANGLES.value: _MAX_ANGLE_ROUNDS,
                    TaskType.ANGLE_GATE.value: _MAX_ANGLE_ROUNDS,
                }
            ),
            checkpoint=self._checkpoint_factory(job_id),
            log=self._log,
        )

        seed = build_seed_graph(state, researchers)
        state = await scheduler.run(state, seed)

        state.tasks = scheduler.tasks

        if scheduler.parked:
            # A handler stopped the graph awaiting external input (a human gate in
            # web mode). The job isn't finished and isn't failed — it's waiting,
            # and `resume` picks it up once the input arrives.
            state.status = PipelineStatus.AWAITING_APPROVAL
            await self._persist(state, job_id)
            self._save_session_usage(state)
            self._log("[cyan]Job parked — awaiting input.[/cyan]")
            return state

        state.status = PipelineStatus.COMPLETE
        await self._persist(state, job_id)

        self._save_session_usage(state)
        self._print_usage_summary(state)
        return state

    def _checkpoint_factory(self, job_id: str):
        async def _checkpoint(state: PipelineState, tasks: list) -> None:
            state.tasks = tasks
            await self._persist(state, job_id)

        return _checkpoint

    async def _persist(self, state: PipelineState, job_id: str) -> None:
        """Checkpoint the pipeline state.

        The database is authoritative — it is what `resume` reads and what the
        web tier can see without shared disk. `state.json` is still written next
        to the job's other artifacts so a project folder stays inspectable on its
        own (and the publish pipeline reads `preferences` from it), but nothing
        reads it back as the source of truth.
        """
        await self._registry.save_state(job_id, state.model_dump(mode="json"))
        state.save_to(state.project_path)
        if self.on_checkpoint is not None:
            await self.on_checkpoint(job_id, state)

    def current_cost(self) -> float:
        """Spend so far this session, computed from live provider counters —
        available mid-run, unlike usage.json which is only written at the end.
        Used by the web app's budget guard to check after every checkpoint."""
        cost = sum(
            self._calc_cost(r["model"], r["input"], r["output"]) for r in self._router.get_usage()
        )
        cost += calc_image_cost(self._imagen_stats["model"], self._imagen_stats["generated"])
        return cost

    def current_tokens(self) -> tuple[int, int]:
        """(input, output) totals so far this session, from the same live
        counters as current_cost()."""
        rows = self._router.get_usage()
        return sum(r["input"] for r in rows), sum(r["output"] for r in rows)

    # ------------------------------------------------------------------

    async def _phase_query_review(
        self, state: PipelineState, tracker: StageTracker, job_id: str
    ) -> PipelineState:
        """Human gate: display generated queries and allow edits before searching."""
        await self._registry.update_job_status(job_id, JobStatus.AWAITING_INPUT)
        async with tracker.track(StageType.QUERY_REVIEW, "Query Review (Human)"):
            state = await self._query_review(state)
            state.queries_approved = True
        await self._registry.update_job_status(job_id, JobStatus.RUNNING)
        return state

    # ------------------------------------------------------------------
    # Human interaction gates — fallbacks when no `gates` were passed.
    # The core has no UI of its own (the CLI and web app each inject one),
    # so these only fail loudly; tests override them in a subclass.
    # ------------------------------------------------------------------

    @staticmethod
    def _no_gate(name: str) -> RuntimeError:
        return RuntimeError(
            f"No {name} gate wired: construct Orchestrator with gates=GateCallables(...) "
            "(the CLI uses arti_cli.terminal_gates(), the web app its DatabaseGates)"
        )

    async def _query_review(self, state: PipelineState) -> PipelineState:
        raise self._no_gate("query-review")

    async def _human_approval(self, state: PipelineState) -> PipelineState | None:
        raise self._no_gate("angle")

    async def _image_approval(self, state: PipelineState) -> list | None:
        raise self._no_gate("image")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _write_article_with_images(self, state: PipelineState) -> str | None:
        """Replace <!-- IMAGE:id --> placeholder tags with actual image markdown
        and write final/article_with_images.md. The original article.md is untouched.

        The image planner creates article_with_placeholders — the full article
        with <!-- IMAGE:id --> tags at planned positions. This method simply
        replaces each tag with the real image markdown.

        Returns the written markdown (the caller mirrors it into the DB via
        JobRegistry.save_final_article), or None if there was nothing to write.
        """
        import re

        # Map prompt_id → (ImagePrompt, GeneratedImage)
        gen_map: dict = {}
        for gen in state.generated_images:
            prompt = next((p for p in state.image_prompts if p.id == gen.prompt_id), None)
            if prompt:
                gen_map[gen.prompt_id] = (prompt, gen)

        if not gen_map:
            return None

        # Use the placeholder draft if available, fall back to final article
        article = state.article_with_placeholders or state.final_article

        # Replace each <!-- IMAGE:id --> with actual image markdown
        for prompt_id, (prompt, gen) in gen_map.items():
            tag = f"<!-- IMAGE:{prompt_id} -->"
            img_md = f"\n\n![{prompt.title}](../images/{gen.file_name})\n"
            article = article.replace(tag, img_md)

        # Clean up any leftover placeholder tags (e.g. images skipped during approval)
        article = re.sub(r"<!-- IMAGE:[^>]+ -->", "", article)

        final_dir = Path(state.project_path) / "final"
        final_dir.mkdir(parents=True, exist_ok=True)
        (final_dir / "article_with_images.md").write_text(article)
        return article

    def _log_voting_breakdown(
        self,
        state: PipelineState,
        voting_result: dict,
    ) -> None:
        """Print a per-section score table and per-supervisor feedback for failed sections."""
        from rich.table import Table

        if not state.plan or not state.supervisor_verdicts:
            return

        # Build lookup: section_id → supervisor_id → verdict
        by_section: dict[str, dict[str, SupervisorVerdict]] = {}
        for verdict in state.supervisor_verdicts:
            by_section.setdefault(verdict.section_id, {})[verdict.supervisor_id] = verdict

        # Ordered list of supervisor IDs (preserving first-seen order)
        sup_ids: list[str] = list(dict.fromkeys(v.supervisor_id for v in state.supervisor_verdicts))

        table = Table(
            show_header=True,
            header_style="bold magenta",
            show_lines=False,
            pad_edge=False,
        )
        table.add_column("Section", min_width=26, no_wrap=True)
        for sid in sup_ids:
            table.add_column(sid, justify="center", width=max(len(sid) + 2, 8))
        table.add_column("Avg", justify="center", width=6)
        table.add_column("", width=9)  # status badge

        for section_plan in state.plan.sections:
            sec_id = section_plan.id
            sr = voting_result["section_results"].get(sec_id, {})
            approved = sr.get("approved", True)
            avg = sr.get("avg_score", 0.0)

            score_cells: list[str] = []
            for sid in sup_ids:
                v = by_section.get(sec_id, {}).get(sid)
                if v is None:
                    score_cells.append("[dim]-[/dim]")
                else:
                    color = "green" if v.score >= self._voting.threshold else "red"
                    icon = "✓" if v.verdict == "approve" else "✗"
                    score_cells.append(f"[{color}]{icon} {v.score:.1f}[/{color}]")

            avg_color = "green" if approved else "red"
            status = "[green]pass[/green]" if approved else "[bold red]revise[/bold red]"
            title = section_plan.title
            short = title[:25] + "…" if len(title) > 25 else title

            table.add_row(short, *score_cells, f"[{avg_color}]{avg:.1f}[/{avg_color}]", status)

        self._con.print()
        self._con.print(table)
        self._con.print()

        # Show per-supervisor feedback for sections that need revision
        sections_to_revise = voting_result.get("sections_to_revise", [])
        for section_plan in state.plan.sections:
            if section_plan.id not in sections_to_revise:
                continue
            flagging = [
                v
                for v in state.supervisor_verdicts
                if v.section_id == section_plan.id and v.verdict == "revise"
            ]
            for v in flagging:
                self._log(
                    f"    [red]✗ {v.supervisor_id} [{v.score:.1f}]:[/red] "
                    f"[dim]{v.feedback[:180]}{'…' if len(v.feedback) > 180 else ''}[/dim]"
                )

    def _get_researcher_configs(self) -> list[tuple[str, str]]:
        """Return list of (role, provider_name) for researcher agents.
        provider_name is read from the router so it always matches the config."""
        configs = []
        for role in ["researcher_1", "researcher_2", "researcher_3"]:
            try:
                self._router.get_provider(role)
                provider_name = self._router._assignments[role]["provider"]
                configs.append((role, provider_name))
            except (KeyError, ValueError):
                pass
        return configs or [("researcher_1", "anthropic")]

    def _get_supervisor_configs(self) -> list[tuple[str, str]]:
        """Return list of (role, supervisor_id) for supervisor agents.
        supervisor_id is derived from the actual provider name in the router."""
        configs = []
        for role in ["supervisor_1", "supervisor_2", "supervisor_3"]:
            try:
                self._router.get_provider(role)
                # Use provider name from config as the display id
                supervisor_id = self._router._assignments[role]["provider"]
                configs.append((role, supervisor_id))
            except (KeyError, ValueError):
                pass
        return configs or [("supervisor_1", "anthropic")]

    @staticmethod
    def _assemble_draft(state: PipelineState) -> str:
        """Stitch sections in plan order with section markers."""
        if state.plan is None:
            return ""
        parts = []
        for section_plan in state.plan.sections:
            content = state.sections.get(section_plan.id, "")
            parts.append(f"<!-- section:{section_plan.id} -->\n{content}")
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # Logging helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ts() -> str:
        from datetime import datetime

        return datetime.now().strftime("%H:%M:%S")

    def _log(self, msg: str) -> None:
        self._con.print(f"[dim]{self._ts()}[/dim] {msg}")

    def _phase_banner(self, name: str) -> None:
        self._con.rule(f"[bold cyan]{name}[/bold cyan] [dim]{self._ts()}[/dim]")

    def _agent_start(self, role: str, label: str | None = None) -> None:
        display = label or role
        try:
            model = self._router.get_model(role)
            self._con.print(
                f"[dim]{self._ts()}[/dim]   [dim]→[/dim] [bold]{display}[/bold] [dim]({model})[/dim]"
            )
        except Exception:
            self._con.print(f"  [dim]→[/dim] [bold]{display}[/bold]")

    def _agent_done(
        self,
        role: str,
        count: int | None = None,
        unit: str = "tokens",
        tokens: int | None = ...,  # type: ignore[assignment]
    ) -> None:
        """Print a completion line. Pass tokens=None to suppress token display."""
        parts = [f"  [green]✓[/green] [bold]{role}[/bold]"]
        if count is not None and unit != "tokens":
            parts.append(f"[dim]{count} {unit}[/dim]")
        if tokens is ...:
            # auto-read from provider
            try:
                provider = self._router.get_provider(role)
                u = provider.usage
                if u["calls"] > 0:
                    parts.append(f"[dim]{u['input']:,}↑ {u['output']:,}↓ tokens[/dim]")
            except Exception:
                logger.debug("No usage stats available for role %s", role)
        elif tokens is not None:
            parts.append(f"[dim]{tokens:,} tokens[/dim]")
        self._con.print("  ".join(parts))

    def _calc_cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        return calc_cost(model, input_tokens, output_tokens)

    def _save_session_usage(self, state: PipelineState) -> None:
        """Append this session's token + image usage to projects/<job>/usage.json."""
        import json
        from datetime import datetime

        session: dict = {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "providers": [
                {
                    "provider": r["provider"],
                    "model": r["model"],
                    "calls": r["calls"],
                    "input": r["input"],
                    "output": r["output"],
                    "total": r["total"],
                    "cost": round(self._calc_cost(r["model"], r["input"], r["output"]), 6),
                }
                for r in self._router.get_usage()
            ],
            "images": {
                "model": self._imagen_stats["model"],
                "generated": self._imagen_stats["generated"],
                "failed": self._imagen_stats["failed"],
                "cost": round(
                    calc_image_cost(self._imagen_stats["model"], self._imagen_stats["generated"]),
                    6,
                ),
            },
        }

        usage_path = Path(state.project_path) / "usage.json"
        history: list = []
        if usage_path.exists():
            try:
                history = json.loads(usage_path.read_text())
            except Exception:
                logger.warning("usage.json at %s is corrupt — starting fresh history", usage_path)

        history.append(session)
        usage_path.write_text(json.dumps(history, indent=2))

    def _print_usage_summary(self, state: PipelineState | None = None) -> None:
        import json

        from rich.table import Table

        current_rows = self._router.get_usage()
        has_images = self._imagen_stats["generated"] > 0 or self._imagen_stats["failed"] > 0

        if not current_rows and not has_images:
            return

        def _build_table(title: str, rows: list[dict], img: dict | None) -> Table:
            table = Table(
                title=title,
                show_header=True,
                header_style="bold magenta",
                show_footer=True,
                title_style="bold",
            )
            table.add_column("Provider", footer="[bold]Total[/bold]")
            table.add_column("Model")
            table.add_column("Calls", justify="right")
            table.add_column("Input", justify="right")
            table.add_column("Output", justify="right")
            table.add_column("Total", justify="right")
            table.add_column("Est. Cost", justify="right")

            total_in = total_out = total_cost = 0.0
            for r in rows:
                cost = round(self._calc_cost(r["model"], r["input"], r["output"]), 4)
                total_in += r["input"]
                total_out += r["output"]
                total_cost += cost
                table.add_row(
                    r["provider"],
                    r["model"],
                    str(r["calls"]),
                    f"{r['input']:,}",
                    f"{r['output']:,}",
                    f"{r['total']:,}",
                    f"${cost:.4f}",
                )

            if img and (img["generated"] > 0 or img["failed"] > 0):
                n_ok, n_fail = img["generated"], img["failed"]
                img_cost = calc_image_cost(img.get("model", ""), n_ok)
                total_cost += img_cost
                calls_cell = str(n_ok) if not n_fail else f"{n_ok} [dim](+{n_fail} failed)[/dim]"
                table.add_row(
                    "google",
                    img.get("model", "gemini-3.1-flash-image-preview"),
                    calls_cell,
                    "[dim]n/a[/dim]",
                    "[dim]n/a[/dim]",
                    f"{n_ok} image(s)",
                    f"${img_cost:.4f}",
                )

            total_tokens = int(total_in + total_out)
            table.columns[3].footer = f"[bold]{int(total_in):,}[/bold]"
            table.columns[4].footer = f"[bold]{int(total_out):,}[/bold]"
            table.columns[5].footer = f"[bold]{total_tokens:,} tokens[/bold]"
            table.columns[6].footer = f"[bold][cyan]${total_cost:.4f}[/cyan][/bold]"
            return table

        self._con.rule("[bold]Usage Summary[/bold]")

        # ── Current session ──────────────────────────────────────────────
        cur_img = {
            "model": self._imagen_stats["model"],
            "generated": self._imagen_stats["generated"],
            "failed": self._imagen_stats["failed"],
        }
        self._con.print(_build_table("This Session", current_rows, cur_img))

        # ── All sessions (if usage.json has more than one entry) ─────────
        if state is None:
            return

        usage_path = Path(state.project_path) / "usage.json"
        if not usage_path.exists():
            return

        try:
            history: list[dict] = json.loads(usage_path.read_text())
        except Exception:
            return

        if len(history) <= 1:
            return  # only one session — no need for a cumulative table

        # Aggregate all sessions by provider+model
        agg: dict[tuple, dict] = {}
        total_img = {"generated": 0, "failed": 0}
        for session in history:
            for r in session.get("providers", []):
                key = (r["provider"], r["model"])
                if key not in agg:
                    agg[key] = {
                        "provider": r["provider"],
                        "model": r["model"],
                        "calls": 0,
                        "input": 0,
                        "output": 0,
                        "total": 0,
                    }
                agg[key]["calls"] += r["calls"]
                agg[key]["input"] += r["input"]
                agg[key]["output"] += r["output"]
                agg[key]["total"] += r["total"]
            img = session.get("images", {})
            total_img["generated"] += img.get("generated", 0)
            total_img["failed"] += img.get("failed", 0)

        n_sessions = len(history)
        self._con.print(
            _build_table(f"All Sessions Combined ({n_sessions})", list(agg.values()), total_img)
        )
        self._con.print()
