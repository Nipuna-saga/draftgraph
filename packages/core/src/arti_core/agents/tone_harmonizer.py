from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class ToneHarmonizerAgent(Agent):
    """Single final pass to unify voice across all sections."""

    def __init__(self, router: ModelRouter, prompts_dir: str):
        super().__init__("tone_harmonizer", router, prompts_dir)

    async def run(self, state: PipelineState) -> PipelineState:
        voice_guide = state.plan.voice_guide if state.plan else ""

        user_prompt = (
            f"Voice guide: {voice_guide}\n\nArticle to harmonize:\n\n{state.assembled_draft}"
        )

        polished = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.4,
            max_tokens=8192,
        )

        state.final_article = polished

        final_dir = Path(state.project_path) / "final"
        final_dir.mkdir(parents=True, exist_ok=True)
        (final_dir / "article.md").write_text(polished)

        return state
