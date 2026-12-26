"""Interactive terminal UI for reviewing/editing search queries."""

from __future__ import annotations

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

_console = Console()


async def run_query_review(queries: list[str]) -> list[str]:
    """Display generated queries and let the user add/remove before searching.

    Returns the approved list of queries.
    """
    queries = list(queries)  # copy so we don't mutate caller's list

    _console.print()
    _console.print(
        Panel(
            "[bold cyan]Query Review[/bold cyan]\n"
            "Review the search queries the planner generated.\n"
            "You can add new queries or remove existing ones before the search runs.",
            border_style="cyan",
        )
    )

    while True:
        _print_queries(queries)
        _console.print(
            "\n[bold]Options:[/bold] "
            "[cyan]a[/cyan]=add  [cyan]r[/cyan]=remove  [cyan]done[/cyan]=proceed\n"
        )
        choice = Prompt.ask("Action", default="done").strip().lower()

        if choice in ("done", "d", ""):
            if not queries:
                _console.print("[red]You must have at least one query.[/red]")
                continue
            break

        elif choice in ("a", "add"):
            new_q = Prompt.ask("New query").strip()
            if new_q and new_q not in queries:
                queries.append(new_q)
                _console.print(f"[green]Added:[/green] {new_q}")
            elif new_q in queries:
                _console.print("[yellow]Already in the list.[/yellow]")

        elif choice in ("r", "remove"):
            idx_str = Prompt.ask("Remove query number").strip()
            try:
                idx = int(idx_str) - 1
                if 0 <= idx < len(queries):
                    removed = queries.pop(idx)
                    _console.print(f"[red]Removed:[/red] {removed}")
                else:
                    _console.print("[red]Invalid number.[/red]")
            except ValueError:
                _console.print("[red]Please enter a number.[/red]")

        else:
            _console.print("[yellow]Unknown option — try a, r, or done.[/yellow]")

    _console.print(f"\n[bold green]Proceeding with {len(queries)} queries.[/bold green]")
    return queries


def _print_queries(queries: list[str]) -> None:
    table = Table(show_header=True, header_style="bold magenta")
    table.add_column("#", style="dim", width=4)
    table.add_column("Query")
    for i, q in enumerate(queries, 1):
        table.add_row(str(i), q)
    _console.print(table)
