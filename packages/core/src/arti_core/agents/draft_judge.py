from __future__ import annotations

from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState, SectionDraft, SectionPlan


class DraftJudgeAgent(Agent):
    """Scores multiple drafts of the same section and picks the best one.

    Used in competitive writing mode with resolution="judge".
    Returns the winning draft's writer_role and scores for all drafts.
    """

    def __init__(
        self,
        router: ModelRouter,
        prompts_dir: str,
        section_plan: SectionPlan,
        drafts: list[SectionDraft],
        voice_guide: str,
    ):
        super().__init__("draft_judge", router, prompts_dir)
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
            f"## DRAFTS TO EVALUATE\n\n{drafts_text}\n\n"
            f"Score each draft 0-10 on: plan_adherence, quality, voice_match, readability.\n"
            f"Return JSON: {{"
            f'"rankings": [{{"writer_role": "...", "score": 8.5, "strengths": "...", "weaknesses": "..."}}, ...], '
            f'"winner": "writer_role_of_best_draft"'
            f"}}"
        )

    async def run(self, state: PipelineState) -> PipelineState:
        """Not used directly — use judge() instead."""
        return state

    async def judge(self) -> dict:
        """Score all drafts and return the result dict with rankings and winner.

        Returns:
            {"rankings": [{"writer_role": str, "score": float, ...}, ...],
             "winner": str}
        """
        user_prompt = self._build_user_prompt()
        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=8192,
            json_mode=True,
        )
        result = self._parse_json_dict(raw)

        # Ensure winner is present
        if "winner" not in result and result.get("rankings"):
            best = max(result["rankings"], key=lambda r: r.get("score", 0))
            result["winner"] = best["writer_role"]

        return result
