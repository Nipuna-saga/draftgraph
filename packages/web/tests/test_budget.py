"""Tests for spend aggregation (backend/budget.py, backend/costs.py) and the
/stats, /budget endpoints, plus budget enforcement on the write endpoints."""

from __future__ import annotations

import json

import httpx
import pytest
from arti_core.jobs.models import UserRole
from arti_core.jobs.registry import JobRegistry

from backend import budget as budget_mod
from backend import runner
from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
from backend.costs import read_usage
from backend.db import open_registry

# ── Fixtures ──────────────────────────────────────────────────────────────────

_ADMIN_EMAIL = "admin@test.com"
_ADMIN_PASSWORD = "admin-password-123"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        projects_dir=tmp_path / "projects",
        pipeline_config={"agents": {}},
        budget_usd=None,
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
async def client(settings, registry, monkeypatch) -> httpx.AsyncClient:
    monkeypatch.setattr(config_mod, "get_settings", lambda: settings)
    await registry.create_user(
        email=_ADMIN_EMAIL, password_hash=hash_password(_ADMIN_PASSWORD), role=UserRole.ADMIN
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as ac,
        app.router.lifespan_context(app),
    ):
        resp = await ac.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert resp.status_code == 200
        yield ac


async def _job_with_usage(
    registry, tmp_path, name: str, cost: float, in_tok: int, out_tok: int, owner_id=None
):
    project = tmp_path / name
    project.mkdir()
    job = await registry.create_job(
        topic=name, preferences={}, project_path=str(project), config={}, owner_id=owner_id
    )
    (project / "usage.json").write_text(
        json.dumps(
            [
                {
                    "providers": [
                        {
                            "provider": "anthropic",
                            "model": "claude-sonnet-5",
                            "calls": 1,
                            "input": in_tok,
                            "output": out_tok,
                            "cost": cost,
                        }
                    ],
                    "images": {},
                }
            ]
        )
    )
    return job


@pytest.fixture
def no_running_job(monkeypatch):
    async def _nothing_live(settings, registry):
        return {}

    monkeypatch.setattr(runner, "live_usage", _nothing_live)


# ── read_usage / total_cost_usd ──────────────────────────────────────────────


class TestReadUsage:
    def test_missing_file_returns_empty_usage(self, tmp_path):
        usage = read_usage(str(tmp_path))
        assert usage.total_cost_usd == 0.0
        assert usage.per_model == []

    def test_corrupt_file_returns_empty_usage_not_an_error(self, tmp_path):
        (tmp_path / "usage.json").write_text("{not json")
        usage = read_usage(str(tmp_path))
        assert usage.total_cost_usd == 0.0

    def test_sums_cost_across_multiple_sessions(self, tmp_path):
        (tmp_path / "usage.json").write_text(
            json.dumps(
                [
                    {"providers": [{"provider": "a", "model": "m", "cost": 1.0}], "images": {}},
                    {"providers": [{"provider": "a", "model": "m", "cost": 2.5}], "images": {}},
                ]
            )
        )
        usage = read_usage(str(tmp_path))
        assert usage.total_cost_usd == pytest.approx(3.5)
        assert usage.sessions == 2


# ── compute_spent / get_status ────────────────────────────────────────────────


class TestComputeSpent:
    async def test_sums_across_every_job(self, registry, tmp_path, no_running_job):
        await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        await _job_with_usage(registry, tmp_path, "job2", 2.5, 200, 100)
        spent = await budget_mod.compute_spent(registry)
        assert spent == pytest.approx(3.5)

    async def test_adds_live_cost_only_to_the_running_job(self, registry, tmp_path):
        job = await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        await _job_with_usage(registry, tmp_path, "job2", 2.5, 200, 100)

        spent = await budget_mod.compute_spent(registry, {job.id: 0.75})
        # job1's historical 1.0 (prior sessions) + 0.75 live + job2's 2.5
        assert spent == pytest.approx(4.25)

    async def test_adds_every_concurrent_jobs_live_cost(self, registry, tmp_path):
        """Several workers → several in-flight sessions; each one's live cost
        lands on its own job, and all of them count."""
        job1 = await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        job2 = await _job_with_usage(registry, tmp_path, "job2", 2.5, 200, 100)
        await _job_with_usage(registry, tmp_path, "job3", 0.5, 10, 5)

        spent = await budget_mod.compute_spent(registry, {job1.id: 0.75, job2.id: 1.25})
        assert spent == pytest.approx(1.0 + 0.75 + 2.5 + 1.25 + 0.5)

    async def test_get_status_sums_every_live_job(self, settings, registry, tmp_path, monkeypatch):
        job1 = await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        job2 = await _job_with_usage(registry, tmp_path, "job2", 2.0, 200, 100)

        async def _two_live(settings, registry):
            return {
                job1.id: runner.LiveUsage(cost_usd=0.5, input_tokens=0, output_tokens=0),
                job2.id: runner.LiveUsage(cost_usd=1.5, input_tokens=0, output_tokens=0),
            }

        monkeypatch.setattr(runner, "live_usage", _two_live)
        status = await budget_mod.get_status(settings, registry)
        assert status.spent == pytest.approx(5.0)

    async def test_get_status_with_no_ceiling_has_no_remaining(
        self, settings, registry, no_running_job
    ):
        status = await budget_mod.get_status(settings, registry)
        assert status.allocated is None
        assert status.remaining is None
        assert status.spent == 0.0

    async def test_get_status_computes_remaining(
        self, settings, registry, tmp_path, no_running_job
    ):
        settings_with_budget = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            projects_dir=settings.projects_dir,
            pipeline_config=settings.pipeline_config,
            budget_usd=20.0,
        )
        await _job_with_usage(registry, tmp_path, "job1", 12.5, 100, 50)
        status = await budget_mod.get_status(settings_with_budget, registry)
        assert status.allocated == 20.0
        assert status.spent == pytest.approx(12.5)
        assert status.remaining == pytest.approx(7.5)

    async def test_remaining_floors_at_zero_when_overspent(
        self, settings, registry, tmp_path, no_running_job
    ):
        settings_with_budget = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            projects_dir=settings.projects_dir,
            pipeline_config=settings.pipeline_config,
            budget_usd=5.0,
        )
        await _job_with_usage(registry, tmp_path, "job1", 9.0, 100, 50)
        status = await budget_mod.get_status(settings_with_budget, registry)
        assert status.remaining == 0.0


# ── /api/stats ────────────────────────────────────────────────────────────────


class TestStatsEndpoint:
    async def test_sums_cost_and_tokens_across_jobs(
        self, client, registry, tmp_path, no_running_job
    ):
        await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        await _job_with_usage(registry, tmp_path, "job2", 2.5, 200, 100)

        resp = await client.get("/api/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_cost_usd"] == pytest.approx(3.5)
        assert body["total_input_tokens"] == 300
        assert body["total_output_tokens"] == 150
        assert body["job_count"] == 2

    async def test_empty_registry_is_all_zeros(self, client, registry, no_running_job):
        resp = await client.get("/api/stats")
        body = resp.json()
        assert body == {
            "total_cost_usd": 0.0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "job_count": 0,
        }

    async def test_includes_the_running_jobs_live_totals(
        self, client, registry, tmp_path, monkeypatch
    ):
        job = await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)

        async def _live(settings, registry):
            return {job.id: runner.LiveUsage(cost_usd=0.4, input_tokens=40, output_tokens=10)}

        monkeypatch.setattr(runner, "live_usage", _live)

        resp = await client.get("/api/stats")
        body = resp.json()
        assert body["total_cost_usd"] == pytest.approx(1.4)
        assert body["total_input_tokens"] == 140
        assert body["total_output_tokens"] == 60

    async def test_includes_every_concurrent_jobs_live_totals(
        self, client, registry, tmp_path, monkeypatch
    ):
        job1 = await _job_with_usage(registry, tmp_path, "job1", 1.0, 100, 50)
        job2 = await _job_with_usage(registry, tmp_path, "job2", 2.0, 200, 100)

        async def _live(settings, registry):
            return {
                job1.id: runner.LiveUsage(cost_usd=0.4, input_tokens=40, output_tokens=10),
                job2.id: runner.LiveUsage(cost_usd=0.6, input_tokens=60, output_tokens=20),
            }

        monkeypatch.setattr(runner, "live_usage", _live)

        body = (await client.get("/api/stats")).json()
        assert body["total_cost_usd"] == pytest.approx(4.0)
        assert body["total_input_tokens"] == 400
        assert body["total_output_tokens"] == 180

    async def test_non_admin_only_sees_their_own_jobs(
        self, client, registry, tmp_path, no_running_job
    ):
        user = await registry.create_user(
            email="user@test.com", password_hash=hash_password("password123"), role=UserRole.USER
        )
        # Someone else's job (ownerless here, but any non-matching owner works
        # the same) — must not be counted once logged in as `user`.
        await _job_with_usage(registry, tmp_path, "others-job", 9.0, 900, 400)
        await _job_with_usage(registry, tmp_path, "my-job", 1.0, 100, 50, owner_id=user.id)

        login = await client.post(
            "/api/auth/login", json={"email": "user@test.com", "password": "password123"}
        )
        assert login.status_code == 200

        resp = await client.get("/api/stats")
        body = resp.json()
        assert body["job_count"] == 1
        assert body["total_cost_usd"] == pytest.approx(1.0)

    async def test_admin_sees_every_users_jobs(self, client, registry, tmp_path, no_running_job):
        user = await registry.create_user(
            email="user@test.com", password_hash=hash_password("password123"), role=UserRole.USER
        )
        await _job_with_usage(registry, tmp_path, "others-job", 9.0, 900, 400)
        await _job_with_usage(registry, tmp_path, "my-job", 1.0, 100, 50, owner_id=user.id)

        # Still logged in as the default admin from the `client` fixture.
        resp = await client.get("/api/stats")
        body = resp.json()
        assert body["job_count"] == 2
        assert body["total_cost_usd"] == pytest.approx(10.0)


# ── /api/budget ───────────────────────────────────────────────────────────────


class TestBudgetEndpoint:
    async def test_no_ceiling_configured(self, client, no_running_job):
        resp = await client.get("/api/budget")
        assert resp.status_code == 200
        assert resp.json() == {"allocated_usd": None, "spent_usd": 0.0, "remaining_usd": None}

    async def test_reports_remaining_with_a_ceiling(
        self, client, registry, tmp_path, monkeypatch, no_running_job
    ):
        await _job_with_usage(registry, tmp_path, "job1", 5.0, 100, 50)
        settings_with_budget = Settings(
            db_path="ignored",
            config_path=tmp_path / "default.yaml",
            budget_usd=20.0,
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings_with_budget)

        resp = await client.get("/api/budget")
        body = resp.json()
        assert body["allocated_usd"] == 20.0
        assert body["spent_usd"] == pytest.approx(5.0)
        assert body["remaining_usd"] == pytest.approx(15.0)


# ── Enforcement on the write endpoints ────────────────────────────────────────


class TestBudgetEnforcement:
    async def test_create_job_is_blocked_when_budget_is_exhausted(
        self, client, registry, tmp_path, monkeypatch, no_running_job
    ):
        await _job_with_usage(registry, tmp_path, "spent-it-all", 20.0, 1, 1)
        exhausted_settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            projects_dir=tmp_path / "projects",
            pipeline_config={"agents": {}},
            budget_usd=20.0,
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: exhausted_settings)

        resp = await client.post("/api/jobs", json={"topic": "One more article please"})
        assert resp.status_code == 402
        assert "exhausted" in resp.json()["detail"].lower()

    async def test_create_job_proceeds_under_budget(
        self, client, registry, tmp_path, monkeypatch, no_running_job
    ):
        under_settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            projects_dir=tmp_path / "projects",
            pipeline_config={"agents": {}},
            budget_usd=20.0,
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: under_settings)

        async def _noop(*a, **k):
            return None

        monkeypatch.setattr(runner, "start_new", _noop)

        resp = await client.post("/api/jobs", json={"topic": "Plenty of budget left"})
        assert resp.status_code == 201

    async def test_resume_is_blocked_when_budget_is_exhausted(
        self, client, registry, tmp_path, monkeypatch, no_running_job
    ):
        from arti_core.jobs.models import JobStatus

        await _job_with_usage(registry, tmp_path, "spent-it-all", 20.0, 1, 1)
        project = tmp_path / "paused_job"
        project.mkdir()
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project), config={}
        )
        await registry.update_job_status(job.id, JobStatus.PAUSED)

        exhausted_settings = Settings(
            db_path=str(tmp_path / "jobs.db"),
            config_path=tmp_path / "default.yaml",
            projects_dir=tmp_path / "projects",
            pipeline_config={"agents": {}},
            budget_usd=20.0,
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: exhausted_settings)

        resp = await client.post(f"/api/jobs/{job.id}/resume")
        assert resp.status_code == 402
