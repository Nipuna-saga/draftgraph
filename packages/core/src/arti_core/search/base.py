from __future__ import annotations

from abc import ABC, abstractmethod

from arti_core.models.base import ResearchContext


class SearchProvider(ABC):
    """Abstract base for all search providers."""

    @abstractmethod
    async def search(self, query: str, max_results: int = 10) -> ResearchContext:
        """Run a single query and return a ResearchContext."""

    async def multi_search(
        self, queries: list[str], max_results_per_query: int = 5
    ) -> ResearchContext:
        """Run multiple queries and merge results, deduplicating by URL.
        Default implementation runs searches sequentially; providers can override."""
        seen_urls: set[str] = set()
        all_sources = []

        for query in queries:
            ctx = await self.search(query, max_results=max_results_per_query)
            for src in ctx.sources:
                if src.url not in seen_urls:
                    seen_urls.add(src.url)
                    all_sources.append(src)

        combined_key = " | ".join(queries)
        raw = "\n\n---\n\n".join(
            f"## {s.title}\nSource: {s.url}\n\n{s.content or s.snippet}" for s in all_sources
        )
        return ResearchContext(
            query=combined_key,
            sources=all_sources,
            raw_content=raw,
            cached=False,
        )
