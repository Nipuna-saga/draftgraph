"""Tests for the job write path: POST /jobs and POST /jobs/{id}/resume.

The runner is monkeypatched throughout — pipeline execution is covered by
test_gates.py's protocol tests; here the contract under test is the endpoints':
what gets created, what starts, and which states are rejected.
"""

from __future__ import annotations

import httpx
import pytest
from arti_core.jobs.models import JobStatus, UserRole
from arti_core.jobs.registry import JobRegistry

from backend import runner
from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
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
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
async def client(settings, registry, monkeypatch) -> httpx.AsyncClient:
    # The write endpoints call get_settings() themselves (they need
    # projects_dir); point it at this test's Settings.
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


@pytest.fixture
def started(monkeypatch) -> dict:
    """Capture runner invocations instead of running the pipeline."""
    calls: dict = {}

    async def fake_start_new(settings, registry, job_id, state):
        calls["new"] = {"job_id": job_id, "state": state}

    async def fake_start_resume(settings, registry, job_id, project_path):
        calls["resume"] = {"job_id": job_id, "project_path": project_path}

    monkeypatch.setattr(runner, "start_new", fake_start_new)
    monkeypatch.setattr(runner, "start_resume", fake_start_resume)
    return calls


# ── POST /jobs ────────────────────────────────────────────────────────────────


class TestCreateJob:
    async def test_creates_job_and_starts_background_run(self, client, registry, settings, started):
        resp = await client.post("/api/jobs", json={"topic": "AI in healthcare", "word_count": 900})
        assert resp.status_code == 201
        body = resp.json()
        assert body["topic"] == "AI in healthcare"
        assert body["status"] == "created"

        job = await registry.get_job(body["id"])
        assert job.preferences == {"word_count": 900, "style": "informative"}
        # Project folder created under this deployment's projects_dir.
        assert job.project_path.startswith(str(settings.projects_dir))

        assert started["new"]["job_id"] == job.id
        state = started["new"]["state"]
        assert state.topic == "AI in healthcare"
        assert state.project_path == job.project_path

    async def test_image_preferences_only_present_when_requested(self, client, registry, started):
        resp = await client.post(
            "/api/jobs",
            json={"topic": "Solar panels at home", "main_image": True, "content_images": 2},
        )
        job = await registry.get_job(resp.json()["id"])
        assert job.preferences["main_image"] is True
        assert job.preferences["content_images"] == 2
        assert job.preferences["image_style"] == "photorealistic"

        resp2 = await client.post("/api/jobs", json={"topic": "No images please"})
        job2 = await registry.get_job(resp2.json()["id"])
        assert "main_image" not in job2.preferences
        assert "image_style" not in job2.preferences

    async def test_advanced_settings_only_present_when_set(self, client, registry, started):
        resp = await client.post(
            "/api/jobs",
            json={
                "topic": "Round robin writing test",
                "writing_strategy": "round_robin",
                "voting_strategy": "unanimous",
                "supervisor_approval_threshold": 6.5,
            },
        )
        job = await registry.get_job(resp.json()["id"])
        assert job.preferences["writing_strategy"] == "round_robin"
        assert job.preferences["voting_strategy"] == "unanimous"
        assert job.preferences["supervisor_approval_threshold"] == 6.5

        resp2 = await client.post("/api/jobs", json={"topic": "Defaults only, please"})
        job2 = await registry.get_job(resp2.json()["id"])
        assert "writing_strategy" not in job2.preferences
        assert "voting_strategy" not in job2.preferences
        assert "supervisor_approval_threshold" not in job2.preferences

    async def test_invalid_advanced_settings_are_422(self, client, started):
        assert (
            await client.post(
                "/api/jobs", json={"topic": "Bad strategy", "writing_strategy": "chaos"}
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/jobs",
                json={"topic": "Bad threshold", "supervisor_approval_threshold": 11},
            )
        ).status_code == 422

    async def test_invalid_body_is_422(self, client, started):
        assert (await client.post("/api/jobs", json={"topic": "ab"})).status_code == 422
        assert (
            await client.post("/api/jobs", json={"topic": "Fine topic", "word_count": 10})
        ).status_code == 422

    async def test_accepts_a_descriptive_custom_style(self, client, registry, started):
        """style has no fixed enum — it's injected as free text into the
        planner prompts, so a persona description like the SPA's "Custom…"
        option produces must fit, not just short preset words."""
        resp = await client.post(
            "/api/jobs",
            json={
                "topic": "The history of the compass",
                "style": "Sherlock Holmes deductive narration",
            },
        )
        assert resp.status_code == 201
        job = await registry.get_job(resp.json()["id"])
        assert job.preferences["style"] == "Sherlock Holmes deductive narration"

    async def test_style_over_max_length_is_422(self, client, started):
        resp = await client.post("/api/jobs", json={"topic": "Fine topic", "style": "x" * 101})
        assert resp.status_code == 422

    async def test_conflicts_while_another_job_runs(self, client, monkeypatch, started):
        async def _busy(settings, registry):
            return "busy-job"

        monkeypatch.setattr(runner, "running_job_id", _busy)
        resp = await client.post("/api/jobs", json={"topic": "A perfectly good topic"})
        assert resp.status_code == 409
        assert "busy-job" in resp.json()["detail"]
        assert "new" not in started  # nothing was created or started


# ── POST /jobs/{id}/resume ───────────────────────────────────────────────────


class TestResumeJob:
    async def _job(self, registry, tmp_path, job_status: JobStatus):
        project = tmp_path / "proj"
        project.mkdir(exist_ok=True)
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project), config={}
        )
        await registry.update_job_status(job.id, job_status)
        return job

    async def test_resumes_paused_job(self, client, registry, tmp_path, started):
        job = await self._job(registry, tmp_path, JobStatus.PAUSED)
        resp = await client.post(f"/api/jobs/{job.id}/resume")
        assert resp.status_code == 202
        assert started["resume"]["job_id"] == job.id
        assert started["resume"]["project_path"] == job.project_path

    async def test_resumes_failed_job(self, client, registry, tmp_path, started):
        job = await self._job(registry, tmp_path, JobStatus.FAILED)
        assert (await client.post(f"/api/jobs/{job.id}/resume")).status_code == 202

    async def test_gated_job_is_redirected_to_the_gate_endpoint(
        self, client, registry, tmp_path, started
    ):
        """Resuming a job that's waiting on an answer would just park it again —
        the error must say where the answer goes instead."""
        job = await self._job(registry, tmp_path, JobStatus.AWAITING_INPUT)
        resp = await client.post(f"/api/jobs/{job.id}/resume")
        assert resp.status_code == 409
        assert "gate" in resp.json()["detail"]
        assert "resume" not in started

    async def test_completed_and_running_jobs_are_409(self, client, registry, tmp_path, started):
        for job_status in (JobStatus.COMPLETED, JobStatus.RUNNING, JobStatus.CREATED):
            job = await self._job(registry, tmp_path, job_status)
            assert (await client.post(f"/api/jobs/{job.id}/resume")).status_code == 409

    async def test_conflicts_while_another_job_runs(
        self, client, registry, tmp_path, monkeypatch, started
    ):
        job = await self._job(registry, tmp_path, JobStatus.PAUSED)

        async def _busy(settings, registry):
            return "busy-job"

        monkeypatch.setattr(runner, "running_job_id", _busy)
        assert (await client.post(f"/api/jobs/{job.id}/resume")).status_code == 409
        assert "resume" not in started
