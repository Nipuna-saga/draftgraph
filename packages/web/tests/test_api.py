"""Tests for the read-only web API (Phase 0).

Uses httpx's ASGI transport so requests go through the real FastAPI app —
routing, dependency resolution, and response validation all included — without
binding a socket. Each test gets its own SQLite file in tmp_path.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from arti_core.jobs.models import JobStatus, StageType, UserRole
from arti_core.jobs.registry import JobRegistry
from arti_core.state import PipelineState
from arti_core.tasks.graph import build_seed_graph

from backend.api import config as config_mod
from backend.api.app import create_app
from backend.api.config import Settings, get_settings
from backend.auth import hash_password
from backend.db import open_registry

# Every test authenticates as this admin by default (see the `client` fixture)
# so existing tests — written before auth existed — keep exercising the same
# "see everything" behavior without change. Tests specifically about
# ownership/roles log in as a different user mid-test via `_login`.
_ADMIN_EMAIL = "admin@test.com"
_ADMIN_PASSWORD = "admin-password-123"

# ── Fixtures ──────────────────────────────────────────────────────────────────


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
    # A few tests below (TestJobOwnership) exercise POST /api/jobs, which
    # reads projects_dir via the module-level cached get_settings() rather
    # than the Settings this fixture built — same reason test_job_write_path.py
    # and test_budget.py monkeypatch it too.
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


async def _login(
    client: httpx.AsyncClient, registry: JobRegistry, email: str, password: str, role: UserRole
) -> str:
    """Create a user and switch `client`'s session cookie to them. Returns the
    new user's id."""
    user = await registry.create_user(email=email, password_hash=hash_password(password), role=role)
    resp = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200
    return user.id


async def _make_job(registry, tmp_path, topic="AI in healthcare", **prefs):
    project_path = tmp_path / f"project_{topic[:8].replace(' ', '_')}"
    project_path.mkdir(parents=True, exist_ok=True)
    return await registry.create_job(
        topic=topic,
        preferences=prefs or {"word_count": 1200, "style": "informative"},
        project_path=str(project_path),
        config={"agents": {}},
    )


# ── Meta ──────────────────────────────────────────────────────────────────────


class TestHealth:
    async def test_health_returns_ok(self, client):
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


# ── Settings resolution ───────────────────────────────────────────────────────


class TestSettings:
    """`get_settings` is cached, so each test clears the cache first."""

    def setup_method(self):
        get_settings.cache_clear()

    def teardown_method(self):
        get_settings.cache_clear()

    def test_env_db_path_wins_over_yaml(self, tmp_path, monkeypatch):
        config = tmp_path / "c.yaml"
        config.write_text("storage:\n  db_path: /from/yaml.db\n")
        monkeypatch.setenv("AGENTIC_CONFIG", str(config))
        monkeypatch.setenv("AGENTIC_DB", "/from/env.db")
        assert get_settings().db_path == "/from/env.db"

    def test_yaml_db_path_used_when_env_absent(self, tmp_path, monkeypatch):
        config = tmp_path / "c.yaml"
        config.write_text("storage:\n  db_path: /from/yaml.db\n")
        monkeypatch.setenv("AGENTIC_CONFIG", str(config))
        monkeypatch.delenv("AGENTIC_DB", raising=False)
        assert get_settings().db_path == "/from/yaml.db"

    def test_missing_config_file_yields_empty_pipeline_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENTIC_CONFIG", str(tmp_path / "nonexistent.yaml"))
        monkeypatch.delenv("AGENTIC_DB", raising=False)
        settings = get_settings()
        assert settings.pipeline_config == {}
        # Falls back to a pipeline-repo-relative DB path rather than crashing.
        assert settings.db_path.endswith("jobs.db")

    def test_agentic_repo_locates_the_pipeline_checkout(self, tmp_path, monkeypatch):
        """AGENTIC_REPO overrides where config/ and data/ are read from."""
        pipeline = tmp_path / "draftgraph"
        (pipeline / "config").mkdir(parents=True)
        (pipeline / "config" / "default.yaml").write_text("storage: {}\n")
        monkeypatch.setenv("AGENTIC_REPO", str(pipeline))
        monkeypatch.delenv("AGENTIC_CONFIG", raising=False)
        monkeypatch.delenv("AGENTIC_DB", raising=False)

        settings = get_settings()
        assert settings.config_path == pipeline / "config" / "default.yaml"
        assert settings.db_path == str(pipeline / "data" / "jobs.db")

    def test_agentic_repo_defaults_to_the_monorepo_root(self, monkeypatch):
        """Default is this checkout's own root (packages/web/tests → three up)."""
        monkeypatch.delenv("AGENTIC_REPO", raising=False)
        monkeypatch.delenv("AGENTIC_CONFIG", raising=False)
        monkeypatch.delenv("AGENTIC_DB", raising=False)

        settings = get_settings()
        repo_root = Path(__file__).resolve().parents[3]
        assert settings.config_path == repo_root / "config" / "default.yaml"
        assert (repo_root / "packages" / "core").is_dir()

    def test_empty_config_file_yields_empty_pipeline_config(self, tmp_path, monkeypatch):
        config = tmp_path / "empty.yaml"
        config.write_text("")
        monkeypatch.setenv("AGENTIC_CONFIG", str(config))
        assert get_settings().pipeline_config == {}

    def test_cors_origins_parsed_from_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENTIC_CONFIG", str(tmp_path / "nope.yaml"))
        monkeypatch.setenv("AGENTIC_CORS_ORIGINS", "https://a.example, https://b.example ,")
        assert get_settings().cors_origins == ("https://a.example", "https://b.example")

    def test_cors_origins_default_when_env_absent(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AGENTIC_CONFIG", str(tmp_path / "nope.yaml"))
        monkeypatch.delenv("AGENTIC_CORS_ORIGINS", raising=False)
        assert "http://localhost:5173" in get_settings().cors_origins


# ── GET /api/jobs ─────────────────────────────────────────────────────────────


class TestListJobs:
    async def test_empty_registry_returns_empty_list(self, client):
        resp = await client.get("/api/jobs")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_lists_jobs_with_projected_fields(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get("/api/jobs")
        assert resp.status_code == 200
        (row,) = resp.json()
        assert row["id"] == job.id
        assert row["topic"] == "AI in healthcare"
        assert row["status"] == "created"
        assert row["word_count"] == 1200
        assert row["style"] == "informative"

    async def test_response_omits_internal_fields(self, client, registry, tmp_path):
        """project_path and config_snapshot must never reach the wire."""
        await _make_job(registry, tmp_path)
        (row,) = (await client.get("/api/jobs")).json()
        assert "project_path" not in row
        assert "config_snapshot" not in row

    async def test_filter_by_status(self, client, registry, tmp_path):
        job1 = await _make_job(registry, tmp_path, topic="Topic A")
        await _make_job(registry, tmp_path, topic="Topic B")
        await registry.update_job_status(job1.id, JobStatus.COMPLETED)

        resp = await client.get("/api/jobs", params={"status": "completed"})
        assert resp.status_code == 200
        rows = resp.json()
        assert len(rows) == 1
        assert rows[0]["id"] == job1.id

    async def test_invalid_status_is_rejected(self, client):
        resp = await client.get("/api/jobs", params={"status": "not-a-status"})
        assert resp.status_code == 422

    async def test_filter_by_tag(self, client, registry, tmp_path):
        job1 = await _make_job(registry, tmp_path, topic="Topic A")
        await _make_job(registry, tmp_path, topic="Topic B")
        await registry.tag_job(job1.id, ["client-work"])

        rows = (await client.get("/api/jobs", params={"tag": "client-work"})).json()
        assert len(rows) == 1
        assert rows[0]["tags"] == ["client-work"]

    async def test_search_by_topic_substring(self, client, registry, tmp_path):
        await _make_job(registry, tmp_path, topic="AI in healthcare")
        await _make_job(registry, tmp_path, topic="Climate change")

        rows = (await client.get("/api/jobs", params={"search": "healthcare"})).json()
        assert len(rows) == 1
        assert "healthcare" in rows[0]["topic"]

    async def test_limit_bounds_are_enforced(self, client):
        assert (await client.get("/api/jobs", params={"limit": 0})).status_code == 422
        assert (await client.get("/api/jobs", params={"limit": 500})).status_code == 422


# ── GET /api/jobs/{id} ────────────────────────────────────────────────────────


class TestGetJob:
    async def test_returns_detail_fields(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == job.id
        assert body["revision_count"] == 0
        assert body["preferences"]["word_count"] == 1200

    async def test_resolves_partial_id(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id[:8]}")
        assert resp.status_code == 200
        assert resp.json()["id"] == job.id

    async def test_unknown_id_returns_404(self, client):
        resp = await client.get("/api/jobs/doesnotexist")
        assert resp.status_code == 404

    async def test_ambiguous_partial_id_returns_409(self, client, settings, monkeypatch):
        """A prefix matching several jobs is a client disambiguation problem, not
        a server error. Forced directly rather than by hunting for two random
        UUIDs that share a prefix."""
        from arti_core.jobs.registry import AmbiguousJobIdError

        async def _ambiguous(job_id: str):
            raise AmbiguousJobIdError(f"Multiple jobs match '{job_id}': ['aaa', 'aab']")

        monkeypatch.setattr(client._transport.app.state.registry, "get_job", _ambiguous)
        resp = await client.get("/api/jobs/a")
        assert resp.status_code == 409
        assert "Multiple jobs match" in resp.json()["detail"]

    async def test_error_field_surfaced_for_failed_job(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        await registry.update_job_status(job.id, JobStatus.FAILED, error="provider down")
        body = (await client.get(f"/api/jobs/{job.id}")).json()
        assert body["status"] == "failed"
        assert body["error"] == "provider down"


# ── GET /api/jobs/{id}/stages ─────────────────────────────────────────────────


class TestJobStages:
    async def test_returns_empty_for_job_with_no_stages(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id}/stages")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_returns_stage_audit_trail(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        stage = await registry.create_stage(
            job.id, StageType.RESEARCH, "Research (google)", agent_role="researcher_2"
        )
        await registry.start_stage(stage.id, model_used="gemini-2.5-pro")
        await registry.complete_stage(stage.id, tokens_used=1500)

        (row,) = (await client.get(f"/api/jobs/{job.id}/stages")).json()
        assert row["stage_label"] == "Research (google)"
        assert row["status"] == "completed"
        assert row["agent_role"] == "researcher_2"
        assert row["model_used"] == "gemini-2.5-pro"
        assert row["tokens_used"] == 1500

    async def test_failed_stage_includes_error(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
        await registry.start_stage(stage.id)
        await registry.fail_stage(stage.id, "rate limited")

        (row,) = (await client.get(f"/api/jobs/{job.id}/stages")).json()
        assert row["status"] == "failed"
        assert row["error"] == "rate limited"

    async def test_unknown_job_returns_404(self, client):
        assert (await client.get("/api/jobs/nope/stages")).status_code == 404


# ── GET /api/jobs/{id}/tasks ──────────────────────────────────────────────────


class TestJobTasks:
    """The endpoint reads `jobs.state` from the database, not the job folder's
    state.json — that's what lets the API run without access to the worker's
    filesystem."""

    async def test_returns_task_graph_snapshot(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        state = PipelineState(
            job_id=job.id, topic=job.topic, preferences={}, project_path=job.project_path
        )
        state.tasks = build_seed_graph(state, [("researcher_1", "qwen", "qwen-plus")])
        await registry.save_state(job.id, state.model_dump(mode="json"))

        resp = await client.get(f"/api/jobs/{job.id}/tasks")
        assert resp.status_code == 200
        by_id = {r["id"]: r for r in resp.json()}
        assert by_id["plan_queries"]["status"] == "pending"
        assert by_id["research:researcher_1"]["critical"] is False
        assert by_id["merge_research"]["depends_on"] == ["research:researcher_1"]

    async def test_no_checkpoint_returns_empty_list(self, client, registry, tmp_path):
        """A job that has not run yet has no stored state. That's a normal state
        the dashboard renders as an empty graph, not an error."""
        job = await _make_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id}/tasks")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_ignores_state_json_on_disk(self, client, registry, tmp_path):
        """Regression guard: state.json is a debugging artifact now. Even a
        corrupt one must not affect this endpoint."""
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "state.json").write_text("{ not valid json")

        resp = await client.get(f"/api/jobs/{job.id}/tasks")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_malformed_stored_state_returns_422(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        # Valid JSON, but not a valid PipelineState (topic/project_path missing).
        await registry.save_state(job.id, {"nonsense": True})

        resp = await client.get(f"/api/jobs/{job.id}/tasks")
        assert resp.status_code == 422
        assert "could not be parsed" in resp.json()["detail"]

    async def test_legacy_state_without_tasks_returns_empty_list(self, client, registry, tmp_path):
        """Checkpoints written before task-graph tracking have no `tasks` key."""
        job = await _make_job(registry, tmp_path)
        await registry.save_state(
            job.id,
            {"topic": job.topic, "preferences": {}, "project_path": job.project_path},
        )

        resp = await client.get(f"/api/jobs/{job.id}/tasks")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_unknown_job_returns_404(self, client):
        assert (await client.get("/api/jobs/nope/tasks")).status_code == 404


# ── GET /api/jobs/{id}/cost ───────────────────────────────────────────────────


def _usage_session(
    provider="anthropic",
    model="claude-sonnet-4-6",
    calls=1,
    inp=1000,
    out=500,
    cost=0.01,
    images=None,
):
    return {
        "timestamp": "2026-08-11T06:40:36",
        "providers": [
            {
                "provider": provider,
                "model": model,
                "calls": calls,
                "input": inp,
                "output": out,
                "total": inp + out,
                "cost": cost,
            }
        ],
        "images": images or {"model": "", "generated": 0, "failed": 0, "cost": 0.0},
    }


class TestJobCost:
    async def test_missing_usage_file_returns_zeros(self, client, registry, tmp_path):
        """A job that never finished a run has no usage.json — that's $0.00, not
        an error the dashboard has to special-case."""
        job = await _make_job(registry, tmp_path)
        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert body["per_model"] == []
        assert body["total_cost_usd"] == 0.0
        assert body["sessions"] == 0

    async def test_corrupt_usage_file_returns_zeros(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "usage.json").write_text("{ not json")
        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert body["total_cost_usd"] == 0.0

    async def test_aggregates_single_session(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "usage.json").write_text(json.dumps([_usage_session()]))

        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert body["sessions"] == 1
        assert body["total_input_tokens"] == 1000
        assert body["total_output_tokens"] == 500
        assert body["total_cost_usd"] == pytest.approx(0.01)
        (row,) = body["per_model"]
        assert row["provider"] == "anthropic"
        assert row["calls"] == 1

    async def test_sums_same_model_across_sessions(self, client, registry, tmp_path):
        """Resumed jobs append a session per run; the same model must be summed,
        not listed twice."""
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "usage.json").write_text(
            json.dumps([_usage_session(cost=0.01), _usage_session(cost=0.02)])
        )

        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert body["sessions"] == 2
        assert len(body["per_model"]) == 1
        assert body["per_model"][0]["calls"] == 2
        assert body["total_cost_usd"] == pytest.approx(0.03)

    async def test_sorts_models_by_cost_descending(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        session = _usage_session()
        session["providers"].append(
            {
                "provider": "openai",
                "model": "gpt-5.4",
                "calls": 3,
                "input": 9000,
                "output": 4000,
                "total": 13000,
                "cost": 0.50,
            }
        )
        (Path(job.project_path) / "usage.json").write_text(json.dumps([session]))

        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert [m["model"] for m in body["per_model"]] == ["gpt-5.4", "claude-sonnet-4-6"]

    async def test_includes_image_generation_cost(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "usage.json").write_text(
            json.dumps(
                [
                    _usage_session(
                        cost=0.10,
                        images={"model": "imagen-3", "generated": 4, "failed": 1, "cost": 0.16},
                    )
                ]
            )
        )

        body = (await client.get(f"/api/jobs/{job.id}/cost")).json()
        assert body["images"]["generated"] == 4
        assert body["images"]["failed"] == 1
        # Image spend is included in the job total, not just reported alongside.
        assert body["total_cost_usd"] == pytest.approx(0.26)

    async def test_unknown_job_returns_404(self, client):
        assert (await client.get("/api/jobs/nope/cost")).status_code == 404


class TestJobCostEstimate:
    async def test_no_completed_jobs_is_204(self, client):
        resp = await client.get("/api/jobs/cost-estimate?word_count=1200")
        assert resp.status_code == 204

    async def test_reflects_real_completed_job_data(self, client, registry, tmp_path):
        user_id = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        project = tmp_path / "done"
        project.mkdir()
        job = await registry.create_job(
            topic="Done",
            preferences={"word_count": 1200},
            project_path=str(project),
            config={},
            owner_id=user_id,
        )
        (project / "usage.json").write_text(json.dumps([_usage_session(cost=2.5)]))
        await registry.update_job_status(job.id, JobStatus.COMPLETED)

        resp = await client.get("/api/jobs/cost-estimate?word_count=1200")
        assert resp.status_code == 200
        body = resp.json()
        assert body["sample_size"] == 1
        assert body["avg_cost_usd"] == pytest.approx(2.5)
        assert body["matched_by_word_count"] is True

    async def test_another_users_completed_jobs_are_not_included(self, client, registry, tmp_path):
        other_id = await _login(client, registry, "other@test.com", "password123", UserRole.USER)
        project = tmp_path / "others"
        project.mkdir()
        job = await registry.create_job(
            topic="Others",
            preferences={"word_count": 1200},
            project_path=str(project),
            config={},
            owner_id=other_id,
        )
        (project / "usage.json").write_text(json.dumps([_usage_session(cost=999.0)]))
        await registry.update_job_status(job.id, JobStatus.COMPLETED)

        await _login(client, registry, "me@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/jobs/cost-estimate?word_count=1200")
        assert resp.status_code == 204


# ── POST /jobs/suggest-topics ────────────────────────────────────────────────


class TestSuggestTopics:
    def _configure_topic_suggester(self, settings) -> None:
        settings.pipeline_config["agents"]["topic_suggester"] = {
            "provider": "anthropic",
            "model": "claude-sonnet-4-6",
        }

    async def test_returns_generated_topics(self, client, settings, monkeypatch):
        from arti_core.models.anthropic_provider import AnthropicProvider

        self._configure_topic_suggester(settings)
        monkeypatch.setattr(
            AnthropicProvider, "complete", AsyncMock(return_value='["Topic A", "Topic B"]')
        )

        resp = await client.post("/api/jobs/suggest-topics", json={"count": 2})

        assert resp.status_code == 200
        assert resp.json() == {"topics": ["Topic A", "Topic B"]}

    async def test_hint_is_accepted(self, client, settings, monkeypatch):
        from arti_core.models.anthropic_provider import AnthropicProvider

        self._configure_topic_suggester(settings)
        mock_complete = AsyncMock(return_value='["Topic A"]')
        monkeypatch.setattr(AnthropicProvider, "complete", mock_complete)

        resp = await client.post(
            "/api/jobs/suggest-topics", json={"hint": "cost of living", "count": 1}
        )

        assert resp.status_code == 200
        assert "cost of living" in mock_complete.call_args.kwargs["user_prompt"]

    async def test_upstream_failure_returns_502(self, client, settings, monkeypatch):
        from arti_core.models.anthropic_provider import AnthropicProvider

        self._configure_topic_suggester(settings)

        async def _boom(*args, **kwargs):
            raise RuntimeError("upstream down")

        monkeypatch.setattr(AnthropicProvider, "complete", _boom)

        resp = await client.post("/api/jobs/suggest-topics", json={})

        assert resp.status_code == 502


# ── POST /jobs/{id}/cancel ───────────────────────────────────────────────────


class TestCancelJob:
    async def test_returns_409_when_job_is_not_running(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)

        resp = await client.post(f"/api/jobs/{job.id}/cancel")

        assert resp.status_code == 409
        assert "only a running job can be stopped" in resp.json()["detail"]

    async def test_returns_409_when_nothing_is_actually_running_in_process(
        self, client, registry, tmp_path
    ):
        """Status says RUNNING but the in-process runner has no matching
        task (e.g. after an API restart) — CannotCancelError maps to 409,
        not a 500."""
        job = await _make_job(registry, tmp_path)
        await registry.update_job_status(job.id, JobStatus.RUNNING)

        resp = await client.post(f"/api/jobs/{job.id}/cancel")

        assert resp.status_code == 409

    async def test_cancels_the_in_process_running_task(self, client, registry, tmp_path):
        from backend import runner

        job = await _make_job(registry, tmp_path)
        await registry.update_job_status(job.id, JobStatus.RUNNING)

        class FakeOrchestrator:
            cancel_reason: str | None = None

        fake_orch = FakeOrchestrator()
        task = asyncio.ensure_future(asyncio.sleep(10))
        runner._orchestrators[job.id] = fake_orch
        runner._running[job.id] = task
        try:
            resp = await client.post(f"/api/jobs/{job.id}/cancel")

            assert resp.status_code == 202
            assert fake_orch.cancel_reason == "Cancelled by user"
        finally:
            runner._running.pop(job.id, None)
            runner._orchestrators.pop(job.id, None)
            task.cancel()


# ── DELETE /jobs/{id} ─────────────────────────────────────────────────────────


class TestDeleteJob:
    async def test_admin_can_delete_a_job(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)

        resp = await client.delete(f"/api/jobs/{job.id}")

        assert resp.status_code == 204
        assert not Path(job.project_path).exists()
        get_resp = await client.get(f"/api/jobs/{job.id}")
        assert get_resp.status_code == 404

    async def test_non_admin_cannot_delete_a_job(self, client, registry, tmp_path):
        user_id = await _login(client, registry, "me@test.com", "password123", UserRole.USER)
        project_path = tmp_path / "mine"
        project_path.mkdir()
        job = await registry.create_job(
            topic="Mine",
            preferences={},
            project_path=str(project_path),
            config={},
            owner_id=user_id,
        )

        resp = await client.delete(f"/api/jobs/{job.id}")

        assert resp.status_code == 403
        assert Path(job.project_path).exists()

    async def test_cannot_delete_a_running_job(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        await registry.update_job_status(job.id, JobStatus.RUNNING)

        resp = await client.delete(f"/api/jobs/{job.id}")

        assert resp.status_code == 409
        get_resp = await client.get(f"/api/jobs/{job.id}")
        assert get_resp.status_code == 200

    async def test_admin_can_delete_another_users_job(self, client, registry, tmp_path):
        user_a = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        job = await registry.create_job(
            topic="A's article",
            preferences={},
            project_path=str(tmp_path / "a_project"),
            config={},
            owner_id=user_a,
        )

        await client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        resp = await client.delete(f"/api/jobs/{job.id}")

        assert resp.status_code == 204


# ── /jobs/{id}/article and /jobs/{id}/images ─────────────────────────────────


class TestJobArticle:
    async def test_prefers_article_with_images(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        final = Path(job.project_path) / "final"
        final.mkdir()
        (final / "article.md").write_text("# Plain")
        (final / "article_with_images.md").write_text("# Illustrated\n![x](../images/x.png)")

        resp = await client.get(f"/api/jobs/{job.id}/article")
        assert resp.status_code == 200
        assert resp.json() == {
            "markdown": "# Illustrated\n![x](../images/x.png)",
            "has_images": True,
        }

    async def test_falls_back_to_plain_article(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        final = Path(job.project_path) / "final"
        final.mkdir()
        (final / "article.md").write_text("# Plain")

        resp = await client.get(f"/api/jobs/{job.id}/article")
        assert resp.status_code == 200
        assert resp.json()["has_images"] is False

    async def test_no_article_is_404(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        assert (await client.get(f"/api/jobs/{job.id}/article")).status_code == 404

    async def test_prefers_the_database_column_over_disk(self, client, registry, tmp_path):
        """The whole point: this must not need filesystem access to the job
        folder — verified here by giving disk a *different* (stale) answer."""
        job = await _make_job(registry, tmp_path)
        final = Path(job.project_path) / "final"
        final.mkdir()
        (final / "article_with_images.md").write_text("# Stale disk copy")
        await registry.save_final_article(job.id, "# Fresh DB copy", has_images=True)

        resp = await client.get(f"/api/jobs/{job.id}/article")
        assert resp.status_code == 200
        assert resp.json() == {"markdown": "# Fresh DB copy", "has_images": True}

    async def test_falls_back_to_disk_for_pre_migration_jobs(self, client, registry, tmp_path):
        """A job that finished before this column existed has no DB copy —
        must still read the file, not 404."""
        job = await _make_job(registry, tmp_path)
        final = Path(job.project_path) / "final"
        final.mkdir()
        (final / "article.md").write_text("# From disk, no DB row set")

        resp = await client.get(f"/api/jobs/{job.id}/article")
        assert resp.status_code == 200
        assert resp.json()["markdown"] == "# From disk, no DB row set"


class TestJobImages:
    async def test_serves_generated_image(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        images = Path(job.project_path) / "images"
        images.mkdir()
        (images / "main.png").write_bytes(b"\x89PNG fake")

        resp = await client.get(f"/api/jobs/{job.id}/images/main.png")
        assert resp.status_code == 200
        assert resp.content == b"\x89PNG fake"

    async def test_non_image_and_missing_files_are_404(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        images = Path(job.project_path) / "images"
        images.mkdir()
        (images / "prompts.json").write_text("{}")

        assert (await client.get(f"/api/jobs/{job.id}/images/prompts.json")).status_code == 404
        assert (await client.get(f"/api/jobs/{job.id}/images/ghost.png")).status_code == 404

    async def test_traversal_cannot_escape_the_images_dir(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        (Path(job.project_path) / "images").mkdir()
        secret = Path(job.project_path) / "state.json"
        secret.write_text("secret")

        resp = await client.get(f"/api/jobs/{job.id}/images/..%2Fstate.json")
        assert resp.status_code == 404


# ── Lifespan: procrastinate app must be opened for Postgres deployments ──────


class TestLifespanOpensQueueApp:
    async def test_postgres_settings_open_the_queue_apps_pool(self, tmp_path, monkeypatch):
        """POST /jobs defers via run_pipeline_job.defer_async, which needs
        queue_app.app's connection pool open — a real bug found by actually
        creating a job through a running server: the API process only ever
        opened the registry, never the procrastinate app, so every job
        creation 500'd with procrastinate.exceptions.AppNotOpen."""
        import backend.queue_app as queue_app_module

        opened = {"entered": False, "exited": False}

        class FakeContext:
            async def __aenter__(self):
                opened["entered"] = True
                return self

            async def __aexit__(self, *exc):
                opened["exited"] = True
                return False

        class FakeQueueApp:
            def open_async(self):
                return FakeContext()

        monkeypatch.setattr(queue_app_module, "app", FakeQueueApp())

        import backend.api.app as app_module

        class FakeRegistry:
            async def initialize(self):
                return None

        # Avoids actually dialing a Postgres host during lifespan startup —
        # only the queue app's open/close is under test here.
        monkeypatch.setattr(app_module, "open_registry", lambda settings: FakeRegistry())

        pg_settings = Settings(
            db_path=str(tmp_path / "unused.db"),
            config_path=tmp_path / "default.yaml",
            db_url="postgresql+asyncpg://user:pw@localhost/agentic",
        )
        app = create_app(pg_settings)

        async with app.router.lifespan_context(app):
            assert opened["entered"] is True
            assert opened["exited"] is False
        assert opened["exited"] is True

    async def test_sqlite_settings_never_touch_the_queue_app(self, tmp_path, monkeypatch):
        import backend.queue_app as queue_app_module

        touched = {"opened": False}

        class FakeQueueApp:
            def open_async(self):
                touched["opened"] = True
                raise AssertionError("should not be called for a SQLite deployment")

        monkeypatch.setattr(queue_app_module, "app", FakeQueueApp())

        sqlite_settings = Settings(
            db_path=str(tmp_path / "jobs.db"), config_path=tmp_path / "default.yaml"
        )
        app = create_app(sqlite_settings)
        async with app.router.lifespan_context(app):
            pass
        assert touched["opened"] is False


# ── /jobs/{id}/artifact ───────────────────────────────────────────────────────


class TestJobArtifact:
    async def test_serves_a_research_file(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        research_dir = Path(job.project_path) / "research"
        research_dir.mkdir()
        (research_dir / "qwen_synthesis.md").write_text("# Findings\n\nSome notes.")

        resp = await client.get(
            f"/api/jobs/{job.id}/artifact", params={"path": "research/qwen_synthesis.md"}
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "path": "research/qwen_synthesis.md",
            "content": "# Findings\n\nSome notes.",
        }

    async def test_missing_file_is_404(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get(
            f"/api/jobs/{job.id}/artifact", params={"path": "research/ghost.md"}
        )
        assert resp.status_code == 404

    async def test_traversal_cannot_escape_the_project_dir(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        secret = tmp_path / "secret.txt"
        secret.write_text("do not serve this")

        resp = await client.get(f"/api/jobs/{job.id}/artifact", params={"path": "../secret.txt"})
        assert resp.status_code == 404

    async def test_binary_file_is_415(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        images_dir = Path(job.project_path) / "images"
        images_dir.mkdir()
        (images_dir / "main.png").write_bytes(b"\x89PNG\x00\x01\x02\xff\xfe")

        resp = await client.get(f"/api/jobs/{job.id}/artifact", params={"path": "images/main.png"})
        assert resp.status_code == 415


# ── /jobs/{id}/review ─────────────────────────────────────────────────────────


class TestJobReview:
    async def test_no_checkpoint_returns_empty(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        resp = await client.get(f"/api/jobs/{job.id}/review")
        assert resp.status_code == 200
        assert resp.json() == {"verdicts": [], "revision_history": []}

    async def test_returns_verdicts_and_revision_history(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        from arti_core.state import SupervisorVerdict

        state = PipelineState(topic="T", preferences={}, project_path=job.project_path)
        state.supervisor_verdicts = [
            SupervisorVerdict(
                supervisor_id="anthropic",
                section_id="s0",
                score=6.5,
                verdict="revise",
                feedback="Needs more specifics.",
                plan_adherence=True,
            )
        ]
        state.revision_history = [
            {"round": 1, "revised_sections": ["s0"], "avg_scores": {"s0": 6.5}}
        ]
        await registry.save_state(job.id, state.model_dump(mode="json"))

        resp = await client.get(f"/api/jobs/{job.id}/review")
        assert resp.status_code == 200
        body = resp.json()
        assert body["verdicts"][0]["section_id"] == "s0"
        assert body["verdicts"][0]["verdict"] == "revise"
        assert body["revision_history"][0]["revised_sections"] == ["s0"]

    async def test_malformed_state_returns_422(self, client, registry, tmp_path):
        job = await _make_job(registry, tmp_path)
        await registry.save_state(job.id, {"not": "a valid pipeline state"})
        resp = await client.get(f"/api/jobs/{job.id}/review")
        assert resp.status_code == 422


# ── Auth ──────────────────────────────────────────────────────────────────────


class TestAuth:
    async def test_login_success_sets_a_session_cookie(self, client):
        resp = await client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        assert resp.status_code == 200
        assert resp.json()["email"] == _ADMIN_EMAIL
        assert "session" in resp.cookies

    async def test_login_wrong_password_is_401(self, client):
        resp = await client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": "wrong"}
        )
        assert resp.status_code == 401

    async def test_login_unknown_email_is_401(self, client):
        resp = await client.post(
            "/api/auth/login", json={"email": "nobody@test.com", "password": "whatever"}
        )
        assert resp.status_code == 401

    async def test_me_without_cookie_is_401(self, client):
        await client.post("/api/auth/logout")
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 401

    async def test_me_with_cookie_returns_the_user(self, client):
        resp = await client.get("/api/auth/me")
        assert resp.status_code == 200
        assert resp.json()["email"] == _ADMIN_EMAIL
        assert resp.json()["role"] == "admin"

    async def test_logout_clears_the_session(self, client):
        assert (await client.get("/api/auth/me")).status_code == 200
        await client.post("/api/auth/logout")
        assert (await client.get("/api/auth/me")).status_code == 401


# ── Admin: user management ──────────────────────────────────────────────────


class TestAdminUsers:
    async def test_non_admin_cannot_list_users(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/admin/users")
        assert resp.status_code == 403

    async def test_non_admin_cannot_create_users(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.post(
            "/api/admin/users",
            json={"email": "new@test.com", "password": "password123", "role": "user"},
        )
        assert resp.status_code == 403

    async def test_admin_can_list_users(self, client, registry):
        resp = await client.get("/api/admin/users")
        assert resp.status_code == 200
        emails = [u["email"] for u in resp.json()]
        assert _ADMIN_EMAIL in emails

    async def test_admin_can_create_a_user(self, client):
        resp = await client.post(
            "/api/admin/users",
            json={"email": "new@test.com", "password": "password123", "role": "user"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["email"] == "new@test.com"
        assert body["role"] == "user"
        assert "password" not in body
        assert "password_hash" not in body

    async def test_duplicate_email_is_409(self, client):
        await client.post(
            "/api/admin/users",
            json={"email": "dup@test.com", "password": "password123", "role": "user"},
        )
        resp = await client.post(
            "/api/admin/users",
            json={"email": "dup@test.com", "password": "password123", "role": "user"},
        )
        assert resp.status_code == 409

    async def test_short_password_is_422(self, client):
        resp = await client.post(
            "/api/admin/users",
            json={"email": "short@test.com", "password": "short", "role": "user"},
        )
        assert resp.status_code == 422


class TestAdminModelSettings:
    async def test_non_admin_cannot_list_model_settings(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/admin/model-settings")
        assert resp.status_code == 403

    async def test_non_admin_cannot_update_model_settings(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openrouter", "model": "anthropic/claude-opus-5"},
        )
        assert resp.status_code == 403

    async def test_lists_yaml_defaults_when_no_override_exists(self, client, settings, monkeypatch):
        settings_with_agents = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {"researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}}
            },
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings_with_agents)
        resp = await client.get("/api/admin/model-settings")
        assert resp.status_code == 200
        body = resp.json()
        assert body == [
            {
                "role": "researcher_1",
                "provider": "anthropic",
                "model": "claude-sonnet-5",
                "updated_at": None,
            }
        ]

    async def test_update_then_list_reflects_the_override(self, client, settings, monkeypatch):
        settings_with_agents = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {"researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}}
            },
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings_with_agents)
        update = await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openrouter", "model": "anthropic/claude-opus-5"},
        )
        assert update.status_code == 200
        assert update.json()["provider"] == "openrouter"
        assert update.json()["updated_at"] is not None

        resp = await client.get("/api/admin/model-settings")
        settings_by_role = {s["role"]: s for s in resp.json()}
        assert settings_by_role["researcher_1"]["provider"] == "openrouter"
        assert settings_by_role["researcher_1"]["model"] == "anthropic/claude-opus-5"

    async def test_non_admin_cannot_list_openrouter_models(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/admin/openrouter/models")
        assert resp.status_code == 403

    async def test_admin_can_list_openrouter_models(self, client, monkeypatch):
        from backend.openrouter import OpenRouterModel

        async def _fake_catalog(**kwargs):
            return [
                OpenRouterModel(
                    id="anthropic/claude-sonnet-4.6",
                    name="Claude Sonnet 4.6",
                    prompt_price=0.000003,
                    completion_price=0.000015,
                    context_length=200000,
                )
            ]

        monkeypatch.setattr("backend.api.routers.admin.fetch_openrouter_catalog", _fake_catalog)
        resp = await client.get("/api/admin/openrouter/models")
        assert resp.status_code == 200
        assert resp.json() == [
            {
                "id": "anthropic/claude-sonnet-4.6",
                "name": "Claude Sonnet 4.6",
                "prompt_price": 0.000003,
                "completion_price": 0.000015,
                "context_length": 200000,
            }
        ]

    async def test_non_admin_cannot_reset_model_setting(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.delete("/api/admin/model-settings/researcher_1")
        assert resp.status_code == 403

    async def test_reset_clears_the_override_and_falls_back_to_default(
        self, client, settings, monkeypatch
    ):
        settings_with_agents = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {"researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}}
            },
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings_with_agents)
        await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openrouter", "model": "anthropic/claude-opus-5"},
        )

        resp = await client.delete("/api/admin/model-settings/researcher_1")
        assert resp.status_code == 200
        assert resp.json() == {
            "role": "researcher_1",
            "provider": "anthropic",
            "model": "claude-sonnet-5",
            "updated_at": None,
        }

        listed = await client.get("/api/admin/model-settings")
        by_role = {s["role"]: s for s in listed.json()}
        assert by_role["researcher_1"]["provider"] == "anthropic"

    async def test_reset_unknown_role_is_404(self, client, settings, monkeypatch):
        monkeypatch.setattr(
            config_mod,
            "get_settings",
            lambda: Settings(
                db_path=settings.db_path, config_path=settings.config_path, pipeline_config={}
            ),
        )
        resp = await client.delete("/api/admin/model-settings/no_such_role")
        assert resp.status_code == 404


class TestAdminModelProfiles:
    def _settings_with_agents(self, settings) -> Settings:
        return Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {
                    "researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"},
                    "section_writer": {"provider": "google", "model": "gemini-2.5-pro"},
                }
            },
        )

    async def test_non_admin_cannot_list_model_profiles(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/admin/model-profiles")
        assert resp.status_code == 403

    async def test_empty_by_default(self, client):
        resp = await client.get("/api/admin/model-profiles")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_create_snapshots_the_currently_effective_settings(
        self, client, settings, monkeypatch
    ):
        monkeypatch.setattr(
            config_mod, "get_settings", lambda: self._settings_with_agents(settings)
        )
        # researcher_1 has an active override; section_writer stays on the
        # YAML default — both must still land in the saved snapshot.
        await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openrouter", "model": "anthropic/claude-opus-5"},
        )

        resp = await client.post("/api/admin/model-profiles", json={"name": "My combo"})

        assert resp.status_code == 201
        body = resp.json()
        assert body["name"] == "My combo"
        assert body["assignments"]["researcher_1"] == {
            "provider": "openrouter",
            "model": "anthropic/claude-opus-5",
        }
        assert body["assignments"]["section_writer"] == {
            "provider": "google",
            "model": "gemini-2.5-pro",
        }

    async def test_duplicate_name_is_409(self, client, settings, monkeypatch):
        monkeypatch.setattr(
            config_mod, "get_settings", lambda: self._settings_with_agents(settings)
        )
        await client.post("/api/admin/model-profiles", json={"name": "My combo"})
        resp = await client.post("/api/admin/model-profiles", json={"name": "My combo"})
        assert resp.status_code == 409

    async def test_apply_upserts_every_role_in_the_profile(self, client, settings, monkeypatch):
        monkeypatch.setattr(
            config_mod, "get_settings", lambda: self._settings_with_agents(settings)
        )
        created = await client.post("/api/admin/model-profiles", json={"name": "Cheap"})
        profile_id = created.json()["id"]

        # Change researcher_1 away from what the profile captured, to prove
        # apply actually restores it rather than being a no-op.
        await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openai", "model": "gpt-5.4"},
        )

        resp = await client.post(f"/api/admin/model-profiles/{profile_id}/apply")

        assert resp.status_code == 200
        by_role = {s["role"]: s for s in resp.json()}
        assert by_role["researcher_1"]["provider"] == "anthropic"
        assert by_role["researcher_1"]["model"] == "claude-sonnet-5"

    async def test_apply_unknown_profile_is_404(self, client):
        resp = await client.post("/api/admin/model-profiles/does-not-exist/apply")
        assert resp.status_code == 404

    async def test_delete_removes_the_profile(self, client, settings, monkeypatch):
        monkeypatch.setattr(
            config_mod, "get_settings", lambda: self._settings_with_agents(settings)
        )
        created = await client.post("/api/admin/model-profiles", json={"name": "Cheap"})
        profile_id = created.json()["id"]

        resp = await client.delete(f"/api/admin/model-profiles/{profile_id}")
        assert resp.status_code == 204

        listed = await client.get("/api/admin/model-profiles")
        assert listed.json() == []

    async def test_non_admin_cannot_create_or_apply_or_delete(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        assert (
            await client.post("/api/admin/model-profiles", json={"name": "x"})
        ).status_code == 403
        assert (await client.post("/api/admin/model-profiles/some-id/apply")).status_code == 403
        assert (await client.delete("/api/admin/model-profiles/some-id")).status_code == 403


class TestModelUsageHistory:
    async def test_non_admin_cannot_get_usage_history(self, client, registry):
        await _login(client, registry, "regular@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/admin/model-settings/researcher_1/usage-history")
        assert resp.status_code == 403

    async def test_unknown_role_is_404(self, client, settings, monkeypatch):
        monkeypatch.setattr(
            config_mod,
            "get_settings",
            lambda: Settings(
                db_path=settings.db_path, config_path=settings.config_path, pipeline_config={}
            ),
        )
        resp = await client.get("/api/admin/model-settings/no_such_role/usage-history")
        assert resp.status_code == 404

    async def test_recognized_role_with_no_history_returns_zero_not_404(
        self, client, settings, monkeypatch
    ):
        monkeypatch.setattr(
            config_mod,
            "get_settings",
            lambda: Settings(
                db_path=settings.db_path,
                config_path=settings.config_path,
                pipeline_config={
                    "agents": {
                        "researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}
                    }
                },
            ),
        )
        resp = await client.get("/api/admin/model-settings/researcher_1/usage-history")
        assert resp.status_code == 200
        assert resp.json() == {
            "provider": "anthropic",
            "model": "claude-sonnet-5",
            "avg_input_tokens": 0.0,
            "avg_output_tokens": 0.0,
            "sample_calls": 0,
        }

    async def test_uses_the_admin_override_when_one_exists(self, client, settings, monkeypatch):
        settings_with_agents = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {"researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}}
            },
        )
        monkeypatch.setattr(config_mod, "get_settings", lambda: settings_with_agents)
        await client.put(
            "/api/admin/model-settings/researcher_1",
            json={"provider": "openrouter", "model": "anthropic/claude-opus-5"},
        )

        resp = await client.get("/api/admin/model-settings/researcher_1/usage-history")
        assert resp.status_code == 200
        assert resp.json()["provider"] == "openrouter"
        assert resp.json()["model"] == "anthropic/claude-opus-5"

    async def test_reflects_real_completed_stage_data(
        self, client, registry, tmp_path, settings, monkeypatch
    ):
        monkeypatch.setattr(
            config_mod,
            "get_settings",
            lambda: Settings(
                db_path=settings.db_path,
                config_path=settings.config_path,
                pipeline_config={
                    "agents": {
                        "researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}
                    }
                },
            ),
        )
        job = await _make_job(registry, tmp_path)
        s1 = await registry.create_stage(
            job.id, StageType.RESEARCH, "R1", agent_role="researcher_1"
        )
        s2 = await registry.create_stage(
            job.id, StageType.RESEARCH, "R2", agent_role="researcher_1"
        )
        await registry.start_stage(s1.id)
        await registry.complete_stage(s1.id, input_tokens=100, output_tokens=20)
        await registry.start_stage(s2.id)
        await registry.complete_stage(s2.id, input_tokens=200, output_tokens=40)

        resp = await client.get("/api/admin/model-settings/researcher_1/usage-history")
        assert resp.status_code == 200
        body = resp.json()
        assert body["sample_calls"] == 2
        assert body["avg_input_tokens"] == pytest.approx(150.0)
        assert body["avg_output_tokens"] == pytest.approx(30.0)


# ── Per-user job scoping ──────────────────────────────────────────────────────


class TestJobOwnership:
    # These use registry.create_job(owner_id=...) directly rather than
    # POST /api/jobs, which would spawn a real background pipeline run (and
    # the interim in-process runner only allows one at a time) — the write
    # path itself is covered by test_job_write_path.py; this class is only
    # about the ownership guard in deps.load_job / list_jobs' owner_id filter.

    async def test_user_sees_only_their_own_jobs_in_the_list(self, client, registry, tmp_path):
        user_a = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        await registry.create_job(
            topic="A's article",
            preferences={},
            project_path=str(tmp_path / "a_project"),
            config={},
            owner_id=user_a,
        )

        await _login(client, registry, "b@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/jobs")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_a_users_job_is_a_404_for_another_user(self, client, registry, tmp_path):
        user_a = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        job = await registry.create_job(
            topic="A's article",
            preferences={},
            project_path=str(tmp_path / "a_project"),
            config={},
            owner_id=user_a,
        )

        await _login(client, registry, "b@test.com", "password123", UserRole.USER)
        resp = await client.get(f"/api/jobs/{job.id}")
        assert resp.status_code == 404

    async def test_admin_sees_every_users_jobs(self, client, registry, tmp_path):
        user_a = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        await registry.create_job(
            topic="A's article",
            preferences={},
            project_path=str(tmp_path / "a_project"),
            config={},
            owner_id=user_a,
        )
        user_b = await _login(client, registry, "b@test.com", "password123", UserRole.USER)
        await registry.create_job(
            topic="B's article",
            preferences={},
            project_path=str(tmp_path / "b_project"),
            config={},
            owner_id=user_b,
        )

        await client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        resp = await client.get("/api/jobs")
        assert resp.status_code == 200
        topics = {j["topic"] for j in resp.json()}
        assert topics == {"A's article", "B's article"}

    async def test_admin_can_load_another_users_job_by_id(self, client, registry, tmp_path):
        user_a = await _login(client, registry, "a@test.com", "password123", UserRole.USER)
        job = await registry.create_job(
            topic="A's article",
            preferences={},
            project_path=str(tmp_path / "a_project"),
            config={},
            owner_id=user_a,
        )

        await client.post(
            "/api/auth/login", json={"email": _ADMIN_EMAIL, "password": _ADMIN_PASSWORD}
        )
        resp = await client.get(f"/api/jobs/{job.id}")
        assert resp.status_code == 200

    async def test_ownerless_legacy_job_is_reachable_by_id_for_any_user(
        self, client, registry, tmp_path
    ):
        # A job created before auth existed, or via the CLI: owner_id is None.
        legacy = await _make_job(registry, tmp_path, topic="Legacy job")
        await _login(client, registry, "someone@test.com", "password123", UserRole.USER)
        resp = await client.get(f"/api/jobs/{legacy.id}")
        assert resp.status_code == 200

    async def test_ownerless_legacy_job_does_not_appear_in_a_users_list(
        self, client, registry, tmp_path
    ):
        await _make_job(registry, tmp_path, topic="Legacy job")
        await _login(client, registry, "someone@test.com", "password123", UserRole.USER)
        resp = await client.get("/api/jobs")
        assert resp.status_code == 200
        assert resp.json() == []
