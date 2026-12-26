"""Tests for backend/openrouter.py's catalog fetch + cache."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend import openrouter


@pytest.fixture(autouse=True)
def _reset_cache():
    openrouter._cache = None
    openrouter._cached_at = 0.0
    yield
    openrouter._cache = None
    openrouter._cached_at = 0.0


def _fake_response(models: list[dict]) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"data": models}
    return resp


@pytest.fixture
def mock_httpx_get():
    with patch("backend.openrouter.httpx.AsyncClient") as mock_cls:
        client = MagicMock()
        get = AsyncMock()
        client.get = get
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        mock_cls.return_value = client
        yield get


class TestFetchOpenRouterCatalog:
    async def test_parses_models_with_pricing(self, mock_httpx_get):
        mock_httpx_get.return_value = _fake_response(
            [
                {
                    "id": "anthropic/claude-sonnet-4.6",
                    "name": "Claude Sonnet 4.6",
                    "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                    "context_length": 200000,
                }
            ]
        )

        models = await openrouter.fetch_openrouter_catalog()

        assert len(models) == 1
        assert models[0].id == "anthropic/claude-sonnet-4.6"
        assert models[0].name == "Claude Sonnet 4.6"
        assert models[0].prompt_price == pytest.approx(0.000003)
        assert models[0].completion_price == pytest.approx(0.000015)
        assert models[0].context_length == 200000

    async def test_missing_name_falls_back_to_id(self, mock_httpx_get):
        mock_httpx_get.return_value = _fake_response(
            [{"id": "some/model", "pricing": {"prompt": "0.001", "completion": "0.002"}}]
        )

        models = await openrouter.fetch_openrouter_catalog()

        assert models[0].name == "some/model"

    async def test_missing_pricing_defaults_to_zero(self, mock_httpx_get):
        mock_httpx_get.return_value = _fake_response([{"id": "some/model"}])

        models = await openrouter.fetch_openrouter_catalog()

        assert models[0].prompt_price == 0.0
        assert models[0].completion_price == 0.0
        assert models[0].context_length is None

    async def test_second_call_uses_the_cache(self, mock_httpx_get):
        mock_httpx_get.return_value = _fake_response([{"id": "some/model"}])

        await openrouter.fetch_openrouter_catalog()
        await openrouter.fetch_openrouter_catalog()

        assert mock_httpx_get.call_count == 1

    async def test_force_bypasses_the_cache(self, mock_httpx_get):
        mock_httpx_get.return_value = _fake_response([{"id": "some/model"}])

        await openrouter.fetch_openrouter_catalog()
        await openrouter.fetch_openrouter_catalog(force=True)

        assert mock_httpx_get.call_count == 2

    async def test_expired_cache_refetches(self, mock_httpx_get, monkeypatch):
        mock_httpx_get.return_value = _fake_response([{"id": "some/model"}])
        await openrouter.fetch_openrouter_catalog()

        # Simulate enough time passing for the TTL to expire.
        openrouter._cached_at -= openrouter._CACHE_TTL_SECONDS + 1

        await openrouter.fetch_openrouter_catalog()

        assert mock_httpx_get.call_count == 2
