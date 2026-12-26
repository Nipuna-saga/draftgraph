from __future__ import annotations

import os

from openai import AsyncOpenAI

from .base import LLMProvider

_BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterProvider(LLMProvider):
    """OpenRouter — a unified, OpenAI-compatible gateway to many providers'
    models (Anthropic, OpenAI, Google, and more) behind one API key.

    `model` must be OpenRouter's own id format, e.g. "anthropic/claude-sonnet-4.6"
    — not a bare model name. Admin-configurable per role (see
    arti_core/jobs/registry.py's model_settings table); the id an admin picks from
    OpenRouter's /models catalog is exactly what's passed through here.

    API key env var: OPENROUTER_API_KEY
    """

    def __init__(self, model: str, api_key: str | None = None):
        self.model = model
        self._client = AsyncOpenAI(
            api_key=api_key or os.getenv("OPENROUTER_API_KEY"),
            base_url=_BASE_URL,
        )

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        kwargs: dict = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        response = await self._client.chat.completions.create(**kwargs)
        if response.usage:
            self._record_usage(response.usage.prompt_tokens, response.usage.completion_tokens)
        content = response.choices[0].message.content
        if content is None:
            # Seen with reasoning models that spend their whole max_tokens
            # budget on internal reasoning and leave the final answer empty
            # — raise clearly here rather than letting a bare None surface
            # as a cryptic downstream error (e.g. Path.write_text(None)).
            finish_reason = response.choices[0].finish_reason
            raise ValueError(
                f"{self.model} returned no content (finish_reason={finish_reason!r}) "
                "— likely ran out of max_tokens during reasoning"
            )
        return content

    async def validate(self) -> bool:
        try:
            await self._client.chat.completions.create(
                model=self.model,
                max_tokens=1,
                messages=[{"role": "user", "content": "hi"}],
            )
            return True
        except Exception:
            return False

    def estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)
