"""CLI entry point for draftgraph.

Usage:
    draftgraph run "your topic here" [--words 1500] [--style conversational]
    draftgraph jobs [--status running] [--tag mytag]
    draftgraph status <job-id>
    draftgraph resume <job-id>
    draftgraph tag <job-id> <tag> [<tag> ...]
    draftgraph cost <job-id>
    draftgraph delete <job-id> [--files]
    draftgraph export <job-id> [--output ./article.md]
    draftgraph publish <job-id> [--output-dir /path/to/site]
    draftgraph validate
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path

import click
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from arti_cli import terminal_gates
from arti_core.jobs.models import JobStatus
from arti_core.jobs.registry import JobNotFoundError, JobRegistry
from arti_core.models.router import ModelRouter
from arti_core.orchestrator import Orchestrator
from arti_core.state import PipelineState, PipelineStatus
from arti_core.supply_chain import SupplyChainPublisher
from arti_core.writing.strategy import WritingStrategy

_console = Console()

# The checkout's root (packages/cli/src/arti_cli/main.py → four levels up),
# where config/, data/ and projects/ live. AGENTIC_REPO overrides it, the same
# variable the web app reads.
_REPO_ROOT = Path(os.getenv("AGENTIC_REPO") or Path(__file__).resolve().parents[4])
_DEFAULT_CONFIG = _REPO_ROOT / "config" / "default.yaml"
_DEFAULT_DB = _REPO_ROOT / "data" / "jobs.db"
_DEFAULT_PROJECTS = _REPO_ROOT / "projects"


def _load_config(config_path: str | None = None) -> dict:
    path = Path(config_path) if config_path else _DEFAULT_CONFIG
    with open(path) as f:
        return yaml.safe_load(f)


def _build_registry(config: dict) -> JobRegistry:
    db_path = config.get("storage", {}).get("db_path", str(_DEFAULT_DB))
    return JobRegistry(db_path=db_path)


def _build_router(config: dict) -> ModelRouter:
    return ModelRouter(config)


def _build_orchestrator(config: dict, registry: JobRegistry) -> Orchestrator:
    tavily_key = os.getenv("TAVILY_API_KEY", "")
    pipeline = config.get("pipeline", {})
    writing_strategy = WritingStrategy.from_config(config)
    return Orchestrator(
        registry=registry,
        router=_build_router(config),
        tavily_key=tavily_key,
        prompts_dir=str(_REPO_ROOT / "config" / "prompts"),
        max_revision_rounds=pipeline.get("max_revisions", 3),
        voting_strategy=pipeline.get("voting_strategy", "average"),
        voting_threshold=pipeline.get("supervisor_approval_threshold", 8.0),
        writing_strategy=writing_strategy,
        gates=terminal_gates(),
    )


def _project_path(topic: str) -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = "".join(c if c.isalnum() else "_" for c in topic.lower())[:40]
    path = _DEFAULT_PROJECTS / f"{ts}_{slug}"
    path.mkdir(parents=True, exist_ok=True)
    return path


# ── Click group ──────────────────────────────────────────────────────────────


@click.group()
@click.option("--config", default=None, help="Path to YAML config file.")
@click.pass_context
def main(ctx: click.Context, config: str | None) -> None:
    """draftgraph — AI-powered research & writing pipeline."""
    load_dotenv()
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config


# ── run ──────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("topic")
@click.option("--words", default=1200, show_default=True, help="Target word count.")
@click.option(
    "--style",
    default="informative",
    show_default=True,
    help=(
        "Writing style — use presets (informative, conversational, technical, storytelling, "
        "persuasive) or any custom voice, e.g. 'sherlock holmes deductive narration', "
        "'holmes and watson dialogue', 'nature documentary narrator', 'noir detective "
        "monologue', or 'sherlock holmes book'."
    ),
)
@click.option(
    "--main-image",
    is_flag=True,
    default=False,
    help="Generate a hero/title image for the article.",
)
@click.option(
    "--content-images",
    default=0,
    show_default=True,
    help="Number of in-article content images to generate (0 = none).",
)
@click.option(
    "--image-style",
    default="photorealistic",
    show_default=True,
    help="Visual style for generated images (e.g. photorealistic, cartoon, watercolor, cinematic, anime, oil-painting).",
)
@click.pass_context
def run(
    ctx: click.Context,
    topic: str,
    words: int,
    style: str,
    main_image: bool,
    content_images: int,
    image_style: str,
) -> None:
    """Start a new article generation job for TOPIC."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_run_new_job(config, topic, words, style, main_image, content_images, image_style))


async def _run_new_job(
    config: dict,
    topic: str,
    words: int,
    style: str,
    main_image: bool = False,
    content_images: int = 0,
    image_style: str = "photorealistic",
) -> None:
    registry = _build_registry(config)
    await registry.initialize()

    project_path = _project_path(topic)
    preferences: dict = {"word_count": words, "style": style}
    if main_image:
        preferences["main_image"] = True
    if content_images > 0:
        preferences["content_images"] = content_images
    if main_image or content_images > 0:
        preferences["image_style"] = image_style

    job = await registry.create_job(
        topic=topic,
        preferences=preferences,
        project_path=str(project_path),
        config=config,
    )

    state = PipelineState(
        job_id=job.id,
        topic=topic,
        preferences=preferences,
        project_path=str(project_path),
        status=PipelineStatus.IDLE,
    )

    image_line = ""
    if main_image or content_images:
        parts = []
        if main_image:
            parts.append("main image")
        if content_images:
            parts.append(f"{content_images} content image(s)")
        image_line = f"\nImages: {', '.join(parts)}  Style: {image_style}"

    _console.print(
        Panel(
            f"[bold green]Starting job[/bold green] [cyan]{job.short_id}[/cyan]\n"
            f"Topic: [bold]{topic}[/bold]\n"
            f"Words: {words}  Style: {style}"
            f"{image_line}\n"
            f"Output: {project_path}",
            border_style="green",
        )
    )

    orch = _build_orchestrator(config, registry)
    try:
        state = await orch.run(state, job.id)
        _console.print(
            f"\n[bold green]Done![/bold green] Article saved to "
            f"[cyan]{project_path}/final/article.md[/cyan]"
        )
    except KeyboardInterrupt:
        _console.print(
            f"\n[yellow]Paused.[/yellow] Resume with: [cyan]draftgraph resume {job.short_id}[/cyan]"
        )
        sys.exit(0)


# ── resume ────────────────────────────────────────────────────────────────────

_RESETTABLE_STAGES = ["images", "harmonize", "export"]

# Files/dirs produced by each stage (relative to project_path).
# Used by --archive to snapshot old output before overwriting.
_STAGE_OUTPUTS: dict[str, list[str]] = {
    "images": ["images"],
    "harmonize": ["final/article.md"],
    "export": ["final/metadata.json"],
}


@main.command()
@click.argument("job_id")
@click.option(
    "--from",
    "from_stage",
    default=None,
    type=click.Choice(_RESETTABLE_STAGES),
    help=(
        "Force-restart from a specific stage, even if already completed. "
        "Choices: images, harmonize, export."
    ),
)
@click.option(
    "--archive",
    is_flag=True,
    default=False,
    help=(
        "Move existing output from the target stage (and later stages) into "
        "an archive/<timestamp>/ subfolder before regenerating. "
        "Has no effect without --from."
    ),
)
@click.pass_context
def resume(
    ctx: click.Context,
    job_id: str,
    from_stage: str | None,
    archive: bool,
) -> None:
    """Resume a paused or failed job."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_resume_job(config, job_id, from_stage, archive))


async def _resume_job(
    config: dict,
    job_id: str,
    from_stage: str | None = None,
    archive: bool = False,
) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)

    # The database is the authoritative checkpoint. Fall back to the job folder's
    # state.json for jobs last written before the checkpoint moved into the DB,
    # so an in-flight job stays resumable across the upgrade.
    stored = await registry.load_state(job.id)
    if stored is not None:
        state = PipelineState.model_validate(stored)
    else:
        state = PipelineState.load_from(job.project_path)

    if from_stage:
        if archive:
            archive_dir = _archive_stage_outputs(job.project_path, from_stage)
            _console.print(f"[dim]Archived old output → [cyan]{archive_dir}[/cyan][/dim]")
        state = _reset_stage(state, from_stage)
        _console.print(
            f"Resuming job [cyan]{job.short_id}[/cyan]: {job.topic} "
            f"[yellow](from: {from_stage})[/yellow]"
        )
    else:
        _console.print(f"Resuming job [cyan]{job.short_id}[/cyan]: {job.topic}")

    orch = _build_orchestrator(config, registry)
    try:
        # --from resets state flags in memory; use orch.run() so the pipeline
        # re-evaluates all phase guards rather than bailing out early via
        # orch.resume()'s DB-based resume_point check.
        run_fn = orch.run if from_stage else orch.resume
        await run_fn(state, job.id)
        _console.print("[bold green]Done![/bold green]")
    except KeyboardInterrupt:
        _console.print(
            f"\n[yellow]Paused.[/yellow] Resume with: [cyan]draftgraph resume {job.short_id}[/cyan]"
        )
        sys.exit(0)


def _reset_stage(state: PipelineState, from_stage: str) -> PipelineState:
    """Clear checkpoint flags for from_stage and everything after it."""
    order = ["harmonize", "images", "export"]
    try:
        start = order.index(from_stage)
    except ValueError:
        return state

    stages_to_reset = order[start:]

    # All resettable stages come after the review loop, so mark it complete
    # (handles both new jobs and old state.json files that lack the flag).
    state.revision_complete = True

    if "harmonize" in stages_to_reset:
        state.final_article = ""

    if "images" in stages_to_reset:
        state.image_prompts = []
        state.image_prompts_approved = False
        state.generated_images = []
        state.article_with_placeholders = ""

    # "export" has no state flag — it always reruns when the pipeline reaches it
    return state


def _archive_stage_outputs(project_path: str, from_stage: str) -> Path:
    """Move output files/dirs for from_stage and all later stages into
    archive/<timestamp>/ and return the archive directory path."""
    import shutil

    order = ["harmonize", "images", "export"]
    try:
        start = order.index(from_stage)
    except ValueError:
        start = 0

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_dir = Path(project_path) / "archive" / ts
    archive_dir.mkdir(parents=True, exist_ok=True)

    for stage in order[start:]:
        for rel in _STAGE_OUTPUTS.get(stage, []):
            src = Path(project_path) / rel
            if src.exists():
                dst = archive_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))

    return archive_dir


# ── jobs ──────────────────────────────────────────────────────────────────────


@main.command("jobs")
@click.option(
    "--status",
    "filter_status",
    default=None,
    type=click.Choice([s.value for s in JobStatus]),
    help="Filter by status.",
)
@click.option("--tag", default=None, help="Filter by tag.")
@click.option("--limit", default=20, show_default=True)
@click.pass_context
def list_jobs(ctx: click.Context, filter_status: str | None, tag: str | None, limit: int) -> None:
    """List recent jobs."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_list_jobs(config, filter_status, tag, limit))


async def _list_jobs(config: dict, filter_status: str | None, tag: str | None, limit: int) -> None:
    registry = _build_registry(config)
    await registry.initialize()

    status = JobStatus(filter_status) if filter_status else None
    jobs = await registry.list_jobs(status=status, tag=tag, limit=limit)

    if not jobs:
        _console.print("[dim]No jobs found.[/dim]")
        return

    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("ID", style="cyan", width=10)
    table.add_column("Status", width=14)
    table.add_column("Topic")
    table.add_column("Words", width=7)
    table.add_column("Created")
    table.add_column("Tags")

    _status_style = {
        "completed": "green",
        "running": "yellow",
        "failed": "red",
        "paused": "blue",
        "awaiting_input": "magenta",
    }

    for job in jobs:
        sty = _status_style.get(job.status.value, "white")
        table.add_row(
            job.short_id,
            f"[{sty}]{job.status.value}[/{sty}]",
            job.topic[:60],
            str(job.preferences.get("word_count", "-")),
            job.created_at.strftime("%m/%d %H:%M") if job.created_at else "-",
            ", ".join(job.tags) if job.tags else "",
        )
    _console.print(table)


# ── status ────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.pass_context
def status(ctx: click.Context, job_id: str) -> None:
    """Show detailed status for a job."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_show_status(config, job_id))


async def _show_status(config: dict, job_id: str) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)

    _console.print(
        Panel(
            f"[bold]Job:[/bold] {job.short_id}  ({job.id})\n"
            f"[bold]Topic:[/bold] {job.topic}\n"
            f"[bold]Status:[/bold] {job.status.value}\n"
            f"[bold]Stage:[/bold] {job.current_stage.value if job.current_stage else '-'}\n"
            f"[bold]Created:[/bold] {job.created_at}\n"
            f"[bold]Updated:[/bold] {job.updated_at}\n"
            f"[bold]Revisions:[/bold] {job.revision_count}\n"
            + (f"[bold]Error:[/bold] [red]{job.error}[/red]\n" if job.error else "")
            + (f"[bold]Score:[/bold] {job.final_score}" if job.final_score else ""),
            border_style="cyan",
            title=f"Job {job.short_id}",
        )
    )

    stages = await registry.get_stages(job.id)
    if stages:
        table = Table(show_header=True, header_style="bold")
        table.add_column("Stage")
        table.add_column("Label")
        table.add_column("Status", width=12)
        table.add_column("Duration", width=10)

        for s in stages:
            dur = f"{s.duration_seconds:.1f}s" if s.duration_seconds else "-"
            sty = {"completed": "green", "failed": "red", "running": "yellow"}.get(
                s.status.value, "white"
            )
            table.add_row(
                s.stage_type.value,
                s.stage_label,
                f"[{sty}]{s.status.value}[/{sty}]",
                dur,
            )
        _console.print(table)


# ── tag ───────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.argument("tags", nargs=-1, required=True)
@click.pass_context
def tag(ctx: click.Context, job_id: str, tags: tuple[str, ...]) -> None:
    """Add tags to a job."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_tag_job(config, job_id, list(tags)))


async def _tag_job(config: dict, job_id: str, tags: list[str]) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
        merged = list(set(job.tags + tags))
        await registry.tag_job(job.id, merged)
        _console.print(f"Tags set: {', '.join(merged)}")
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)


# ── cost ──────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.pass_context
def cost(ctx: click.Context, job_id: str) -> None:
    """Show estimated cost for a job."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_show_cost(config, job_id))


async def _show_cost(config: dict, job_id: str) -> None:
    import json as _json

    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)

    usage_path = Path(job.project_path) / "usage.json"
    if not usage_path.exists():
        _console.print("[yellow]No usage data found for this job.[/yellow]")
        return

    history: list[dict] = _json.loads(usage_path.read_text())
    total_cost = sum(p.get("cost", 0) for s in history for p in s.get("providers", []))
    total_cost += sum(s.get("images", {}).get("cost", 0) for s in history)
    total_input = sum(p.get("input", 0) for s in history for p in s.get("providers", []))
    total_output = sum(p.get("output", 0) for s in history for p in s.get("providers", []))
    n_sessions = len(history)

    _console.print(
        f"Cost: [bold cyan]${total_cost:.4f}[/bold cyan]  "
        f"({total_input + total_output:,} tokens — {total_input:,} in / {total_output:,} out)"
        + (f"  [{n_sessions} sessions]" if n_sessions > 1 else "")
    )


# ── delete ────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.option("--files", is_flag=True, default=False, help="Also delete project files.")
@click.confirmation_option(prompt="Are you sure you want to delete this job?")
@click.pass_context
def delete(ctx: click.Context, job_id: str, files: bool) -> None:
    """Delete a job from the registry."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_delete_job(config, job_id, files))


async def _delete_job(config: dict, job_id: str, files: bool) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        await registry.delete_job(job_id, delete_files=files)
        _console.print(f"[green]Deleted job {job_id}.[/green]")
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)


# ── export ────────────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.option(
    "--output",
    default=None,
    help="Destination path (default: print to stdout).",
)
@click.pass_context
def export(ctx: click.Context, job_id: str, output: str | None) -> None:
    """Export the final article for a completed job."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_export_job(config, job_id, output))


async def _export_job(config: dict, job_id: str, output: str | None) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)

    article_path = Path(job.project_path) / "final" / "article.md"
    if not article_path.exists():
        _console.print(f"[red]No final article found for job {job_id}.[/red]")
        sys.exit(1)

    content = article_path.read_text()
    if output:
        Path(output).write_text(content)
        _console.print(f"[green]Exported to {output}[/green]")
    else:
        _console.print(content)


# ── publish ──────────────────────────────────────────────────────────────


@main.command()
@click.argument("job_id")
@click.option(
    "--output-dir",
    default=None,
    help=(
        "Site directory root — writes MDX to content/articles/ and images to "
        "public/images/articles/. Default: writes to <job>/publish/."
    ),
)
@click.pass_context
def publish(ctx: click.Context, job_id: str, output_dir: str | None) -> None:
    """Publish a completed job as a ready-to-deploy MDX file."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_publish_job(config, job_id, output_dir))


async def _publish_job(config: dict, job_id: str, output_dir: str | None) -> None:
    registry = _build_registry(config)
    await registry.initialize()
    try:
        job = await registry.get_job(job_id)
    except JobNotFoundError:
        _console.print(f"[red]Job '{job_id}' not found.[/red]")
        sys.exit(1)

    if job.status.value != "completed":
        _console.print(
            f"[yellow]Warning:[/yellow] Job {job.short_id} status is "
            f"[bold]{job.status.value}[/bold] (not completed). Publishing anyway."
        )

    # Use any available provider for tag derivation (prefer lighter roles)
    router = _build_router(config)
    provider = None
    for role in ("research_merger", "seo_agent", "planner", "section_writer_2"):
        if router.has_role(role):
            provider = router.get_provider(role)
            break

    publisher = SupplyChainPublisher()
    try:
        result = await publisher.publish(job.project_path, output_dir, provider=provider)
    except FileNotFoundError as exc:
        _console.print(f"[red]Error:[/red] {exc}")
        sys.exit(1)

    # ── Show results ─────────────────────────────────────────────────
    _console.print(
        Panel(
            f"[bold green]Published[/bold green] [cyan]{job.short_id}[/cyan]\n"
            f"Slug: [bold]{result.slug}[/bold]\n"
            f"MDX:  [cyan]{result.mdx_path}[/cyan]"
            + (f"\nImages: [cyan]{result.images_dir}[/cyan]" if result.images_dir else ""),
            border_style="green",
        )
    )

    if result.validation_errors:
        _console.print("\n[bold red]Validation errors:[/bold red]")
        for err in result.validation_errors:
            _console.print(f"  [red]x[/red] {err}")

    if result.warnings:
        _console.print("\n[bold yellow]Warnings:[/bold yellow]")
        for warn in result.warnings:
            _console.print(f"  [yellow]![/yellow] {warn}")

    if not result.validation_errors:
        _console.print("\n[bold green]All validations passed.[/bold green]")


# ── validate ──────────────────────────────────────────────────────────────────


@main.command()
@click.pass_context
def validate(ctx: click.Context) -> None:
    """Validate API keys and model IDs from config."""
    config = _load_config(ctx.obj.get("config_path"))
    asyncio.run(_validate_config(config))


def _describe_error(exc: Exception) -> str:
    """One line saying why a provider call failed.

    The SDKs stringify API errors as a status code plus the raw JSON body; the
    readable message is in `body` (OpenAI, Anthropic) or `message` (Google).
    """
    message: object = None
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        message = (nested if isinstance(nested, dict) else body).get("message")
    message = message or getattr(exc, "message", None) or str(exc) or type(exc).__name__
    text = " ".join(str(message).split())
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int):
        text = f"HTTP {status}: {text}"
    return text if len(text) <= 300 else text[:299] + "…"


async def _validate_config(config: dict) -> None:
    load_dotenv()
    router = _build_router(config)
    roles = list(config.get("agents", {}).keys())
    errors = 0

    for role in roles:
        try:
            provider = router.get_provider(role)
            await provider.validate()
            _console.print(f"  [green]✓[/green] {role}")
        except Exception as exc:
            model = config["agents"][role].get("model", "?")
            _console.print(f"  [red]✗[/red] {role} ({model}) — {escape(_describe_error(exc))}")
            errors += 1

    tavily_key = os.getenv("TAVILY_API_KEY", "")
    if tavily_key:
        _console.print("  [green]✓[/green] TAVILY_API_KEY set")
    else:
        _console.print("  [yellow]![/yellow] TAVILY_API_KEY not set (search will fail)")

    if errors:
        _console.print(f"\n[red]{errors} error(s) found.[/red]")
        sys.exit(1)
    else:
        _console.print("\n[bold green]All checks passed.[/bold green]")


if __name__ == "__main__":
    main()
