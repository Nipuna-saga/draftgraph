"""Tests for the bootstrap-admin script's core logic (backend/scripts/create_admin.py)."""

from __future__ import annotations

import pytest
from arti_core.jobs.models import UserRole

from backend.api import config as config_mod
from backend.api.config import Settings
from backend.scripts.create_admin import _main


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(db_path=str(tmp_path / "jobs.db"), config_path=tmp_path / "default.yaml")


class TestCreateAdmin:
    async def test_creates_a_new_admin(self, settings, monkeypatch):
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
        await _main("admin@x.com", "a-real-password")

        from backend.db import open_registry

        registry = open_registry(settings)
        user = await registry.get_user_by_email("admin@x.com")
        assert user is not None
        assert user.role == UserRole.ADMIN

    async def test_rerunning_with_the_same_email_is_a_no_op(self, settings, monkeypatch, capsys):
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
        await _main("admin@x.com", "a-real-password")

        from backend.db import open_registry

        registry = open_registry(settings)
        first = await registry.get_user_by_email("admin@x.com")

        await _main("admin@x.com", "a-different-password")
        second = await registry.get_user_by_email("admin@x.com")

        assert second.id == first.id
        assert second.password_hash == first.password_hash
        assert "already exists" in capsys.readouterr().out
