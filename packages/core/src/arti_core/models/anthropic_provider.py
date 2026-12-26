from __future__ import annotations

import asyncio
import logging

import anthropic

from .base import LLMProvider

logger = logging.getLogger(__name__)

_JSON_HINT = "\n\nRespond in JSON format only. No markdown, no backticks, no preamble."

# Backoff config for rate-limit retries
_RATE_LIMIT_RETRIES = 5
_RATE_LIMIT_BASE_WAIT = 60.0  # default wait when no retry-after header
_RATE_LIMIT_MAX_WAIT = 120.0


class AnthropicProvider(LLMProvider):
    """Claude API wrapper using the Anthropic Messages API."""

    def __init__(self, model: str, api_key: str | None = None):
        self.model = model
        self._client = anthropic.AsyncAnthropic(api_key=api_key)

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        # `temperature` is accepted for the LLMProvider interface but not
        # sent: Anthropic deprecated sampling parameters (newer models began
        # 400ing on them), and SDK 1.x removed them from messages.create()
        # altogether — passing one is a TypeError before any request is made.
        del temperature
        system = system_prompt + _JSON_HINT if json_mode else system_prompt
        last_exc: Exception | None = None
        for attempt in range(1, _RATE_LIMIT_RETRIES + 1):
            try:
                response = await self._client.messages.create(
                    model=self.model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=[{"role": "user", "content": user_prompt}],
                )
                self._record_usage(
                    response.usage.input_tokens,
                    response.usage.output_tokens,
                )
                # Extended-thinking responses put one or more ThinkingBlocks
                # ahead of the actual answer rather than at content[0].
                # Concatenate every text block rather than assuming there's
                # exactly one.
                text_blocks = [
                    block
                    for block in response.content
                    if isinstance(block, anthropic.types.TextBlock)
                ]
                if not text_blocks:
                    raise TypeError(
                        "No text block in response content: "
                        f"{[type(b).__name__ for b in response.content]}"
                    )
                return "".join(block.text for block in text_blocks)
            except anthropic.RateLimitError as exc:
                last_exc = exc
                wait = self._retry_wait(exc, attempt)
                self._rich_warn(
                    f"Anthropic rate limit — attempt {attempt}/{_RATE_LIMIT_RETRIES}, retrying in {wait:.0f}s..."
                )
                await asyncio.sleep(wait)
            except anthropic.APIStatusError as exc:
                if exc.status_code == 529:  # overloaded
                    last_exc = exc
                    wait = min(_RATE_LIMIT_BASE_WAIT, _RATE_LIMIT_MAX_WAIT)
                    self._rich_warn(
                        f"Anthropic overloaded — attempt {attempt}/{_RATE_LIMIT_RETRIES}, retrying in {wait:.0f}s..."
                    )
                    await asyncio.sleep(wait)
                else:
                    raise
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Retry loop exited without a recorded exception")

    async def validate(self) -> bool:
        try:
            await self._client.messages.create(
                model=self.model,
                max_tokens=1,
                messages=[{"role": "user", "content": "hi"}],
            )
            return True
        except Exception:
            return False

    @staticmethod
    def _rich_warn(msg: str) -> None:
        from datetime import datetime

        ts = datetime.now().strftime("%H:%M:%S")
        try:
            from rich.console import Console

            Console().print(f"[dim]{ts}[/dim]   [yellow]⏳ {msg}[/yellow]")
        except Exception:
            logger.warning(msg)

    @staticmethod
    def _retry_wait(exc: anthropic.RateLimitError, attempt: int) -> float:
        """Return seconds to wait: use retry-after header if present, else backoff."""
        try:
            header = exc.response.headers.get("retry-after") or exc.response.headers.get(
                "x-ratelimit-reset-tokens"
            )
            if header:
                return min(float(header), _RATE_LIMIT_MAX_WAIT)
        except Exception:
            logger.debug("Could not parse retry-after header from rate limit response")
        return min(_RATE_LIMIT_BASE_WAIT * attempt, _RATE_LIMIT_MAX_WAIT)

    def estimate_tokens(self, text: str) -> int:
        # ~4 chars per token is a reliable rough estimate for English text
        return max(1, len(text) // 4)
