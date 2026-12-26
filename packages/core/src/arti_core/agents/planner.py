from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.state import AngleOption, ArticlePlan, SectionPlan

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState

logger = logging.getLogger(__name__)


class PlannerAgent(Agent):
    """Two-step agent: proposes angles, then builds a full article plan."""

    def __init__(self, router: ModelRouter, prompts_dir: str, role_override: str | None = None):
        role = role_override or "planner"
        super().__init__(role, router, prompts_dir, prompt_name="planner")

    async def propose_angles(self, state: PipelineState) -> list[AngleOption]:
        """Step 1: Generate 3 distinct angles for the article.

        If the human rejected a previous set (angle_gate returning None to
        signal "different angles, please"), state.angle_feedback carries their
        steering text — read here, then the caller clears it so it can't
        silently leak into an unrelated later round.
        """
        word_count = state.preferences.get("word_count", 1200)
        style = state.preferences.get("style", "informative")

        feedback_line = ""
        if state.angle_feedback:
            feedback_line = (
                f"\nThe user rejected a previous set of angles and asked for "
                f"something different. Their guidance: {state.angle_feedback}\n"
            )

        user_prompt = (
            f"Topic: {state.topic}\n"
            f"Target word count: {word_count}\n"
            f"Desired style: {style}\n"
            f"{feedback_line}\n"
            f"Research summary:\n{state.merged_research[:3000]}\n\n"
            f"Propose exactly 3 distinct article angles as a JSON array.\n"
            f'Format: [{{"id": 1, "title": "...", "description": "...", '
            f'"target_audience": "...", "tone": "..."}}]'
        )

        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.7,
            json_mode=True,
        )

        data = self._parse_json(raw)
        # Handle both bare array and wrapped {"angles": [...]}
        if isinstance(data, list):
            angles_data = data
        else:
            angles_data = data.get("angles", data.get("options", []))

        angles = [AngleOption(**a) for a in angles_data]
        state.proposed_angles = angles

        plan_dir = Path(state.project_path) / "plan"
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "angles.json").write_text(
            json.dumps([a.model_dump() for a in angles], indent=2)
        )

        return angles

    async def build_plan(self, state: PipelineState, chosen_angle: AngleOption) -> ArticlePlan:
        """Step 2: Build full ArticlePlan from the chosen angle."""
        word_count = state.preferences.get("word_count", 1200)

        user_prompt = (
            f"Topic: {state.topic}\n"
            f"Chosen angle: {chosen_angle.title}\n"
            f"Angle description: {chosen_angle.description}\n"
            f"Target audience: {chosen_angle.target_audience}\n"
            f"Tone: {chosen_angle.tone}\n"
            f"Total target words: {word_count}\n\n"
            f"Research summary:\n{state.merged_research[:4000]}\n\n"
            f"Build a detailed article plan. Return JSON with this structure:\n"
            f'{{"chosen_angle": {{...}}, "headline_options": [...], '
            f'"sections": [{{"id": "section_0_intro", "title": "...", '
            f'"key_points": [...], "estimated_words": N}}], '
            f'"voice_guide": "...", "total_target_words": N}}'
        )

        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.6,
            max_tokens=3000,
            json_mode=True,
        )

        data = self._parse_json_dict(raw)
        # Inject the chosen_angle if not present in response
        if "chosen_angle" not in data:
            data["chosen_angle"] = chosen_angle.model_dump()
        # Ensure id is always set (LLMs sometimes omit it)
        data["chosen_angle"].setdefault("id", chosen_angle.id)

        # Build SectionPlan objects. The model occasionally drops key_points
        # or estimated_words for one section in an otherwise well-formed
        # plan — fill in a safe default rather than failing the whole job
        # over one incomplete section (every consumer treats key_points as
        # optional guidance and estimated_words as an approximate target).
        raw_sections = data["sections"]
        target_words = data.get("total_target_words", word_count)
        fallback_words = target_words // len(raw_sections) if raw_sections else target_words
        sections = []
        for s in raw_sections:
            if "key_points" not in s or "estimated_words" not in s:
                logger.warning(
                    "Planner omitted %s for section %r — filling in a default",
                    " and ".join(f for f in ("key_points", "estimated_words") if f not in s),
                    s.get("id", "<no id>"),
                )
            s.setdefault("key_points", [])
            s.setdefault("estimated_words", fallback_words)
            sections.append(SectionPlan(**s))
        plan = ArticlePlan(
            chosen_angle=AngleOption(**data["chosen_angle"]),
            headline_options=data["headline_options"],
            sections=sections,
            voice_guide=data["voice_guide"],
            total_target_words=data["total_target_words"],
        )

        state.plan = plan
        state.chosen_angle_id = chosen_angle.id

        plan_dir = Path(state.project_path) / "plan"
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "chosen_plan.json").write_text(plan.model_dump_json(indent=2))

        return plan

    async def run(self, state: PipelineState) -> PipelineState:
        """Convenience: propose angles only. Orchestrator calls build_plan() separately."""
        await self.propose_angles(state)
        return state
