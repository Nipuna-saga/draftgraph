from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.base import ResearchContext
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class ResearcherAgent(Agent):
    """Synthesizes Tavily-fetched content into structured research notes.

    All researcher instances receive the SAME source material. Diversity
    comes from each LLM's unique analytical perspective.
    """

    def __init__(
        self,
        role: str,  # e.g. "researcher_1"
        provider_name: str,  # key for state.raw_research (e.g. "anthropic")
        router: ModelRouter,
        prompts_dir: str,
        research_context: ResearchContext,
    ):
        super().__init__(role, router, prompts_dir, prompt_name="researcher")
        self.provider_name = provider_name
        self._research_context = research_context

    # ~20K chars ≈ 5K tokens; keeps each researcher call well under 10K input tokens
    _MAX_CONTENT_CHARS = 20_000

    async def run(self, state: PipelineState) -> PipelineState:
        source_count = len(self._research_context.sources)
        content = self._research_context.raw_content[: self._MAX_CONTENT_CHARS]

        user_prompt = (
            f"Topic: {state.topic}\n\n"
            f"Analyze the following {source_count} sources and produce "
            f"comprehensive, structured research notes:\n\n"
            f"{content}"
        )

        notes = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=8192,
        )

        state.raw_research[self.provider_name] = notes

        # Save to disk
        research_dir = Path(state.project_path) / "research"
        research_dir.mkdir(parents=True, exist_ok=True)
        (research_dir / f"{self.provider_name}_synthesis.md").write_text(notes)

        return state
