"""Tests for OpenRouterProvider (arti_core/models/openrouter_provider.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_core.models.openrouter_provider import OpenRouterProvider, _BASE_URL


@pytest.fixture
def mock_client():
    with patch("arti_core.models.openrouter_provider.AsyncOpenAI") as mock_cls:
        client = MagicMock()
        client.chat.completions.create = AsyncMock()
        mock_cls.return_value = client
        yield mock_cls, client


def _response(content: str, prompt_tokens: int = 10, completion_tokens: int = 5):
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content=content), finish_reason="stop")]
    resp.usage = MagicMock(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return resp


class TestConstruction:
    def test_points_at_openrouters_base_url(self, mock_client):
        mock_cls, _client = mock_client
        OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")
        mock_cls.assert_called_once_with(api_key="k", base_url=_BASE_URL)

    def test_falls_back_to_env_var_when_no_key_passed(self, mock_client, monkeypatch):
        mock_cls, _client = mock_client
        monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
        OpenRouterProvider(model="anthropic/claude-sonnet-4.6")
        mock_cls.assert_called_once_with(api_key="from-env", base_url=_BASE_URL)


class TestComplete:
    async def test_returns_content_and_records_usage(self, mock_client):
        _mock_cls, client = mock_client
        client.chat.completions.create.return_value = _response("hello")
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "hello"
        assert provider.usage == {"input": 10, "output": 5, "total": 15, "calls": 1}

    async def test_passes_model_and_messages(self, mock_client):
        _mock_cls, client = mock_client
        client.chat.completions.create.return_value = _response("hi")
        provider = OpenRouterProvider(model="google/gemini-2.5-pro", api_key="k")

        await provider.complete(
            system_prompt="sys", user_prompt="user", temperature=0.2, max_tokens=100
        )

        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["model"] == "google/gemini-2.5-pro"
        assert kwargs["temperature"] == 0.2
        assert kwargs["max_tokens"] == 100
        assert kwargs["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "user"},
        ]
        assert "response_format" not in kwargs

    async def test_json_mode_sets_response_format(self, mock_client):
        _mock_cls, client = mock_client
        client.chat.completions.create.return_value = _response("{}")
        provider = OpenRouterProvider(model="openai/gpt-5.4", api_key="k")

        await provider.complete(system_prompt="sys", user_prompt="user", json_mode=True)

        kwargs = client.chat.completions.create.call_args.kwargs
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_no_usage_on_response_does_not_crash(self, mock_client):
        _mock_cls, client = mock_client
        resp = _response("hi")
        resp.usage = None
        client.chat.completions.create.return_value = resp
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "hi"
        assert provider.usage["calls"] == 0

    async def test_none_content_raises_a_clear_error(self, mock_client):
        """A reasoning model can spend its whole max_tokens budget on
        internal reasoning and leave content None — this must fail loudly
        here rather than surface as a cryptic downstream error."""
        _mock_cls, client = mock_client
        resp = _response(None)
        resp.choices[0].finish_reason = "length"
        client.chat.completions.create.return_value = resp
        provider = OpenRouterProvider(model="qwen/qwen3.8-max", api_key="k")

        with pytest.raises(ValueError, match="qwen/qwen3.8-max.*length"):
            await provider.complete(system_prompt="sys", user_prompt="user")


class TestValidate:
    async def test_passes_on_success(self, mock_client):
        _mock_cls, client = mock_client
        client.chat.completions.create.return_value = _response("hi")
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")

        await provider.validate()  # must not raise

    async def test_raises_the_providers_error(self, mock_client):
        _mock_cls, client = mock_client
        client.chat.completions.create.side_effect = RuntimeError("boom")
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")

        with pytest.raises(RuntimeError, match="boom"):
            await provider.validate()


class TestEstimateTokens:
    def test_rough_four_chars_per_token(self, mock_client):
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")
        assert provider.estimate_tokens("a" * 40) == 10

    def test_minimum_of_one(self, mock_client):
        provider = OpenRouterProvider(model="anthropic/claude-sonnet-4.6", api_key="k")
        assert provider.estimate_tokens("") == 1
