from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class SEOAgent(Agent):
    """Analyzes content for SEO and returns a structured report."""

    def __init__(self, router: ModelRouter, prompts_dir: str):
        super().__init__("seo_agent", router, prompts_dir)

    async def run(self, state: PipelineState) -> PipelineState:
        # Use assembled draft if available, otherwise use research + plan
        if state.assembled_draft:
            content_input = f"Article draft:\n\n{state.assembled_draft}"
        else:
            plan_summary = ""
            if state.plan:
                sections = "\n".join(
                    f"- {s.title}: {', '.join(s.key_points[:2])}" for s in state.plan.sections
                )
                plan_summary = f"Article outline:\n{sections}\n\n"
            content_input = f"{plan_summary}Research summary:\n{state.merged_research[:2000]}"

        user_prompt = (
            f"Topic: {state.topic}\n\n{content_input}\n\nProvide a complete SEO analysis as JSON."
        )

        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.3,
            max_tokens=4096,
            json_mode=True,
        )

        report = self._parse_json_dict(raw)
        state.seo_report = report

        seo_dir = Path(state.project_path) / "seo"
        seo_dir.mkdir(parents=True, exist_ok=True)
        (seo_dir / "seo_report.json").write_text(json.dumps(report, indent=2))

        return state
