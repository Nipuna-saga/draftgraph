from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from .base import Agent

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class QueryPlannerAgent(Agent):
    """Generates 5-10 targeted search queries for a given topic."""

    def __init__(self, router: ModelRouter, prompts_dir: str):
        super().__init__("query_planner", router, prompts_dir)

    async def run(self, state: PipelineState) -> PipelineState:
        style = state.preferences.get("style", "informative")
        word_count = state.preferences.get("word_count", 1200)
        today = date.today()

        user_prompt = (
            f"Today's date: {today.isoformat()} (current year: {today.year})\n"
            f"Topic: {state.topic}\n"
            f"Article style: {style}\n"
            f"Target word count: {word_count}\n\n"
            f"Generate 5-10 search queries to thoroughly research this topic. "
            f"IMPORTANT: For any time-sensitive queries, use the current year "
            f"({today.year}) — do NOT rely on your training data cutoff. "
            f"Events that were 'upcoming' in your training may have already happened."
        )

        raw = await self.provider.complete(
            system_prompt=self.system_prompt,
            user_prompt=user_prompt,
            temperature=0.5,
            json_mode=True,
        )

        data = self._parse_json_dict(raw)
        queries: list[str] = data["queries"]

        state.search_queries = queries

        # Save to disk
        plan_dir = Path(state.project_path) / "plan"
        plan_dir.mkdir(parents=True, exist_ok=True)
        (plan_dir / "search_queries.json").write_text(json.dumps({"queries": queries}, indent=2))

        return state
