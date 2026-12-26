from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from arti_core.agents.image_planner import ImagePlannerAgent
from arti_core.agents.planner import PlannerAgent
from arti_core.agents.query_planner import QueryPlannerAgent
from arti_core.agents.research_merger import ResearchMergerAgent
from arti_core.agents.researcher import ResearcherAgent
from arti_core.agents.section_writer import SectionWriterAgent
from arti_core.agents.seo_agent import SEOAgent
from arti_core.agents.supervisor import SupervisorAgent
from arti_core.agents.tone_harmonizer import ToneHarmonizerAgent
from arti_core.jobs.models import JobStatus, StageType
from arti_core.search.cache import SearchCache
from arti_core.state import PipelineState, PipelineStatus
from arti_core.tasks.models import Task, TaskType

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry
    from arti_core.jobs.stage_tracker import StageTracker
    from arti_core.models.router import ModelRouter
    from arti_core.search.tavily_search import TavilySearch
    from arti_core.voting.supervisor_voting import SupervisorVoting
    from arti_core.writing.strategy import WritingStrategy

logger = logging.getLogger(__name__)


@dataclass
class HandlerContext:
    """Everything a task handler needs, injected by the orchestrator.

    Handlers depend on this interface, not on the Orchestrator class — which
    is what lets them move to separate worker processes later without change.
    """

    registry: JobRegistry
    router: ModelRouter
    tracker: StageTracker
    search: TavilySearch
    voting: SupervisorVoting
    writing_strategy: WritingStrategy
    prompts_dir: str
    job_id: str
    max_revision_rounds: int

    # Human gates (the orchestrator binds these to CLI prompts; tests to stubs)
    query_gate: Callable
    angle_gate: Callable
    image_gate: Callable

    # Console/logging helpers
    log: Callable[[str], None]
    banner: Callable[[str], None]
    agent_start: Callable
    agent_done: Callable

    # State helpers owned by the orchestrator
    assemble_draft: Callable[[PipelineState], str]
    write_article_with_images: Callable[[PipelineState], str | None]
    log_voting_breakdown: Callable[[PipelineState, dict], None]

    researcher_configs: list[tuple[str, str]] = field(default_factory=list)
    supervisor_configs: list[tuple[str, str]] = field(default_factory=list)
    imagen_stats: dict = field(default_factory=dict)


def build_handlers() -> dict[TaskType, Any]:
    return {
        TaskType.PLAN_QUERIES: handle_plan_queries,
        TaskType.QUERY_GATE: handle_query_gate,
        TaskType.SEARCH: handle_search,
        TaskType.RESEARCH: handle_research,
        TaskType.MERGE_RESEARCH: handle_merge_research,
        TaskType.PROPOSE_ANGLES: handle_propose_angles,
        TaskType.ANGLE_GATE: handle_angle_gate,
        TaskType.BUILD_PLAN: handle_build_plan,
        TaskType.WRITE_SECTIONS: handle_write_sections,
        TaskType.SEO: handle_seo,
        TaskType.REVIEW_ROUND: handle_review_round,
        TaskType.REVISE_SECTIONS: handle_revise_sections,
        TaskType.HARMONIZE: handle_harmonize,
        TaskType.PLAN_IMAGES: handle_plan_images,
        TaskType.IMAGE_GATE: handle_image_gate,
        TaskType.GENERATE_IMAGES: handle_generate_images,
        TaskType.EXPORT: handle_export,
    }


# ── Phase 1: query planning + human gate ─────────────────────────────────────


async def handle_plan_queries(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.banner("Query Planning")
    state.status = PipelineStatus.RESEARCHING
    ctx.agent_start("query_planner")
    async with ctx.tracker.track(
        StageType.QUERY_PLANNING, "Query Planning", agent_role="query_planner"
    ) as stage:
        agent = QueryPlannerAgent(ctx.router, ctx.prompts_dir)
        await agent.run(state)
        stage.set_output(state.search_queries, output_path="plan/search_queries.json")
    ctx.agent_done("query_planner", len(state.search_queries), unit="queries")


async def handle_query_gate(task: Task, state: PipelineState, ctx: HandlerContext):
    await ctx.registry.update_job_status(ctx.job_id, JobStatus.AWAITING_INPUT)
    async with ctx.tracker.track(StageType.QUERY_REVIEW, "Query Review (Human)"):
        state = await ctx.query_gate(state)
        state.queries_approved = True
    await ctx.registry.update_job_status(ctx.job_id, JobStatus.RUNNING)


# ── Phase 2: search + research + merge ───────────────────────────────────────


def _research_cache(state: PipelineState) -> SearchCache:
    return SearchCache(Path(state.project_path) / "research" / "cache")


async def handle_search(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.banner("Research")
    state.status = PipelineStatus.RESEARCHING
    cache = _research_cache(state)
    if cache.has(state.search_queries):
        ctx.log("[dim]Search cache hit — skipping Tavily.[/dim]")
        return
    ctx.agent_start("tavily", label="Tavily Search")
    async with ctx.tracker.track(StageType.RESEARCH, "Tavily Search"):
        research_ctx = await ctx.search.multi_search(state.search_queries, max_results_per_query=5)
        cache.set(state.search_queries, research_ctx)
    ctx.agent_done("tavily", len(research_ctx.sources), unit="sources", tokens=None)
    return


async def handle_research(task: Task, state: PipelineState, ctx: HandlerContext):
    role = task.payload["role"]
    provider_name = task.payload["provider"]

    research_ctx = _research_cache(state).get(state.search_queries)
    if research_ctx is None:
        raise RuntimeError("Search results missing from cache — search task did not run?")

    agent = ResearcherAgent(
        role=role,
        provider_name=provider_name,
        router=ctx.router,
        prompts_dir=ctx.prompts_dir,
        research_context=research_ctx,
    )
    ctx.agent_start(role, label=f"Researcher ({provider_name})")
    async with ctx.tracker.track(
        StageType.RESEARCH, f"Research ({provider_name})", agent_role=role
    ) as stage:
        await agent.run(state)
        stage.set_output(output_path=f"research/{provider_name}_synthesis.md")
    ctx.agent_done(role)


async def handle_merge_research(task: Task, state: PipelineState, ctx: HandlerContext):
    # Remove empty research entries (e.g. content-filtered responses)
    empty_providers = [k for k, v in state.raw_research.items() if not v or not v.strip()]
    for provider_name in empty_providers:
        ctx.log(
            f"[yellow]⚠ Researcher ({provider_name}) returned empty — excluding from merge[/yellow]"
        )
        del state.raw_research[provider_name]

    if not state.raw_research:
        raise RuntimeError("All researchers failed — no research notes to merge.")

    ctx.agent_start("research_merger", label="Research Merger")
    async with ctx.tracker.track(
        StageType.RESEARCH_MERGE, "Research Merge", agent_role="research_merger"
    ) as stage:
        merger = ResearchMergerAgent(ctx.router, ctx.prompts_dir)
        await merger.run(state)
        stage.set_output(output_path="research/merged.md")
    ctx.agent_done("research_merger")


# ── Phase 3: planning + human gate ───────────────────────────────────────────


async def handle_propose_angles(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.banner("Planning")
    state.status = PipelineStatus.PLANNING

    planner = PlannerAgent(ctx.router, ctx.prompts_dir)
    try:
        ctx.agent_start("planner", label="Planner — Propose Angles")
        async with ctx.tracker.track(
            StageType.PLANNING, "Propose Angles", agent_role="planner"
        ) as stage:
            angles = await planner.propose_angles(state)
            state.angle_feedback = None  # consumed — don't leak into a later round
            stage.set_output(angles, output_path="plan/angles.json")
        ctx.agent_done("planner", len(angles), unit="angles")
    except Exception as exc:
        if not ctx.router.has_role("planner_fallback"):
            raise
        ctx.log(
            f"[yellow]⚠ Planner failed ({exc.__class__.__name__}), "
            f"retrying with fallback...[/yellow]"
        )
        planner = PlannerAgent(ctx.router, ctx.prompts_dir, role_override="planner_fallback")
        ctx.agent_start("planner_fallback", label="Planner — Propose Angles (fallback)")
        async with ctx.tracker.track(
            StageType.PLANNING, "Propose Angles (fallback)", agent_role="planner_fallback"
        ) as stage:
            angles = await planner.propose_angles(state)
            state.angle_feedback = None  # consumed — don't leak into a later round
            stage.set_output(angles, output_path="plan/angles.json")
        ctx.agent_done("planner_fallback", len(angles), unit="angles")


async def handle_angle_gate(task: Task, state: PipelineState, ctx: HandlerContext):
    """Human gate 2: pick an angle, or ask for a different set.

    The gate callable returns the updated state once an angle is chosen, or
    None to ask for fresh angles — optionally after setting state.angle_feedback
    with steering text. `None` emits a new PROPOSE_ANGLES + ANGLE_GATE pair
    inserted before BUILD_PLAN, the same task-emission pattern the image
    gate's regenerate loop uses rather than a while-loop in this handler.
    """
    await ctx.registry.update_job_status(ctx.job_id, JobStatus.AWAITING_INPUT)
    async with ctx.tracker.track(StageType.HUMAN_APPROVAL, "Angle Approval (Human)"):
        result = await ctx.angle_gate(state)
    await ctx.registry.update_job_status(ctx.job_id, JobStatus.RUNNING)

    if result is None:
        round_num = int(task.payload.get("round", 1)) + 1
        propose_again = Task(
            id=f"propose_angles:r{round_num}",
            type=TaskType.PROPOSE_ANGLES,
            depends_on=[task.id],
        )
        gate_again = Task(
            id=f"angle_gate:r{round_num}",
            type=TaskType.ANGLE_GATE,
            payload={"round": round_num},
            depends_on=[propose_again.id],
            blocks=["build_plan"],
        )
        return [propose_again, gate_again]
    return None


async def handle_build_plan(task: Task, state: PipelineState, ctx: HandlerContext):
    # The gate may have been satisfied with any planner role; rebuild with primary
    planner = PlannerAgent(ctx.router, ctx.prompts_dir)
    ctx.agent_start("planner", label="Planner — Build Plan")
    async with ctx.tracker.track(StageType.PLANNING, "Build Plan", agent_role="planner") as stage:
        chosen = next(a for a in state.proposed_angles if a.id == state.chosen_angle_id)
        await planner.build_plan(state, chosen)
        stage.set_output(output_path="plan/chosen_plan.json")
    n_sections = len(state.plan.sections) if state.plan else 0
    ctx.agent_done("planner", n_sections, unit="sections")


# ── Phase 4: writing + SEO ───────────────────────────────────────────────────


async def handle_write_sections(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.banner("Writing")
    state.status = PipelineStatus.WRITING
    assert state.plan is not None

    await ctx.writing_strategy.execute(
        state=state,
        tracker=ctx.tracker,
        router=ctx.router,
        prompts_dir=ctx.prompts_dir,
        log_fn=ctx.log,
        agent_start_fn=ctx.agent_start,
    )
    state.assembled_draft = ctx.assemble_draft(state)


async def handle_seo(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.agent_start("seo_agent", label="SEO Analysis [parallel]")
    seo_agent = SEOAgent(ctx.router, ctx.prompts_dir)
    async with ctx.tracker.track(StageType.SEO, "SEO Analysis", agent_role="seo_agent"):
        await seo_agent.run(state)
    try:
        seo_model = ctx.router.get_model("seo_agent")
        ctx.log(f"  [green]✓[/green] SEO Analysis: done [dim]({seo_model})[/dim]")
    except Exception:
        ctx.log("  [green]✓[/green] SEO Analysis: done")


# ── Phase 5: review + revision loop (emission-driven) ────────────────────────


async def handle_review_round(task: Task, state: PipelineState, ctx: HandlerContext):
    round_num = task.payload.get("round", 1)
    ctx.banner(f"Review — Round {round_num}")
    state.status = PipelineStatus.REVIEWING
    state.supervisor_verdicts = []

    tasks = []
    for role, supervisor_id in ctx.supervisor_configs:
        ctx.agent_start(role, label=f"Supervisor: {supervisor_id} [parallel]")
        agent = SupervisorAgent(
            role=role,
            supervisor_id=supervisor_id,
            router=ctx.router,
            prompts_dir=ctx.prompts_dir,
        )
        tasks.append(
            {
                "type": StageType.REVIEW,
                "label": f"Review R{round_num} ({supervisor_id})",
                "agent_role": role,
                "coro": agent.run(state),
            }
        )
    results = await ctx.tracker.track_parallel(tasks)
    for (role, supervisor_id), result in zip(ctx.supervisor_configs, results):
        if isinstance(result, Exception):
            ctx.log(f"  [red]✗ Supervisor {supervisor_id} failed: {result}[/red]")
        else:
            verdicts = [v for v in state.supervisor_verdicts if v.supervisor_id == supervisor_id]
            avg = sum(v.score for v in verdicts) / len(verdicts) if verdicts else 0
            ctx.log(f"  ✓ Supervisor {supervisor_id}: avg score [cyan]{avg:.1f}[/cyan]")

    voting_result = ctx.voting.aggregate(state.supervisor_verdicts)
    state.sections_to_revise = voting_result["sections_to_revise"]
    ctx.log_voting_breakdown(state, voting_result)

    if voting_result["overall_approved"]:
        ctx.log("[green]All sections approved.[/green]")
        state.revision_complete = True
        return None

    if round_num >= ctx.max_revision_rounds:
        ctx.log("[yellow]Max revision rounds reached — proceeding.[/yellow]")
        state.sections_to_revise = []
        state.revision_complete = True
        return None

    # Emit the revision + the next review round, inserted before harmonize.
    revise = Task(
        id=f"revise:r{round_num}",
        type=TaskType.REVISE_SECTIONS,
        payload={"round": round_num, "voting_result": voting_result},
        depends_on=[task.id],
    )
    next_review = Task(
        id=f"review:r{round_num + 1}",
        type=TaskType.REVIEW_ROUND,
        payload={"round": round_num + 1},
        depends_on=[revise.id],
        blocks=["harmonize"],
    )
    return [revise, next_review]


async def handle_revise_sections(task: Task, state: PipelineState, ctx: HandlerContext):
    round_num = task.payload["round"]
    voting_result = task.payload["voting_result"]
    ctx.banner(f"Revision — Round {round_num}")
    state.status = PipelineStatus.REVISING
    state.current_version += 1
    assert state.plan is not None

    section_results = voting_result["section_results"]
    sections_to_revise = voting_result["sections_to_revise"]

    revision_tasks = []
    for section_plan in state.plan.sections:
        if section_plan.id not in sections_to_revise:
            continue

        sr = section_results.get(section_plan.id, {})
        feedback = sr.get("combined_feedback", "Please improve this section.")
        previous_content = state.sections.get(section_plan.id, "")
        other_sections = {
            sid: content for sid, content in state.sections.items() if sid != section_plan.id
        }

        # Use the writer that produced this section (respects round_robin / competitive)
        writer_role = state.section_writer_assignments.get(section_plan.id, "section_writer")
        if writer_role in ("draft_merger", "draft_judge"):
            writer_role = "section_writer"

        try:
            model = ctx.router.get_model(writer_role)
        except Exception:
            model = writer_role
        ctx.log(
            f"  [dim]→[/dim] Revising [bold]{section_plan.title}[/bold] "
            f"[dim]via {writer_role} ({model})[/dim]"
        )

        agent = SectionWriterAgent(
            role=writer_role,
            router=ctx.router,
            prompts_dir=ctx.prompts_dir,
            section_plan=section_plan,
            merged_research=state.merged_research,
            voice_guide=state.plan.voice_guide,
            feedback=feedback,
            previous_content=previous_content,
            other_sections=other_sections,
        )
        revision_tasks.append(
            {
                "type": StageType.REVISION,
                "label": f"Revise R{round_num}: {section_plan.title}",
                "agent_role": writer_role,
                "coro": agent.run(state),
                "output_path": f"drafts/v{state.current_version}/{section_plan.id}.md",
            }
        )

    if revision_tasks:
        await ctx.tracker.track_parallel(revision_tasks)

    state.assembled_draft = ctx.assemble_draft(state)
    state.revision_history.append(
        {
            "round": round_num,
            "revised_sections": sections_to_revise,
            "avg_scores": {
                sid: section_results[sid]["avg_score"]
                for sid in sections_to_revise
                if sid in section_results
            },
        }
    )


# ── Phase 6: harmonize ───────────────────────────────────────────────────────


async def handle_harmonize(task: Task, state: PipelineState, ctx: HandlerContext):
    ctx.banner("Tone Harmonization")
    state.status = PipelineStatus.HARMONIZING
    ctx.agent_start("tone_harmonizer")
    async with ctx.tracker.track(
        StageType.HARMONIZE, "Tone Harmonization", agent_role="tone_harmonizer"
    ) as stage:
        harmonizer = ToneHarmonizerAgent(ctx.router, ctx.prompts_dir)
        await harmonizer.run(state)
        stage.set_output(output_path="final/article.md")
    await ctx.registry.save_final_article(ctx.job_id, state.final_article, has_images=False)
    ctx.agent_done("tone_harmonizer", len(state.final_article.split()), unit="words")


# ── Phase 7: images (three tasks: plan → gate → generate) ────────────────────
#
# Split rather than one handler so the approval gate can park the job (see
# scheduler.TaskParked). Regeneration is expressed as task emission — the same
# mechanism the review→revision loop uses — which keeps the CLI's interactive
# "regenerate" behaviour working without a `while True` inside a handler.


def _images_requested(state: PipelineState) -> bool:
    return bool(
        state.preferences.get("main_image", False) or state.preferences.get("content_images", 0)
    )


async def handle_plan_images(task: Task, state: PipelineState, ctx: HandlerContext):
    """Propose image prompts and place placeholder tags in the article."""
    if not _images_requested(state):
        return

    state.status = PipelineStatus.GENERATING_IMAGE_PROMPTS
    ctx.banner("Image Planning")
    ctx.agent_start("image_planner")
    async with ctx.tracker.track(
        StageType.IMAGE_PLANNING, "Image Planning", agent_role="image_planner"
    ) as stage:
        agent = ImagePlannerAgent(
            ctx.router,
            ctx.prompts_dir,
            state.preferences.get("main_image", False),
            state.preferences.get("content_images", 0),
            state.preferences.get("image_style", "photorealistic"),
        )
        await agent.run(state)
        stage.set_output(output_path="images/prompts.json")
    ctx.agent_done("image_planner", len(state.image_prompts), unit="prompts")


async def handle_image_gate(task: Task, state: PipelineState, ctx: HandlerContext):
    """Human gate 3: approve, edit, skip, or regenerate the image prompts.

    The gate callable returns the approved prompt list, an empty list to skip
    image generation, or None to ask for a fresh set of ideas. `None` emits a new
    PLAN_IMAGES + IMAGE_GATE pair inserted before GENERATE_IMAGES, so the loop
    lives in the task graph instead of inside this handler.
    """
    if not _images_requested(state):
        return

    await ctx.registry.update_job_status(ctx.job_id, JobStatus.AWAITING_INPUT)
    approved = await ctx.image_gate(state)
    await ctx.registry.update_job_status(ctx.job_id, JobStatus.RUNNING)

    if approved is None:
        # Clear the prompts so the re-emitted PLAN_IMAGES actually re-plans
        # rather than being skipped by its guard on a later resume.
        state.image_prompts = []
        round_num = int(task.payload.get("round", 1)) + 1
        plan_again = Task(
            id=f"plan_images:r{round_num}",
            type=TaskType.PLAN_IMAGES,
            depends_on=[task.id],
        )
        gate_again = Task(
            id=f"image_gate:r{round_num}",
            type=TaskType.IMAGE_GATE,
            payload={"round": round_num},
            depends_on=[plan_again.id],
            blocks=["generate_images"],
        )
        return [plan_again, gate_again]

    state.image_prompts = approved
    state.image_prompts_approved = True
    if not state.image_prompts:
        ctx.log("[dim]Image generation skipped by user.[/dim]")


async def handle_generate_images(task: Task, state: PipelineState, ctx: HandlerContext):
    """Generate the approved prompts and write article_with_images.md."""
    import os

    from arti_core.models.imagen_provider import ImagenProvider
    from arti_core.state import GeneratedImage

    if not _images_requested(state) or not state.image_prompts:
        return

    state.status = PipelineStatus.GENERATING_IMAGES
    ctx.banner("Image Generation")
    imagen = ImagenProvider(api_key=os.getenv("GOOGLE_API_KEY"))
    ctx.imagen_stats["model"] = imagen.MODEL
    images_dir = Path(state.project_path) / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    for prompt in state.image_prompts:
        file_name = f"{prompt.id}.png"
        output_path = images_dir / file_name
        ctx.log(f"  [dim]→[/dim] Generating [bold]{prompt.title}[/bold]…")
        async with ctx.tracker.track(
            StageType.IMAGE_GENERATION, f"Generate: {prompt.title}"
        ) as stage:
            try:
                await imagen.generate_and_save(prompt.prompt, output_path, prompt.aspect_ratio)
                stage.set_output(output_path=f"images/{file_name}")
                state.generated_images.append(
                    GeneratedImage(
                        prompt_id=prompt.id,
                        file_name=file_name,
                        aspect_ratio=prompt.aspect_ratio,
                    )
                )
                ctx.imagen_stats["generated"] += 1
                ctx.log(f"  [green]✓[/green] Saved: [cyan]images/{file_name}[/cyan]")
            except Exception as exc:
                ctx.imagen_stats["failed"] += 1
                ctx.log(f"  [red]✗ Failed to generate {prompt.id}: {exc}[/red]")

    n = len(state.generated_images)
    ctx.log(f"[bold green]{n} image(s) saved to[/bold green] [cyan]{images_dir}[/cyan]")

    if state.generated_images:
        article_with_images = ctx.write_article_with_images(state)
        ctx.log("  [green]✓[/green] Article with images: [cyan]final/article_with_images.md[/cyan]")
        if article_with_images is not None:
            await ctx.registry.save_final_article(ctx.job_id, article_with_images, has_images=True)


# ── Phase 8: export ──────────────────────────────────────────────────────────


async def handle_export(task: Task, state: PipelineState, ctx: HandlerContext):
    async with ctx.tracker.track(StageType.EXPORT, "Export") as stage:
        word_count = len(state.final_article.split())
        avg_score = 0.0
        if state.supervisor_verdicts:
            avg_score = sum(v.score for v in state.supervisor_verdicts) / len(
                state.supervisor_verdicts
            )
        state.metadata = {
            "word_count": word_count,
            "avg_supervisor_score": round(avg_score, 2),
            "revision_rounds": len(state.revision_history),
            "seo_keywords": state.seo_report.get("primary_keywords", []),
            "sources": [],  # full source list available in research/cache
        }
        stage.set_output(output_path="final/article.md")
