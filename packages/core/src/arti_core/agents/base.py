from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter
    from arti_core.state import PipelineState


class Agent(ABC):
    """Abstract base for all pipeline agents."""

    def __init__(
        self,
        role: str,
        router: ModelRouter,
        prompts_dir: str,
        prompt_name: str | None = None,
    ):
        self.role = role
        self.router = router
        self._prompt_name = prompt_name or role
        self.system_prompt = self._load_prompt(prompts_dir)
        self.provider = router.get_provider(role)
        self.model = router.get_model(role)

    def _load_prompt(self, prompts_dir: str) -> str:
        path = Path(prompts_dir) / f"{self._prompt_name}.txt"
        if not path.exists():
            raise FileNotFoundError(f"Prompt file not found: {path}")
        return path.read_text().strip()

    @abstractmethod
    async def run(self, state: PipelineState) -> PipelineState:
        """Execute this agent's task, return updated state."""

    @staticmethod
    def _parse_json(text: str | None) -> dict | list:
        """Parse JSON from LLM output robustly.

        Handles:
        - Markdown fences (```json ... ```)
        - Preamble/postamble text around the JSON
        - Truncated JSON (hit max_tokens) — raises a clear error
        """
        if not text:
            raise ValueError("Provider returned empty/None response")
        text = text.strip()

        # Strip markdown fences
        if text.startswith("```"):
            lines = text.splitlines()
            start = 1
            end = len(lines) - 1 if lines[-1].strip() == "```" else len(lines)
            text = "\n".join(lines[start:end]).strip()

        # Try direct parse first
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Extract the outermost {...} or [...] block (handles surrounding prose)
        for pattern in (r"\{[\s\S]*\}", r"\[[\s\S]*\]"):
            match = re.search(pattern, text)
            if match:
                candidate = match.group(0)
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    pass

        raise json.JSONDecodeError(
            "Could not extract valid JSON from response. "
            "The output may have been truncated (increase max_tokens) "
            f"or the model returned non-JSON text:\n{text[:300]}",
            text,
            0,
        )

    @classmethod
    def _parse_json_dict(cls, text: str | None) -> dict:
        """Like _parse_json, but narrows to dict — for callers that only ever
        expect a JSON object. Raises ValueError if the model returned a bare
        array instead (callers that need to handle both use _parse_json)."""
        data = cls._parse_json(text)
        if not isinstance(data, dict):
            raise ValueError(f"Expected a JSON object, got {type(data).__name__}: {data!r:.300}")
        return data
