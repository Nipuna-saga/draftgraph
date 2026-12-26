from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from arti_core.models.router import ModelRouter, UnknownAgentRoleError, UnknownProviderError
from arti_core.utils.retry import call_provider_with_retry, call_with_retry

# ── Fixtures ──────────────────────────────────────────────────────────────────

MINIMAL_CONFIG = {
    "agents": {
        "researcher_1": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-5-20250514",
        },
        "researcher_2": {
            "provider": "google",
            "model": "gemini-2.5-pro",
        },
        "section_writer": {
            "provider": "anthropic",
            "model": "claude-sonnet-4-5-20250514",
            "fallback": {
                "provider": "openai",
                "model": "gpt-4o",
            },
        },
        "tone_harmonizer": {
            "provider": "anthropic",
            "model": "claude-opus-4-5-20250415",
        },
    }
}


@pytest.fixture
def router():
    with (
        patch("arti_core.models.router.AnthropicProvider") as mock_anthropic,
        patch("arti_core.models.router.OpenAIProvider") as mock_openai,
        patch("arti_core.models.router.GoogleProvider") as mock_google,
    ):
        mock_anthropic.side_effect = lambda model, api_key: MagicMock(model=model)
        mock_openai.side_effect = lambda model, api_key: MagicMock(model=model)
        mock_google.side_effect = lambda model, api_key: MagicMock(model=model)
        yield ModelRouter(MINIMAL_CONFIG)


# ── Provider instantiation ────────────────────────────────────────────────────


def test_router_creates_providers_for_all_needed_providers(router):
    # anthropic, google, openai all needed
    # All three mocks return MagicMock so check via model attribute instead
    models = {p.model for p in router._providers.values()}
    assert "claude-sonnet-4-5-20250514" in models
    assert "gemini-2.5-pro" in models
    assert "claude-opus-4-5-20250415" in models
    assert "gpt-4o" in models  # from fallback


def test_router_shares_instance_for_same_provider_and_model(router):
    # researcher_1 and section_writer both use anthropic:claude-sonnet
    p1 = router.get_provider("researcher_1")
    p2 = router.get_provider("section_writer")
    assert p1 is p2  # same instance


def test_router_creates_separate_instance_for_different_model(router):
    p1 = router.get_provider("researcher_1")  # claude-sonnet
    p2 = router.get_provider("tone_harmonizer")  # claude-opus
    assert p1 is not p2


# ── get_provider / get_model ──────────────────────────────────────────────────


def test_get_provider_returns_correct_instance(router):
    provider = router.get_provider("researcher_1")
    assert provider.model == "claude-sonnet-4-5-20250514"


def test_get_model_returns_correct_string(router):
    assert router.get_model("researcher_1") == "claude-sonnet-4-5-20250514"
    assert router.get_model("researcher_2") == "gemini-2.5-pro"
    assert router.get_model("tone_harmonizer") == "claude-opus-4-5-20250415"


def test_get_provider_unknown_role_raises(router):
    with pytest.raises(UnknownAgentRoleError):
        router.get_provider("nonexistent_agent")


def test_get_model_unknown_role_raises(router):
    with pytest.raises(UnknownAgentRoleError):
        router.get_model("nonexistent_agent")


# ── Fallback ──────────────────────────────────────────────────────────────────


def test_get_fallback_returns_provider_and_model(router):
    result = router.get_fallback("section_writer")
    assert result is not None
    fallback_provider, fallback_model = result
    assert fallback_model == "gpt-4o"
    assert fallback_provider.model == "gpt-4o"


def test_get_fallback_returns_none_when_not_configured(router):
    assert router.get_fallback("researcher_1") is None
    assert router.get_fallback("researcher_2") is None


# ── has_role ──────────────────────────────────────────────────────────────────


def test_has_role_true_for_known_roles(router):
    assert router.has_role("researcher_1")
    assert router.has_role("section_writer")


def test_has_role_false_for_unknown(router):
    assert not router.has_role("made_up_agent")


# ── Unknown provider in config ────────────────────────────────────────────────


def test_unknown_provider_in_config_raises():
    bad_config = {"agents": {"some_agent": {"provider": "cohere", "model": "command-r"}}}
    with pytest.raises(UnknownProviderError):
        ModelRouter(bad_config)


@pytest.mark.parametrize("provider_name", ["deepseek", "qwen"])
def test_deepseek_and_qwen_are_dropped_native_providers(provider_name):
    """Both were removed in favor of routing through OpenRouter — qwen's own
    "native" provider was already just a mislabeled OpenRouter wrapper, and
    deepseek wasn't assigned to any default role. Neither should resolve
    anymore; use provider: openrouter with the equivalent catalog id instead."""
    config = {"agents": {"some_agent": {"provider": provider_name, "model": "whatever"}}}
    with pytest.raises(UnknownProviderError):
        ModelRouter(config)


def test_router_creates_openrouter_provider():
    # "openrouter" is just another provider value, not a separate dimension —
    # any model id an admin picks from OpenRouter's catalog passes straight
    # through as `model`.
    config = {
        "agents": {
            "researcher_1": {"provider": "openrouter", "model": "anthropic/claude-sonnet-4.6"},
        }
    }
    with patch("arti_core.models.router.OpenRouterProvider") as mock_openrouter:
        mock_openrouter.side_effect = lambda model, api_key: MagicMock(model=model)
        r = ModelRouter(config)

    assert r.get_provider("researcher_1").model == "anthropic/claude-sonnet-4.6"


def test_get_usage_returns_rows_only_for_providers_with_calls(router):
    # Every provider instance needs a real usage dict — get_usage() iterates all of them.
    for provider in router._providers.values():
        provider.usage = {"input": 0, "output": 0, "total": 0, "calls": 0}
    router.get_provider("researcher_1").usage = {
        "input": 100,
        "output": 50,
        "total": 150,
        "calls": 2,
    }

    rows = router.get_usage()
    assert len(rows) == 1
    assert rows[0]["provider"] == "anthropic"
    assert rows[0]["calls"] == 2


# ── Retry logic ───────────────────────────────────────────────────────────────


async def test_call_with_retry_succeeds_first_attempt():
    coro_factory = AsyncMock(return_value="result")
    result = await call_with_retry(coro_factory, max_attempts=3)
    assert result == "result"
    assert coro_factory.call_count == 1


async def test_call_with_retry_retries_on_transient_error():
    call_count = 0

    async def flaky():
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise ConnectionError("timeout")
        return "ok"

    result = await call_with_retry(flaky, max_attempts=3, backoff_base=0.01)
    assert result == "ok"
    assert call_count == 3


async def test_call_with_retry_does_not_retry_fatal_errors():
    call_count = 0

    async def always_auth_error():
        nonlocal call_count
        call_count += 1
        # Bare Exception is deliberate: call_with_retry detects fatal errors by
        # message substring, not exception type, since each provider SDK raises
        # its own exception classes — this simulates any of them.
        raise Exception("authentication failed: invalid api key")  # noqa: TRY002

    with pytest.raises(Exception, match="authentication"):
        await call_with_retry(always_auth_error, max_attempts=3, backoff_base=0.01)

    assert call_count == 1  # no retries


async def test_call_with_retry_uses_fallback_after_all_retries_fail():
    primary_calls = 0
    fallback_called = False

    async def always_fails():
        nonlocal primary_calls
        primary_calls += 1
        raise ConnectionError("server error")

    async def fallback():
        nonlocal fallback_called
        fallback_called = True
        return "fallback result"

    result = await call_with_retry(
        always_fails,
        max_attempts=2,
        backoff_base=0.01,
        fallback_factory=fallback,
    )
    assert result == "fallback result"
    assert primary_calls == 2
    assert fallback_called


async def test_call_with_retry_raises_if_no_fallback_and_all_fail():
    async def always_fails():
        raise ConnectionError("gone")

    with pytest.raises(ConnectionError):
        await call_with_retry(always_fails, max_attempts=2, backoff_base=0.01)


async def test_call_with_retry_raises_fallback_error_when_fallback_also_fails():
    async def always_fails():
        raise ConnectionError("primary down")

    async def fallback_also_fails():
        raise RuntimeError("fallback down too")

    with pytest.raises(RuntimeError, match="fallback down too"):
        await call_with_retry(
            always_fails,
            max_attempts=1,
            backoff_base=0.01,
            fallback_factory=fallback_also_fails,
        )


async def test_call_with_retry_zero_max_attempts_raises_guard_error():
    """Edge case: max_attempts=0 means the retry loop never runs, so there's
    no captured exception and no fallback — the defensive guard fires."""
    with pytest.raises(RuntimeError, match="exited without a recorded exception"):
        await call_with_retry(AsyncMock(), max_attempts=0, backoff_base=0.01)


async def test_call_provider_with_retry_passes_kwargs():
    mock_provider = MagicMock()
    mock_provider.complete = AsyncMock(return_value="done")

    result = await call_provider_with_retry(
        mock_provider,
        system_prompt="system",
        user_prompt="user",
        temperature=0.5,
        max_tokens=100,
    )
    assert result == "done"
    mock_provider.complete.assert_called_once_with(
        "system", "user", temperature=0.5, max_tokens=100
    )


async def test_call_provider_with_retry_uses_fallback_provider():
    primary = MagicMock()
    primary.complete = AsyncMock(side_effect=ConnectionError("primary down"))

    fallback = MagicMock()
    fallback.complete = AsyncMock(return_value="fallback ok")

    result = await call_provider_with_retry(
        primary,
        system_prompt="sys",
        user_prompt="usr",
        max_attempts=1,
        backoff_base=0.01,
        fallback_provider=fallback,
    )
    assert result == "fallback ok"
