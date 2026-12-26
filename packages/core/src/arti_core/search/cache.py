from __future__ import annotations

import hashlib
import json
from pathlib import Path

from arti_core.models.base import ResearchContext, SearchSource


def _cache_key(queries: list[str]) -> str:
    """Stable hash key for a list of queries (order-insensitive)."""
    normalized = sorted(q.strip().lower() for q in queries)
    raw = json.dumps(normalized, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class SearchCache:
    """Disk-based cache for ResearchContext objects.

    Each entry is stored as a JSON file:
      {cache_dir}/{key}.json

    Layout mirrors ResearchContext dataclass so we can round-trip without Pydantic.
    """

    def __init__(self, cache_dir: str | Path):
        self._dir = Path(cache_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self._dir / f"{key}.json"

    def get(self, queries: list[str]) -> ResearchContext | None:
        key = _cache_key(queries)
        path = self._path(key)
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        sources = [SearchSource(**s) for s in data.get("sources", [])]
        return ResearchContext(
            query=data["query"],
            sources=sources,
            raw_content=data.get("raw_content", ""),
            cached=True,
        )

    def set(self, queries: list[str], ctx: ResearchContext) -> None:
        key = _cache_key(queries)
        data = {
            "query": ctx.query,
            "sources": [
                {
                    "url": s.url,
                    "title": s.title,
                    "content": s.content,
                    "snippet": s.snippet,
                    "score": s.score,
                    "published_date": s.published_date,
                    "source": s.source,
                }
                for s in ctx.sources
            ],
            "raw_content": ctx.raw_content,
        }
        self._path(key).write_text(json.dumps(data, indent=2))

    def has(self, queries: list[str]) -> bool:
        return self._path(_cache_key(queries)).exists()

    def clear(self) -> None:
        for p in self._dir.glob("*.json"):
            p.unlink()
