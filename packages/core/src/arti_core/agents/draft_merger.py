from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState, SectionDraft, SectionPlan


class DraftMergerAgent(Agent):
    """Merges multiple drafts of the same section into one cohesive version.

    Used in competitive writing mode with resolution="merge".
    Takes the best parts of each draft and synthesizes them.
    """

    def __init__(
        self,
        router: ModelRouter,
        prompts_dir: str,
        section_plan: SectionPlan,
        drafts: list[SectionDraft],
        voice_guide: str,
    ):
        super().__init__("draft_merger", router, prompts_dir)
        self._section_plan = section_plan
        self._drafts = drafts
        self._voice_guide = voice_guide

    def _build_user_prompt(self) -> str:
        sp = self._section_plan
        key_points = "\n".join(f"- {p}" for p in sp.key_points)

        draft_blocks = []
        for i, draft in enumerate(self._drafts, 1):
            draft_blocks.append(f"### DRAFT {i} (writer: {draft.writer_role})\n\n{draft.content}")
        drafts_text = "\n\n---\n\n".join(draft_blocks)

        return (
            f"## SECTION: {sp.title}\n\n"
            f"Key points that must be covered:\n{key_points}\n\n"
            f"Voice guide: {self._voice_guide}\n\n"
            f"Target word count: ~{sp.estimated_words} words\n\n"
            f"## DRAFTS TO MERGE\n\n{drafts_text}\n\n"
            f"Synthesize the strongest elements from all drafts into one cohesive section. "
            f"Prioritize factual depth, readability, and voice consistency. "
            f"Write ONLY the merged section content — no commentary."
        )

    async def run(self, state: PipelineState) -> PipelineState:
        """Not used directly — use merge() instead."""
        return state

    async def merge(self) -> str:
        """Merge all drafts into a single section text."""
        user_prompt = self._build_user_prompt()
        return await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.5,
            max_tokens=8192,
        )
