"""Tests for AnthropicProvider (arti_core/models/anthropic_provider.py)."""

from __future__ import annotations

import inspect
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx
import pytest
from anthropic.resources.messages import AsyncMessages

from arti_core.models.anthropic_provider import AnthropicProvider

# The installed SDK's real signature. The client is mocked below, so without
# this a call the real SDK would reject — like `temperature`, which SDK 1.x
# removed — passes every test and fails only in production.
_REAL_CREATE = inspect.signature(AsyncMessages.create)


@pytest.fixture
def mock_client():
    with patch("arti_core.models.anthropic_provider.anthropic.AsyncAnthropic") as mock_cls:
        client = MagicMock()
        client.messages.create = AsyncMock()
        mock_cls.return_value = client
        yield mock_cls, client
    for call in client.messages.create.call_args_list:
        _REAL_CREATE.bind(None, *call.args, **call.kwargs)  # TypeError if the SDK disagrees


def _response(text: str, input_tokens: int = 10, output_tokens: int = 5):
    resp = MagicMock()
    block = MagicMock(spec=anthropic.types.TextBlock)
    block.text = text
    resp.content = [block]
    resp.usage = MagicMock(input_tokens=input_tokens, output_tokens=output_tokens)
    return resp


def _status_error(status_code: int, message: str) -> anthropic.APIStatusError:
    resp = httpx.Response(status_code, request=httpx.Request("POST", "http://x"))
    return anthropic.APIStatusError(message, response=resp, body=None)


class TestComplete:
    async def test_returns_content_and_records_usage(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.return_value = _response("hello")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "hello"
        assert provider.usage == {"input": 10, "output": 5, "total": 15, "calls": 1}

    async def test_temperature_is_never_sent(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.return_value = _response("hello")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        await provider.complete(system_prompt="sys", user_prompt="user", temperature=0.3)

        assert "temperature" not in client.messages.create.call_args.kwargs

    async def test_json_mode_appends_hint_to_system_prompt(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.return_value = _response("{}")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        await provider.complete(system_prompt="sys", user_prompt="user", json_mode=True)

        assert "JSON format only" in client.messages.create.call_args.kwargs["system"]

    async def test_unrelated_400_error_is_not_retried(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.side_effect = _status_error(400, "invalid request")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        with pytest.raises(anthropic.APIStatusError):
            await provider.complete(system_prompt="sys", user_prompt="user")

        assert client.messages.create.call_count == 1

    async def test_overloaded_529_is_retried(self, mock_client, monkeypatch):
        monkeypatch.setattr(
            "arti_core.models.anthropic_provider.asyncio.sleep", AsyncMock(return_value=None)
        )
        _mock_cls, client = mock_client
        client.messages.create.side_effect = [
            _status_error(529, "overloaded"),
            _response("hello"),
        ]
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "hello"
        assert client.messages.create.call_count == 2

    async def test_rate_limit_is_retried(self, mock_client, monkeypatch):
        monkeypatch.setattr(
            "arti_core.models.anthropic_provider.asyncio.sleep", AsyncMock(return_value=None)
        )
        _mock_cls, client = mock_client
        resp = httpx.Response(429, request=httpx.Request("POST", "http://x"))
        rate_limit_exc = anthropic.RateLimitError("rate limited", response=resp, body=None)
        client.messages.create.side_effect = [rate_limit_exc, _response("hello")]
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "hello"
        assert client.messages.create.call_count == 2

    async def test_raises_last_exception_once_retries_are_exhausted(self, mock_client, monkeypatch):
        monkeypatch.setattr(
            "arti_core.models.anthropic_provider.asyncio.sleep", AsyncMock(return_value=None)
        )
        _mock_cls, client = mock_client
        resp = httpx.Response(429, request=httpx.Request("POST", "http://x"))
        rate_limit_exc = anthropic.RateLimitError("rate limited", response=resp, body=None)
        client.messages.create.side_effect = rate_limit_exc
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        with pytest.raises(anthropic.RateLimitError):
            await provider.complete(system_prompt="sys", user_prompt="user")

    async def test_unexpected_content_block_type_raises(self, mock_client):
        _mock_cls, client = mock_client
        resp = MagicMock()
        resp.content = [MagicMock(spec=[])]
        resp.usage = MagicMock(input_tokens=1, output_tokens=1)
        client.messages.create.return_value = resp
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        with pytest.raises(TypeError):
            await provider.complete(system_prompt="sys", user_prompt="user")

    async def test_extracts_text_block_after_a_leading_thinking_block(self, mock_client):
        """Extended-thinking responses (seen alongside models that reject
        `temperature`) put a ThinkingBlock ahead of the actual answer."""
        _mock_cls, client = mock_client
        thinking = MagicMock(spec=anthropic.types.ThinkingBlock)
        text_block = MagicMock(spec=anthropic.types.TextBlock)
        text_block.text = "the actual answer"
        resp = MagicMock()
        resp.content = [thinking, text_block]
        resp.usage = MagicMock(input_tokens=1, output_tokens=1)
        client.messages.create.return_value = resp
        provider = AnthropicProvider(model="claude-sonnet-5", api_key="k")

        result = await provider.complete(system_prompt="sys", user_prompt="user")

        assert result == "the actual answer"


class TestValidate:
    async def test_passes_on_success(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.return_value = _response("hi")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        await provider.validate()  # must not raise

    async def test_raises_the_providers_error(self, mock_client):
        _mock_cls, client = mock_client
        client.messages.create.side_effect = RuntimeError("boom")
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")

        with pytest.raises(RuntimeError, match="boom"):
            await provider.validate()


class TestRetryWait:
    def test_uses_retry_after_header_when_present(self):
        resp = httpx.Response(
            429, request=httpx.Request("POST", "http://x"), headers={"retry-after": "5"}
        )
        exc = anthropic.RateLimitError("rate limited", response=resp, body=None)

        assert AnthropicProvider._retry_wait(exc, attempt=1) == 5.0

    def test_falls_back_to_backoff_when_header_unparseable(self):
        resp = httpx.Response(
            429, request=httpx.Request("POST", "http://x"), headers={"retry-after": "not-a-number"}
        )
        exc = anthropic.RateLimitError("rate limited", response=resp, body=None)

        assert AnthropicProvider._retry_wait(exc, attempt=1) == 60.0

    def test_falls_back_to_backoff_when_no_header(self):
        resp = httpx.Response(429, request=httpx.Request("POST", "http://x"))
        exc = anthropic.RateLimitError("rate limited", response=resp, body=None)

        assert AnthropicProvider._retry_wait(exc, attempt=2) == 120.0


class TestEstimateTokens:
    def test_rough_four_chars_per_token(self, mock_client):
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")
        assert provider.estimate_tokens("a" * 40) == 10

    def test_minimum_of_one(self, mock_client):
        provider = AnthropicProvider(model="claude-sonnet-4.6", api_key="k")
        assert provider.estimate_tokens("") == 1
