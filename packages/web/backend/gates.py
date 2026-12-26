"""Database-backed human gates for web mode.

The CLI answers gates with interactive terminal prompts inside the running
process. Here, nobody is at a terminal: each callable looks for an answer
already recorded in the `gates` table; if there is one it consumes it and
proceeds, otherwise it records a pending gate and raises `TaskParked`, which
stops the graph cleanly and marks the job AWAITING_INPUT. The API resolves the
gate when the user answers, then resumes the job — the re-run gate task finds
the answer waiting. See docs/productionization_plan.md §4 in the pipeline repo.

Answer shapes (what POST /jobs/{id}/gate accepts):
    query:  {"queries": ["...", ...]}
    angle:  {"angle_id": 2}
            {"action": "regenerate", "hint": "focus on cost of living, not AI"}
    image:  {"action": "approve", "prompts": [<ImagePrompt>, ...]}
            {"action": "skip"}
            {"action": "regenerate"}
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.state import ImagePrompt
from arti_core.tasks.scheduler import TaskParked

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry
    from arti_core.state import PipelineState


class DatabaseGates:
    """The three gate callables for one job, wired into Orchestrator(gates=...)."""

    def __init__(self, registry: JobRegistry, job_id: str):
        self._registry = registry
        self._job_id = job_id

    async def _answer_or_park(self, kind: GateKind, payload: dict) -> dict:
        """Consume the waiting answer for this gate, or park the job.

        Consuming immediately (before acting on the answer) means a crash
        mid-action re-parks with a fresh gate rather than replaying the answer —
        the safe failure mode, since every answer is a paid LLM decision at most,
        never a lost one: the user just gets asked again.
        """
        resolved = await self._registry.find_gate(self._job_id, kind, GateStatus.RESOLVED)
        if resolved is not None and resolved.answer is not None:
            await self._registry.consume_gate(resolved.id)
            return resolved.answer

        # Don't stack a duplicate prompt if the job is re-run while still parked;
        # refresh the payload instead so the UI renders current data.
        pending = await self._registry.find_gate(self._job_id, kind, GateStatus.PENDING)
        if pending is None:
            await self._registry.create_gate(self._job_id, kind, payload)
        raise TaskParked

    async def query_gate(self, state: PipelineState) -> PipelineState:
        answer = await self._answer_or_park(GateKind.QUERY, {"queries": state.search_queries})
        queries = answer.get("queries")
        if queries:
            state.search_queries = [str(q) for q in queries]
        return state

    async def angle_gate(self, state: PipelineState) -> PipelineState | None:
        answer = await self._answer_or_park(
            GateKind.ANGLE,
            {"angles": [a.model_dump() for a in state.proposed_angles]},
        )
        if answer.get("action") == "regenerate":
            state.angle_feedback = answer.get("hint") or None
            return None

        angle_id = int(answer["angle_id"])
        if not any(a.id == angle_id for a in state.proposed_angles):
            # Stale or bad answer (e.g. against a regenerated set): park again
            # with a fresh prompt rather than building a plan on a ghost angle.
            await self._registry.create_gate(
                self._job_id,
                GateKind.ANGLE,
                {"angles": [a.model_dump() for a in state.proposed_angles]},
            )
            raise TaskParked
        state.chosen_angle_id = angle_id
        return state

    async def image_gate(self, state: PipelineState) -> list[ImagePrompt] | None:
        answer = await self._answer_or_park(
            GateKind.IMAGE,
            {"prompts": [p.model_dump() for p in state.image_prompts]},
        )
        action = answer.get("action", "approve")
        if action == "regenerate":
            return None
        if action == "skip":
            return []
        prompts = answer.get("prompts")
        if prompts is None:
            # Plain approval without edits.
            return state.image_prompts
        return [ImagePrompt.model_validate(p) for p in prompts]
