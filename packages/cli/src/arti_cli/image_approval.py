"""Interactive terminal UI for image prompt review and approval."""

from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

from arti_core.state import ImagePrompt

_console = Console()

_COMMANDS = (
    "[bold]a[/bold]       — approve all & generate",
    "[bold]1 2 3[/bold]   — toggle images on/off (space-separated numbers)",
    "[bold]s [dim]<n>[/dim][/bold]   — show full prompt for image #n",
    "[bold]e [dim]<n>[/dim][/bold]   — edit prompt for image #n",
    "[bold]r[/bold]       — regenerate all ideas from scratch",
    "[bold]q[/bold]       — skip image generation entirely",
)


async def run_image_approval(
    prompts: list[ImagePrompt],
) -> list[ImagePrompt] | None:
    """Interactive image prompt approval.

    Returns:
        list[ImagePrompt] — approved (and possibly edited) prompts to generate
        None              — user wants to regenerate ideas (call agent again)
        []                — user skipped image generation
    """
    if not prompts:
        return []

    # enabled[i] tracks whether image i is selected for generation
    enabled = [True] * len(prompts)

    while True:
        _render_table(prompts, enabled)
        _render_commands()

        raw = Prompt.ask("\n[cyan]>[/cyan]").strip().lower()

        if not raw:
            continue

        if raw == "a":
            return [p for p, on in zip(prompts, enabled) if on]

        if raw == "r":
            _console.print("[dim]Regenerating image ideas...[/dim]\n")
            return None

        if raw == "q":
            _console.print("[dim]Skipping image generation.[/dim]\n")
            return []

        # show full prompt: "s 2"
        if raw.startswith("s "):
            idx = _parse_single_index(raw[2:], len(prompts))
            if idx is not None:
                p = prompts[idx]
                _console.print(
                    Panel(
                        p.prompt,
                        title=f"[bold]{p.title}[/bold]  [dim]({p.placement})[/dim]",
                        border_style="cyan",
                        padding=(1, 2),
                    )
                )
            continue

        # edit prompt: "e 2"
        if raw.startswith("e "):
            idx = _parse_single_index(raw[2:], len(prompts))
            if idx is not None:
                p = prompts[idx]
                _console.print(
                    Panel(
                        p.prompt,
                        title=f"Current prompt for [bold]{p.title}[/bold]",
                        border_style="yellow",
                        padding=(1, 2),
                    )
                )
                _console.print(
                    "[dim]Enter the new prompt (one line). Press Enter to keep current.[/dim]"
                )
                new_prompt = Prompt.ask("New prompt", default="").strip()
                if new_prompt:
                    prompts[idx] = p.model_copy(update={"prompt": new_prompt})
                    _console.print(f"[green]Updated prompt for #{idx + 1}.[/green]\n")
            continue

        # toggle numbers: "1 3" or "2"
        indices = _parse_multi_indices(raw, len(prompts))
        if indices:
            for i in indices:
                enabled[i] = not enabled[i]
                status = "[green]on[/green]" if enabled[i] else "[red]off[/red]"
                _console.print(f"  #{i + 1} toggled {status}")
            _console.print()
        else:
            _console.print("[red]Unknown command. See options above.[/red]\n")


def _render_table(prompts: list[ImagePrompt], enabled: list[bool]) -> None:
    _console.print()
    _console.print(
        Panel(
            f"[bold cyan]Image Generation Plan[/bold cyan]  "
            f"[dim]{len(prompts)} image(s) proposed[/dim]",
            border_style="cyan",
            padding=(0, 1),
        )
    )

    table = Table(show_header=True, header_style="bold magenta", show_lines=False)
    table.add_column("#", style="dim", width=3)
    table.add_column("", width=2)  # enabled checkbox
    table.add_column("Type", width=8)
    table.add_column("Title", min_width=22)
    table.add_column("Placement", min_width=18)
    table.add_column("Ratio", width=6)
    table.add_column("Prompt preview", min_width=30)

    for i, (p, on) in enumerate(zip(prompts, enabled), 1):
        check = "[green]✓[/green]" if on else "[red]✗[/red]"
        type_style = "bold" if p.type == "main" else ""
        preview = p.prompt[:60].rstrip() + ("…" if len(p.prompt) > 60 else "")
        table.add_row(
            str(i),
            check,
            Text(p.type, style=type_style),
            p.title,
            p.placement,
            p.aspect_ratio,
            f"[dim]{preview}[/dim]",
        )

    _console.print(table)


def _render_commands() -> None:
    body = "\n".join(_COMMANDS)
    _console.print(Panel(body, title="Commands", border_style="dim", padding=(0, 2)))


def _parse_single_index(raw: str, n: int) -> int | None:
    """Parse a 1-based index string like "2" → 1 (0-based). Returns None on error."""
    try:
        idx = int(raw.strip()) - 1
        if 0 <= idx < n:
            return idx
        _console.print(f"[red]Number must be between 1 and {n}.[/red]")
    except ValueError:
        _console.print("[red]Expected a number.[/red]")
    return None


def _parse_multi_indices(raw: str, n: int) -> list[int]:
    """Parse space-separated 1-based indices like "1 3" → [0, 2]."""
    result = []
    for tok in raw.split():
        try:
            idx = int(tok) - 1
            if 0 <= idx < n:
                result.append(idx)
        except ValueError:
            pass
    return result
