from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from arti_core.state import SupervisorVerdict

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class SupervisorAgent(Agent):
    """Reviews the assembled draft against the plan, scoring each section 0-10."""

    def __init__(
        self,
        role: str,  # e.g. "supervisor_1"
        supervisor_id: str,  # short label, e.g. "claude" or "gemini"
        router: ModelRouter,
        prompts_dir: str,
    ):
        super().__init__(role, router, prompts_dir, prompt_name="supervisor")
        self.supervisor_id = supervisor_id

    async def run(self, state: PipelineState) -> PipelineState:
        plan_json = state.plan.model_dump_json(indent=2) if state.plan else "{}"
        seo_json = json.dumps(state.seo_report, indent=2) if state.seo_report else "{}"

        user_prompt = (
            f"Review the following article draft.\n\n"
            f"## Article Plan\n{plan_json}\n\n"
            f"## SEO Report\n{seo_json}\n\n"
            f"## Article Draft\n{state.assembled_draft}\n\n"
            f"Score and review each section. Return JSON only."
        )

        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.2,
            max_tokens=8192,
            json_mode=True,
        )

        data = self._parse_json_dict(raw)
        verdicts = self._parse_verdicts(data)

        state.supervisor_verdicts.extend(verdicts)

        version = state.current_version
        reviews_dir = Path(state.project_path) / "reviews"
        reviews_dir.mkdir(parents=True, exist_ok=True)
        (reviews_dir / f"v{version}_supervisor_{self.supervisor_id}.json").write_text(
            json.dumps(data, indent=2)
        )

        return state

    def _parse_verdicts(self, data: dict) -> list[SupervisorVerdict]:
        verdicts = []
        for s in data.get("sections", []):
            verdicts.append(
                SupervisorVerdict(
                    supervisor_id=self.supervisor_id,
                    section_id=s["section_id"],
                    score=float(s.get("overall_score", s.get("score", 0))),
                    verdict=s.get("verdict", "revise"),
                    feedback=s.get("feedback", ""),
                    plan_adherence=s.get("scores", {}).get("plan_adherence", 0) >= 7,
                )
            )
        return verdicts
