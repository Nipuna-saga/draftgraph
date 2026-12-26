"""Interactive terminal UI for article angle selection."""

from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from arti_core.state import PipelineState

_console = Console()


async def run_human_approval(state: PipelineState) -> PipelineState | None:
    """Display proposed angles and let the user choose one, or ask for a
    different set entirely.

    Sets state.chosen_angle_id and returns updated state, or returns None to
    request fresh angles — optionally recording state.angle_feedback with
    whatever steering text the user gives, read by the next propose_angles
    call.
    """
    angles = state.proposed_angles
    if not angles:
        raise ValueError("No angles proposed — run PlannerAgent first.")

    _console.print()
    _console.print(
        Panel(
            "[bold cyan]Article Angle Selection[/bold cyan]\n"
            "Choose the angle (editorial direction) for the article, "
            "or [bold]r[/bold] for a different set.",
            border_style="cyan",
        )
    )

    _print_angles(angles)

    while True:
        raw = Prompt.ask(f"\nChoose angle [1-{len(angles)}], or 'r' to regenerate", default="1")
        raw = raw.strip().lower()

        if raw == "r":
            hint = Prompt.ask(
                "[dim]What should the new angles focus on instead? "
                "(optional, press Enter to skip)[/dim]",
                default="",
            ).strip()
            state.angle_feedback = hint or None
            _console.print("[dim]Regenerating angles...[/dim]\n")
            return None

        try:
            choice_num = int(raw)
            if 1 <= choice_num <= len(angles):
                break
            _console.print(f"[red]Enter a number between 1 and {len(angles)}, or 'r'.[/red]")
        except ValueError:
            _console.print("[red]Please enter a number, or 'r'.[/red]")

    chosen = angles[choice_num - 1]
    state.chosen_angle_id = chosen.id

    _console.print(
        f"\n[bold green]Selected:[/bold green] {chosen.title}\n[dim]{chosen.description}[/dim]\n"
    )
    return state


def _print_angles(angles: list) -> None:
    table = Table(show_header=True, header_style="bold magenta", show_lines=True)
    table.add_column("#", style="dim", width=3)
    table.add_column("Title", min_width=20)
    table.add_column("Audience", min_width=15)
    table.add_column("Tone", min_width=10)
    table.add_column("Description")

    for i, a in enumerate(angles, 1):
        table.add_row(
            str(i),
            f"[bold]{a.title}[/bold]",
            a.target_audience,
            a.tone,
            a.description,
        )
    _console.print(table)
