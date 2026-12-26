from __future__ import annotations

from openai import AsyncOpenAI

from .base import LLMProvider


class OpenAIProvider(LLMProvider):
    """GPT API wrapper using the OpenAI Chat Completions API."""

    def __init__(self, model: str, api_key: str | None = None):
        self.model = model
        self._client = AsyncOpenAI(api_key=api_key)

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
            "max_completion_tokens": max_tokens,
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
        if not content:
            finish = response.choices[0].finish_reason
            raise ValueError(
                f"OpenAI returned empty content (finish_reason={finish}). "
                "The request may have been content-filtered or the model refused."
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
