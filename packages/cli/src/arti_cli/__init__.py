"""Interactive terminal gates for the CLI.

The pipeline core never imports this package — `arti_cli.main` builds an
Orchestrator with `gates=terminal_gates()`, the same way the web app injects
its database-backed gates.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arti_core.orchestrator import GateCallables
    from arti_core.state import PipelineState


async def _query_gate(state: PipelineState) -> PipelineState:
    from arti_cli.query_review import run_query_review

    state.search_queries = await run_query_review(state.search_queries)
    return state


async def _angle_gate(state: PipelineState) -> PipelineState | None:
    """None asks for a different set of angles (state.angle_feedback carries
    any steering text) — see handle_angle_gate."""
    from arti_cli.human_approval import run_human_approval

    return await run_human_approval(state)


async def _image_gate(state: PipelineState) -> list | None:
    """None requests regeneration."""
    from arti_cli.image_approval import run_image_approval

    return await run_image_approval(state.image_prompts)


def terminal_gates() -> GateCallables:
    from arti_core.orchestrator import GateCallables

    return GateCallables(query_gate=_query_gate, angle_gate=_angle_gate, image_gate=_image_gate)
