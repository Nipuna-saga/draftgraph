"""Tests for backend/topics.py — AI-generated article topic suggestions."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from arti_core.jobs.registry import JobRegistry
from arti_core.models.anthropic_provider import AnthropicProvider
from arti_core.models.openai_provider import OpenAIProvider

from backend.api.config import Settings
from backend.db import open_registry
from backend.topics import suggest_topics


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        pipeline_config={
            "agents": {"topic_suggester": {"provider": "anthropic", "model": "claude-sonnet-4-6"}}
        },
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


class TestSuggestTopics:
    async def test_returns_parsed_topics(self, settings, registry, monkeypatch):
        monkeypatch.setattr(
            AnthropicProvider, "complete", AsyncMock(return_value='["Topic A", "Topic B"]')
        )
        topics = await suggest_topics(settings, registry, hint=None, count=2)
        assert topics == ["Topic A", "Topic B"]

    async def test_accepts_a_wrapped_topics_object(self, settings, registry, monkeypatch):
        """Seen in production: the model wraps the array in {"topics": [...]}
        despite being told to return a bare array — same quirk
        PlannerAgent.propose_angles already handles for {"angles": [...]}."""
        monkeypatch.setattr(
            AnthropicProvider,
            "complete",
            AsyncMock(return_value='{"topics": ["Topic A", "Topic B"]}'),
        )
        topics = await suggest_topics(settings, registry, hint=None, count=2)
        assert topics == ["Topic A", "Topic B"]

    async def test_hint_is_included_in_the_prompt(self, settings, registry, monkeypatch):
        mock_complete = AsyncMock(return_value='["X"]')
        monkeypatch.setattr(AnthropicProvider, "complete", mock_complete)

        await suggest_topics(settings, registry, hint="cost of living", count=1)

        assert "cost of living" in mock_complete.call_args.kwargs["user_prompt"]

    async def test_hint_mode_skips_domain_forcing(self, settings, registry, monkeypatch):
        """Domain-forcing is for fresh brainstorming only — spreading a
        refine-this-topic hint across unrelated domains would fight it."""
        mock_complete = AsyncMock(return_value='["X"]')
        monkeypatch.setattr(AnthropicProvider, "complete", mock_complete)

        await suggest_topics(settings, registry, hint="cost of living", count=3)

        assert "domains" not in mock_complete.call_args.kwargs["user_prompt"]

    async def test_no_hint_forces_distinct_domains_across_calls(
        self, settings, registry, monkeypatch
    ):
        """Regression: a fixed prompt at temperature alone kept converging on
        the same handful of trivia-style topics call after call in
        production. Sampling domains server-side is what actually
        guarantees variety, so two consecutive calls' prompts should
        (almost certainly) differ."""
        mock_complete = AsyncMock(return_value='["X", "Y", "Z"]')
        monkeypatch.setattr(AnthropicProvider, "complete", mock_complete)

        await suggest_topics(settings, registry, hint=None, count=3)
        first_prompt = mock_complete.call_args.kwargs["user_prompt"]
        assert "domains" in first_prompt

        prompts_differed = False
        for _ in range(20):
            await suggest_topics(settings, registry, hint=None, count=3)
            if mock_complete.call_args.kwargs["user_prompt"] != first_prompt:
                prompts_differed = True
                break
        assert prompts_differed

    async def test_truncates_to_requested_count(self, settings, registry, monkeypatch):
        monkeypatch.setattr(
            AnthropicProvider, "complete", AsyncMock(return_value='["A", "B", "C"]')
        )
        topics = await suggest_topics(settings, registry, hint=None, count=2)
        assert topics == ["A", "B"]

    async def test_raises_on_non_list_response(self, settings, registry, monkeypatch):
        monkeypatch.setattr(
            AnthropicProvider, "complete", AsyncMock(return_value='{"not": "a list"}')
        )
        with pytest.raises(ValueError):
            await suggest_topics(settings, registry, hint=None, count=3)

    async def test_raises_on_empty_list_response(self, settings, registry, monkeypatch):
        monkeypatch.setattr(AnthropicProvider, "complete", AsyncMock(return_value="[]"))
        with pytest.raises(ValueError):
            await suggest_topics(settings, registry, hint=None, count=3)

    async def test_respects_admin_model_setting_override(self, settings, registry, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        await registry.upsert_model_setting("topic_suggester", "openai", "gpt-5.4")
        monkeypatch.setattr(OpenAIProvider, "complete", AsyncMock(return_value='["Overridden"]'))

        topics = await suggest_topics(settings, registry, hint=None, count=1)

        assert topics == ["Overridden"]
