from __future__ import annotations

import os

from .anthropic_provider import AnthropicProvider
from .base import LLMProvider
from .google_provider import GoogleProvider
from .openai_provider import OpenAIProvider
from .openrouter_provider import OpenRouterProvider


class UnknownProviderError(Exception):
    pass


class UnknownAgentRoleError(Exception):
    pass


class ModelRouter:
    """Maps agent roles to their configured LLM provider and model.

    Creates one provider instance per unique (provider_name, model) pair.
    Agents using the same provider+model share the same instance.
    """

    def __init__(self, config: dict):
        self._assignments: dict = config["agents"]
        # key: "anthropic:claude-sonnet-4-5-20250514" → provider instance
        self._providers: dict[str, LLMProvider] = {}
        # key: agent_role → provider key
        self._agent_keys: dict[str, str] = {}
        self._fallback_keys: dict[str, str] = {}
        self._initialize_providers()

    def _initialize_providers(self) -> None:
        for agent_role, agent_cfg in self._assignments.items():
            key = self._make_key(agent_cfg["provider"], agent_cfg["model"])
            if key not in self._providers:
                self._providers[key] = self._create_provider(
                    agent_cfg["provider"], agent_cfg["model"]
                )
            self._agent_keys[agent_role] = key

            if "fallback" in agent_cfg:
                fb = agent_cfg["fallback"]
                fb_key = self._make_key(fb["provider"], fb["model"])
                if fb_key not in self._providers:
                    self._providers[fb_key] = self._create_provider(fb["provider"], fb["model"])
                self._fallback_keys[agent_role] = fb_key

    @staticmethod
    def _make_key(provider_name: str, model: str) -> str:
        return f"{provider_name}:{model}"

    def _create_provider(self, provider_name: str, model: str) -> LLMProvider:
        if provider_name == "anthropic":
            return AnthropicProvider(
                model=model,
                api_key=os.getenv("ANTHROPIC_API_KEY"),
            )
        elif provider_name == "openai":
            return OpenAIProvider(
                model=model,
                api_key=os.getenv("OPENAI_API_KEY"),
            )
        elif provider_name == "google":
            return GoogleProvider(
                model=model,
                api_key=os.getenv("GOOGLE_API_KEY"),
            )
        elif provider_name == "openrouter":
            return OpenRouterProvider(
                model=model,
                api_key=os.getenv("OPENROUTER_API_KEY"),
            )
        else:
            raise UnknownProviderError(f"Unknown provider: '{provider_name}'")

    def get_provider(self, agent_role: str) -> LLMProvider:
        """Return the provider instance (with model set) for an agent role."""
        if agent_role not in self._assignments:
            raise UnknownAgentRoleError(f"No config for agent role: '{agent_role}'")
        return self._providers[self._agent_keys[agent_role]]

    def get_model(self, agent_role: str) -> str:
        """Return the model string for an agent role."""
        if agent_role not in self._assignments:
            raise UnknownAgentRoleError(f"No config for agent role: '{agent_role}'")
        return self._assignments[agent_role]["model"]

    def get_fallback(self, agent_role: str) -> tuple[LLMProvider, str] | None:
        """Return (fallback_provider, fallback_model) if configured, else None."""
        if agent_role not in self._fallback_keys:
            return None
        provider = self._providers[self._fallback_keys[agent_role]]
        model = self._assignments[agent_role]["fallback"]["model"]
        return provider, model

    def has_role(self, agent_role: str) -> bool:
        return agent_role in self._assignments

    def get_usage(self) -> list[dict]:
        """Return per-provider token usage across all complete() calls this session.

        Returns a list of dicts: [{provider, model, input, output, total, calls}, ...]
        """
        rows = []
        for key, provider in self._providers.items():
            provider_name, model = key.split(":", 1)
            u = provider.usage
            if u["calls"] > 0:
                rows.append(
                    {
                        "provider": provider_name,
                        "model": model,
                        **u,
                    }
                )
        return rows
