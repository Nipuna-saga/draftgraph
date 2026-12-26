from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState, SectionPlan


class SectionWriterAgent(Agent):
    """Writes a single article section. Handles both first draft and revision."""

    def __init__(
        self,
        role: str,  # e.g. "section_writer"
        router: ModelRouter,
        prompts_dir: str,
        section_plan: SectionPlan,
        merged_research: str,
        voice_guide: str,
        feedback: str = "",  # empty = first draft
        previous_content: str = "",  # empty = first draft
        other_sections: dict[str, str] | None = None,  # for revision context
    ):
        super().__init__(role, router, prompts_dir, prompt_name="section_writer")
        self._section_plan = section_plan
        self._merged_research = merged_research
        self._voice_guide = voice_guide
        self._feedback = feedback
        self._previous_content = previous_content
        self._other_sections = other_sections or {}

    def _build_user_prompt(self) -> str:
        sp = self._section_plan
        key_points = "\n".join(f"- {p}" for p in sp.key_points)
        today = date.today()
        date_header = (
            f"Today's date: {today.isoformat()}. Write as if this is the present moment. "
            f"Trust the research below over your training data — events you think are "
            f"'upcoming' may have already happened. Use past/present tense based on the research, not your priors.\n\n"
        )

        if self._feedback:
            # Revision mode
            other_ctx = ""
            if self._other_sections:
                parts = []
                for sid, content in self._other_sections.items():
                    parts.append(f"### {sid}\n{content.strip()}")
                other_ctx = (
                    "\n\n## FULL ARTICLE CONTEXT (read-only, for tone/flow):\n\n"
                    + "\n\n".join(parts)
                )

            return (
                f"{date_header}"
                f"## YOUR ASSIGNMENT: {sp.title}\n\n"
                f"Supervisor feedback:\n{self._feedback}\n\n"
                f"Your previous version:\n{self._previous_content}\n"
                f"{other_ctx}\n\n"
                f"## PLAN REQUIREMENTS:\n{key_points}\n\n"
                f"Voice guide: {self._voice_guide}\n\n"
                f"Target word count: ~{sp.estimated_words} words (±10%)\n\n"
                f"Write ONLY your assigned section. Address every point in the feedback."
            )
        else:
            # First draft mode
            research_excerpt = self._merged_research[:4000]
            return (
                f"{date_header}"
                f"## YOUR ASSIGNMENT: {sp.title}\n\n"
                f"Key points to cover:\n{key_points}\n\n"
                f"Voice guide: {self._voice_guide}\n\n"
                f"Target word count: ~{sp.estimated_words} words (±10%)\n\n"
                f"Research to draw from:\n{research_excerpt}\n\n"
                f"Write ONLY this section. Write natural transitions to/from adjacent sections."
            )

    async def generate(self) -> str:
        """Generate section content and return it without mutating state."""
        user_prompt = self._build_user_prompt()
        return await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.7,
            max_tokens=8192,
        )

    async def run(self, state: PipelineState) -> PipelineState:
        content = await self.generate()

        section_id = self._section_plan.id
        state.sections[section_id] = content

        version = state.current_version
        drafts_dir = Path(state.project_path) / "drafts" / f"v{version}"
        drafts_dir.mkdir(parents=True, exist_ok=True)
        (drafts_dir / f"{section_id}.md").write_text(content)

        return state
