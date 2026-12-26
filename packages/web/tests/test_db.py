"""Tests for backend/db.py — the single place that picks SQLite vs Postgres."""

from __future__ import annotations

from backend.api.config import Settings
from backend.db import is_postgres, open_registry


def _settings(**overrides) -> Settings:
    base = {"db_path": "/tmp/jobs.db", "config_path": "/tmp/default.yaml"}
    return Settings(**{**base, **overrides})


class TestOpenRegistry:
    def test_uses_db_path_when_no_url_configured(self):
        reg = open_registry(_settings())
        assert reg.url == "sqlite+aiosqlite:////tmp/jobs.db"

    def test_db_url_wins_over_db_path(self):
        reg = open_registry(_settings(db_url="postgresql+asyncpg://user:pw@localhost/agentic"))
        assert reg.url == "postgresql+asyncpg://user:pw@localhost/agentic"


class TestIsPostgres:
    def test_false_when_no_url_configured(self):
        assert is_postgres(_settings()) is False

    def test_false_for_a_sqlite_url(self):
        assert is_postgres(_settings(db_url="sqlite+aiosqlite:////tmp/x.db")) is False

    def test_true_for_a_postgres_url(self):
        assert is_postgres(_settings(db_url="postgresql+asyncpg://localhost/x")) is True
