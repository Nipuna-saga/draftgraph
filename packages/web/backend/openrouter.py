"""OpenRouter's public model catalog, for the admin "Model Settings" screen's
model picker — shows every model OpenRouter can route to, with live pricing,
so an admin can choose one with cost in view.

Cached in-process with a TTL rather than fetched per page load: the catalog
changes rarely, and there's no reason to hit OpenRouter on every admin visit.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import httpx

_CATALOG_URL = "https://openrouter.ai/api/v1/models"
_CACHE_TTL_SECONDS = 3600


@dataclass
class OpenRouterModel:
    id: str
    name: str
    prompt_price: float  # USD per token, as OpenRouter reports it
    completion_price: float
    context_length: int | None


_cache: list[OpenRouterModel] | None = None
_cached_at: float = 0.0


async def fetch_openrouter_catalog(*, force: bool = False) -> list[OpenRouterModel]:
    global _cache, _cached_at

    if not force and _cache is not None and (time.monotonic() - _cached_at) < _CACHE_TTL_SECONDS:
        return _cache

    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(_CATALOG_URL)
        resp.raise_for_status()
        data = resp.json()

    models = [
        OpenRouterModel(
            id=m["id"],
            name=m.get("name", m["id"]),
            prompt_price=float(m.get("pricing", {}).get("prompt", 0) or 0),
            completion_price=float(m.get("pricing", {}).get("completion", 0) or 0),
            context_length=m.get("context_length"),
        )
        for m in data.get("data", [])
    ]
    _cache = models
    _cached_at = time.monotonic()
    return models
