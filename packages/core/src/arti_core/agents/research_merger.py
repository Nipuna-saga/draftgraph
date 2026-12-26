from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class ResearchMergerAgent(Agent):
    """Merges 3 researchers' notes into one deduplicated, cross-verified document."""

    def __init__(self, router: ModelRouter, prompts_dir: str):
        super().__init__("research_merger", router, prompts_dir)

    async def run(self, state: PipelineState) -> PipelineState:
        # A safety cap, above what a researcher's max_tokens normally produces:
        # cutting real notes here drops whole subtopics from the article.
        _MAX_PER_RESEARCHER = 40_000
        sections = []
        for provider_name, notes in state.raw_research.items():
            if not notes:
                continue
            truncated = notes[:_MAX_PER_RESEARCHER]
            sections.append(f"## Researcher: {provider_name}\n\n{truncated}")
        combined = "\n\n---\n\n".join(sections)

        user_prompt = (
            f"Topic: {state.topic}\n\n"
            f"Merge the following research notes from {len(state.raw_research)} "
            f"researchers into one authoritative document:\n\n"
            f"{combined}"
        )

        merged = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=12_000,  # headroom: the prompt asks for far less
        )

        state.merged_research = merged

        research_dir = Path(state.project_path) / "research"
        research_dir.mkdir(parents=True, exist_ok=True)
        (research_dir / "merged.md").write_text(merged)

        return state
