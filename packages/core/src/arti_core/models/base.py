from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TypedDict


class TokenUsage(TypedDict):
    input: int
    output: int
    total: int
    calls: int


@dataclass
class SearchSource:
    """Unified search source from Tavily or fallback providers."""

    url: str
    title: str
    content: str = ""  # full extracted page content (markdown)
    snippet: str = ""  # short description/excerpt
    score: float = 0.0  # relevance score (0-1)
    published_date: str | None = None
    source: str = ""  # "tavily" | "anthropic" | "openai" | "google"


@dataclass
class ResearchContext:
    """The content package that gets fed to all LLM synthesizers."""

    query: str  # the search query (or "|"-joined multi-query key)
    sources: list[SearchSource] = field(default_factory=list)
    raw_content: str = ""  # all page content concatenated as markdown
    cached: bool = False  # was this loaded from disk cache?


class LLMProvider(ABC):
    """Abstract base for all LLM provider wrappers."""

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)

    # Subclasses must initialise these in __init__
    _input_tokens: int = 0
    _output_tokens: int = 0
    _calls: int = 0
    _last_input_tokens: int = 0
    _last_output_tokens: int = 0

    @property
    def usage(self) -> TokenUsage:
        """Cumulative token usage across all complete() calls on this instance."""
        return TokenUsage(
            input=self._input_tokens,
            output=self._output_tokens,
            total=self._input_tokens + self._output_tokens,
            calls=self._calls,
        )

    @property
    def last_input_tokens(self) -> int:
        """Input tokens from the most recent complete() call only — not
        cumulative. Safe to read from a provider instance shared across
        concurrent callers (StageTracker.track() does this): asyncio only
        switches tasks at await points, and there's none between a call
        returning and reading this on the very next line."""
        return self._last_input_tokens

    @property
    def last_output_tokens(self) -> int:
        """Output tokens from the most recent complete() call only. See
        last_input_tokens for why reading this is safe under concurrency."""
        return self._last_output_tokens

    def _record_usage(self, input_tokens: int, output_tokens: int) -> None:
        self._input_tokens += input_tokens
        self._output_tokens += output_tokens
        self._calls += 1
        self._last_input_tokens = input_tokens
        self._last_output_tokens = output_tokens

    @abstractmethod
    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        json_mode: bool = False,
    ) -> str:
        """Send a prompt, return text response."""

    async def complete_with_search(
        self,
        system_prompt: str,
        user_prompt: str,
        max_searches: int = 5,
    ) -> tuple[str, list[SearchSource]]:
        """Complete with native LLM web search (fallback mode only).
        Returns (text, sources). Not yet implemented — use Tavily instead."""
        raise NotImplementedError(
            "Native LLM search is not yet implemented. "
            "Configure search.provider='tavily' in config/default.yaml."
        )

    @abstractmethod
    async def validate(self) -> None:
        """Make a minimal API call to confirm the key and model work.

        Raises the provider's own error on failure, so the caller can say why
        (bad key, unknown model, no credits). Used by the CLI's `validate`."""

    @abstractmethod
    def estimate_tokens(self, text: str) -> int:
        """Rough token count estimate. Used for context window budget checks."""
