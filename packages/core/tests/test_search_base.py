"""Tests for SearchProvider's default multi_search — the sequential
implementation available to any provider that doesn't need custom
concurrency (TavilySearch overrides this with a semaphore-based version)."""

from __future__ import annotations

from arti_core.models.base import ResearchContext, SearchSource
from arti_core.search.base import SearchProvider


class _StubSearchProvider(SearchProvider):
    """Minimal concrete provider: returns canned results per query."""

    def __init__(self, results_by_query: dict[str, list[SearchSource]]):
        self._results_by_query = results_by_query

    async def search(self, query: str, max_results: int = 10) -> ResearchContext:
        sources = self._results_by_query.get(query, [])
        return ResearchContext(query=query, sources=sources)


class TestMultiSearchDefault:
    async def test_merges_results_from_all_queries(self):
        provider = _StubSearchProvider(
            {
                "q1": [SearchSource(url="http://a.com", title="A", content="content a")],
                "q2": [SearchSource(url="http://b.com", title="B", content="content b")],
            }
        )
        ctx = await provider.multi_search(["q1", "q2"])
        urls = {s.url for s in ctx.sources}
        assert urls == {"http://a.com", "http://b.com"}
        assert ctx.query == "q1 | q2"
        assert "content a" in ctx.raw_content
        assert "content b" in ctx.raw_content

    async def test_deduplicates_by_url_across_queries(self):
        shared = SearchSource(url="http://a.com", title="A", content="content a")
        provider = _StubSearchProvider({"q1": [shared], "q2": [shared]})
        ctx = await provider.multi_search(["q1", "q2"])
        assert len(ctx.sources) == 1

    async def test_falls_back_to_snippet_when_no_content(self):
        provider = _StubSearchProvider(
            {"q1": [SearchSource(url="http://a.com", title="A", snippet="just a snippet")]}
        )
        ctx = await provider.multi_search(["q1"])
        assert "just a snippet" in ctx.raw_content

    async def test_empty_queries_returns_empty_context(self):
        provider = _StubSearchProvider({})
        ctx = await provider.multi_search([])
        assert ctx.sources == []
        assert ctx.query == ""
