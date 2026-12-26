"""Tests for OpenAIProvider.validate (arti_core/models/openai_provider.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_core.models.openai_provider import OpenAIProvider


@pytest.fixture
def client():
    with patch("arti_core.models.openai_provider.AsyncOpenAI") as mock_cls:
        client = MagicMock()
        client.chat.completions.create = AsyncMock()
        mock_cls.return_value = client
        yield client


async def test_validate_uses_the_token_parameter_newer_models_accept(client):
    """GPT-5 models 400 on max_tokens, which made a working key look broken."""
    await OpenAIProvider(model="gpt-5.4", api_key="k").validate()

    kwargs = client.chat.completions.create.await_args.kwargs
    assert "max_completion_tokens" in kwargs
    assert "max_tokens" not in kwargs


async def test_validate_raises_the_providers_error(client):
    client.chat.completions.create.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await OpenAIProvider(model="gpt-5.4", api_key="k").validate()
