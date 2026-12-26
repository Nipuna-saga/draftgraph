from __future__ import annotations

import asyncio
import logging

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from .base import LLMProvider

logger = logging.getLogger(__name__)

_RETRIES = 5
_BASE_WAIT = 30.0
_MAX_WAIT = 120.0
_RETRYABLE_CODES = {503, 429, 500}

# Allow all categories through — this pipeline analyses article drafts, not
# user-generated content, so blocking legitimate text is counterproductive.
_SAFETY_SETTINGS = [
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        threshold=types.HarmBlockThreshold.OFF,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        threshold=types.HarmBlockThreshold.OFF,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        threshold=types.HarmBlockThreshold.OFF,
    ),
    types.SafetySetting(
        category=types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        threshold=types.HarmBlockThreshold.OFF,
    ),
]


class GoogleProvider(LLMProvider):
    """Gemini API wrapper using the google-genai SDK."""

    def __init__(self, model: str, api_key: str | None = None):
        self.model = model
        self._client = genai.Client(api_key=api_key)

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        config_kwargs: dict = {
            "system_instruction": system_prompt,
            "temperature": temperature,
            "max_output_tokens": max_tokens,
            "safety_settings": _SAFETY_SETTINGS,
        }
        if json_mode:
            config_kwargs["response_mime_type"] = "application/json"

        last_exc: Exception | None = None
        for attempt in range(1, _RETRIES + 1):
            try:
                response = await self._client.aio.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                )
                break  # success
            except (genai_errors.ServerError, genai_errors.ClientError) as exc:
                if exc.code in _RETRYABLE_CODES:
                    last_exc = exc
                    wait = min(_BASE_WAIT * attempt, _MAX_WAIT)
                    from datetime import datetime

                    ts = datetime.now().strftime("%H:%M:%S")
                    msg = f"[dim]{ts}[/dim]   [yellow]⏳ Gemini {exc.code} — attempt {attempt}/{_RETRIES}, retrying in {wait:.0f}s...[/yellow]"
                    try:
                        from rich.console import Console

                        Console().print(msg)
                    except Exception:
                        logger.warning(
                            "Gemini %d (attempt %d/%d). Waiting %.0fs...",
                            exc.code,
                            attempt,
                            _RETRIES,
                            wait,
                        )
                    await asyncio.sleep(wait)
                else:
                    raise
        else:
            raise last_exc  # type: ignore[misc]

        if response.usage_metadata:
            self._record_usage(
                response.usage_metadata.prompt_token_count or 0,
                response.usage_metadata.candidates_token_count or 0,
            )

        # response.text raises when finish_reason != STOP (MAX_TOKENS, SAFETY, etc.)
        # Always extract text directly from candidates first.
        text = None
        finish = None
        if response.candidates:
            candidate = response.candidates[0]
            finish = candidate.finish_reason
            try:
                # Collect all text parts (handles multi-part responses)
                content_parts = candidate.content.parts if candidate.content else None
                parts = [p.text for p in content_parts or [] if hasattr(p, "text") and p.text]
                text = "".join(parts) or None
            except Exception:
                logger.debug("Could not extract text from candidate parts")

        if not text:
            # Last resort: try the convenience property
            try:
                text = response.text
            except Exception:
                logger.debug("response.text convenience property unavailable")

        if not text:
            raise ValueError(
                f"Gemini ({self.model}) returned empty response "
                f"(finish_reason={finish}). Check safety settings or prompt."
            )
        return text

    async def validate(self) -> bool:
        try:
            await self._client.aio.models.generate_content(
                model=self.model,
                contents="hi",
                config=types.GenerateContentConfig(max_output_tokens=1),
            )
            return True
        except Exception:
            return False

    def estimate_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)
