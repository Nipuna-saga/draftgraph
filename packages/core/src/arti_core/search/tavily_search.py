from __future__ import annotations

import asyncio

from tavily import AsyncTavilyClient

from arti_core.models.base import ResearchContext, SearchSource
from arti_core.search.base import SearchProvider


class TavilySearch(SearchProvider):
    """Tavily-backed search provider.

    Uses `tavily-python`'s AsyncTavilyClient for async operation.
    All queries are run with include_raw_content=True so we get full page text.
    """

    def __init__(self, api_key: str, max_concurrent: int = 3):
        self._client = AsyncTavilyClient(api_key=api_key)
        self._semaphore = asyncio.Semaphore(max_concurrent)

    async def search(self, query: str, max_results: int = 10) -> ResearchContext:
        async with self._semaphore:
            response = await self._client.search(
                query=query,
                max_results=max_results,
                include_raw_content=True,
                search_depth="advanced",
            )

        sources: list[SearchSource] = []
        for r in response.get("results", []):
            sources.append(
                SearchSource(
                    url=r.get("url", ""),
                    title=r.get("title", ""),
                    content=r.get("raw_content") or r.get("content", ""),
                    snippet=r.get("content", ""),
                    score=float(r.get("score", 0.0)),
                    published_date=r.get("published_date"),
                    source="tavily",
                )
            )

        raw = "\n\n---\n\n".join(
            f"## {s.title}\nSource: {s.url}\n\n{s.content or s.snippet}" for s in sources
        )
        return ResearchContext(
            query=query,
            sources=sources,
            raw_content=raw,
            cached=False,
        )

    async def multi_search(
        self, queries: list[str], max_results_per_query: int = 5
    ) -> ResearchContext:
        """Run all queries concurrently (respecting the semaphore) and deduplicate."""
        tasks = [self.search(q, max_results=max_results_per_query) for q in queries]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        seen_urls: set[str] = set()
        all_sources: list[SearchSource] = []
        for res in results:
            if isinstance(res, BaseException):
                continue
            for src in res.sources:
                if src.url not in seen_urls:
                    seen_urls.add(src.url)
                    all_sources.append(src)

        # Sort by score descending so best results come first in raw_content
        all_sources.sort(key=lambda s: s.score, reverse=True)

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
