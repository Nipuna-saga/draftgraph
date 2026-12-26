"""Tests for LLMProvider's shared usage-tracking and the not-yet-implemented
complete_with_search stub — these live in the base class but are only ever
exercised through concrete provider subclasses, which are excluded from
coverage (network-bound). Tested here via a minimal concrete stub."""

from __future__ import annotations

import pytest

from arti_core.models.base import LLMProvider


class _StubProvider(LLMProvider):
    def __init__(self):
        self._input_tokens = 0
        self._output_tokens = 0
        self._calls = 0

    async def complete(
        self, system_prompt, user_prompt, temperature=0.7, max_tokens=4096, json_mode=False
    ):
        return "ok"

    async def validate(self) -> None:
        return None

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 4


class TestUsageTracking:
    def test_usage_starts_at_zero(self):
        provider = _StubProvider()
        assert provider.usage == {"input": 0, "output": 0, "total": 0, "calls": 0}

    def test_record_usage_accumulates_across_calls(self):
        provider = _StubProvider()
        provider._record_usage(100, 50)
        provider._record_usage(200, 75)
        usage = provider.usage
        assert usage["input"] == 300
        assert usage["output"] == 125
        assert usage["total"] == 425
        assert usage["calls"] == 2


class TestCompleteWithSearch:
    async def test_raises_not_implemented(self):
        provider = _StubProvider()
        with pytest.raises(NotImplementedError, match="not yet implemented"):
            await provider.complete_with_search("sys", "user")
