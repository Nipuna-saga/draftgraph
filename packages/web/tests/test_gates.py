"""Tests for the durable-gate write path: DatabaseGates callables, the gate
endpoints, and the parking protocol against a real scheduler.

Same fixture style as test_api.py — real JobRegistry on a per-test SQLite file,
httpx ASGI transport for endpoint tests. The pipeline itself is never invoked
with real providers; scheduler-level tests use stub handlers.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from arti_core.jobs.gates import GateKind, GateStatus
from arti_core.jobs.models import UserRole
from arti_core.jobs.registry import JobRegistry
from arti_core.state import AngleOption, ImagePrompt, PipelineState
from arti_core.tasks.scheduler import TaskParked

from backend import runner
from backend.api.app import create_app
from backend.api.config import Settings
from backend.auth import hash_password
from backend.db import open_registry
from backend.gates import DatabaseGates

# ── Fixtures ──────────────────────────────────────────────────────────────────

_ADMIN_EMAIL = "admin@test.com"
_ADMIN_PASSWORD = "admin-password-123"


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        db_path=str(tmp_path / "jobs.db"),
        config_path=tmp_path / "default.yaml",
        pipeline_config={},
    )


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


@pytest.fixture
async def client(settings, registry) -> httpx.AsyncClient:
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
async def job(registry, tmp_path):
    project_path = tmp_path / "project"
    project_path.mkdir()
    return await registry.create_job(
        topic="AI in healthcare",
        preferences={"word_count": 1200},
        project_path=str(project_path),
        config={},
    )


def _state(job) -> PipelineState:
    return PipelineState(
        topic=job.topic, preferences=job.preferences, project_path=job.project_path
    )


def _angles() -> list[AngleOption]:
    return [
        AngleOption(id=1, title="A", description="d", target_audience="g", tone="t"),
        AngleOption(id=2, title="B", description="d", target_audience="g", tone="t"),
    ]


def _prompt() -> ImagePrompt:
    return ImagePrompt(id="main", type="main", title="Hero", prompt="p", placement="top")


# ── DatabaseGates callables ───────────────────────────────────────────────────


class TestDatabaseGatesParking:
    async def test_unanswered_gate_records_pending_and_parks(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.search_queries = ["q1", "q2"]

        with pytest.raises(TaskParked):
            await gates.query_gate(state)

        pending = await registry.find_gate(job.id, GateKind.QUERY, GateStatus.PENDING)
        assert pending is not None
        assert pending.payload == {"queries": ["q1", "q2"]}

    async def test_reparking_does_not_stack_duplicate_gates(self, registry, job):
        """A parked job re-run before anyone answers must not create a second
        pending prompt for the dashboard."""
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.search_queries = ["q1"]

        for _ in range(3):
            with pytest.raises(TaskParked):
                await gates.query_gate(state)

        # find_gate returns the most recent; prove there's exactly one by
        # cancelling it and looking for another.
        await registry.cancel_gates(job.id)
        assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.PENDING) is None

    async def test_resolved_query_answer_is_consumed_and_applied(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.search_queries = ["original"]

        gate = await registry.create_gate(job.id, GateKind.QUERY, {"queries": ["original"]})
        await registry.resolve_gate(gate.id, {"queries": ["edited", "added"]})

        result = await gates.query_gate(state)

        assert result.search_queries == ["edited", "added"]
        assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.RESOLVED) is None
        assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.CONSUMED) is not None

    async def test_angle_answer_sets_chosen_id(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.proposed_angles = _angles()

        gate = await registry.create_gate(job.id, GateKind.ANGLE, {})
        await registry.resolve_gate(gate.id, {"angle_id": 2})

        result = await gates.angle_gate(state)
        assert result.chosen_angle_id == 2

    async def test_stale_angle_id_reparks_instead_of_misbuilding(self, registry, job):
        """An answer naming an angle that no longer exists (regenerated set) must
        park again with a fresh prompt, not build a plan on a ghost angle."""
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.proposed_angles = _angles()  # ids 1 and 2

        gate = await registry.create_gate(job.id, GateKind.ANGLE, {})
        await registry.resolve_gate(gate.id, {"angle_id": 99})

        with pytest.raises(TaskParked):
            await gates.angle_gate(state)

        assert state.chosen_angle_id is None
        fresh = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING)
        assert fresh is not None
        assert [a["id"] for a in fresh.payload["angles"]] == [1, 2]

    async def test_regenerate_returns_none_and_carries_the_hint(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.proposed_angles = _angles()

        gate = await registry.create_gate(job.id, GateKind.ANGLE, {})
        await registry.resolve_gate(
            gate.id, {"action": "regenerate", "hint": "focus on cost of living, not AI"}
        )

        result = await gates.angle_gate(state)

        assert result is None
        assert state.angle_feedback == "focus on cost of living, not AI"
        assert state.chosen_angle_id is None

    async def test_regenerate_without_a_hint_clears_any_stale_one(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.proposed_angles = _angles()
        state.angle_feedback = "leftover from a previous round"

        gate = await registry.create_gate(job.id, GateKind.ANGLE, {})
        await registry.resolve_gate(gate.id, {"action": "regenerate"})

        result = await gates.angle_gate(state)

        assert result is None
        assert state.angle_feedback is None

    async def test_image_actions_map_to_gate_protocol(self, registry, job):
        """approve → prompts, skip → [], regenerate → None (the handler's emission
        trigger) — and a consumed regenerate can't satisfy the next round."""
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.image_prompts = [_prompt()]

        g = await registry.create_gate(job.id, GateKind.IMAGE, {"round": 1})
        await registry.resolve_gate(g.id, {"action": "regenerate"})
        assert await gates.image_gate(state) is None

        # Round 2: the consumed answer must not be replayed — the job parks.
        with pytest.raises(TaskParked):
            await gates.image_gate(state)

        g2 = await registry.find_gate(job.id, GateKind.IMAGE, GateStatus.PENDING)
        await registry.resolve_gate(g2.id, {"action": "skip"})
        assert await gates.image_gate(state) == []

        g3 = await registry.create_gate(job.id, GateKind.IMAGE, {"round": 3})
        await registry.resolve_gate(g3.id, {"action": "approve"})
        approved = await gates.image_gate(state)
        assert [p.id for p in approved] == ["main"]

    async def test_image_approval_with_edited_prompts(self, registry, job):
        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        state.image_prompts = [_prompt()]

        g = await registry.create_gate(job.id, GateKind.IMAGE, {})
        edited = _prompt().model_dump() | {"prompt": "edited prompt text"}
        await registry.resolve_gate(g.id, {"action": "approve", "prompts": [edited]})

        approved = await gates.image_gate(state)
        assert approved[0].prompt == "edited prompt text"


# ── Endpoints ─────────────────────────────────────────────────────────────────


class TestGateEndpoints:
    async def test_no_gate_returns_204(self, client, registry, job):
        resp = await client.get(f"/api/jobs/{job.id}/gate")
        assert resp.status_code == 204

    async def test_pending_gate_is_returned_with_payload(self, client, registry, job):
        await registry.create_gate(
            job.id, GateKind.ANGLE, {"angles": [a.model_dump() for a in _angles()]}
        )
        resp = await client.get(f"/api/jobs/{job.id}/gate")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "angle"
        assert body["status"] == "pending"
        assert len(body["payload"]["angles"]) == 2

    async def test_answering_without_pending_gate_is_409(self, client, registry, job):
        resp = await client.post(f"/api/jobs/{job.id}/gate", json={"angle_id": 1})
        assert resp.status_code == 409

    async def test_answer_shape_is_validated_against_gate_kind(self, client, registry, job):
        await registry.create_gate(job.id, GateKind.ANGLE, {"angles": []})
        # A query-shaped answer to an angle gate must be rejected.
        resp = await client.post(f"/api/jobs/{job.id}/gate", json={"queries": ["q"]})
        assert resp.status_code == 422
        assert "angle_id" in resp.json()["detail"]

    async def test_answer_resolves_the_gate(self, client, registry, job, monkeypatch):
        # The job is CREATED (not AWAITING_INPUT), so no resume is triggered —
        # this test covers resolution only.
        await registry.create_gate(job.id, GateKind.ANGLE, {"angles": []})
        resp = await client.post(f"/api/jobs/{job.id}/gate", json={"angle_id": 2})
        assert resp.status_code == 200
        assert resp.json()["status"] == "resolved"

        stored = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.RESOLVED)
        assert stored is not None
        assert stored.answer == {"angle_id": 2}

    async def test_answer_triggers_resume_for_parked_job(self, client, registry, job, monkeypatch):
        from arti_core.jobs.models import JobStatus

        await registry.update_job_status(job.id, JobStatus.AWAITING_INPUT)
        await registry.create_gate(job.id, GateKind.QUERY, {"queries": ["q"]})

        started: dict = {}

        async def fake_start(settings, reg, job_id, project_path):
            started["job_id"] = job_id

        monkeypatch.setattr(runner, "start_resume", fake_start)
        resp = await client.post(f"/api/jobs/{job.id}/gate", json={"queries": ["q", "q2"]})
        assert resp.status_code == 200
        assert started["job_id"] == job.id

    async def test_answer_conflicts_while_another_job_runs(
        self, client, registry, job, monkeypatch
    ):
        await registry.create_gate(job.id, GateKind.QUERY, {"queries": ["q"]})

        async def fake_running_job_id(settings, reg):
            return "some-other-job"

        monkeypatch.setattr(runner, "running_job_id", fake_running_job_id)

        resp = await client.post(f"/api/jobs/{job.id}/gate", json={"queries": ["q"]})
        assert resp.status_code == 409
        assert "some-other-job" in resp.json()["detail"]
        # Critically, the answer was NOT recorded — the gate is still pending.
        assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.PENDING) is not None


# ── The full parking protocol against a real scheduler ───────────────────────


class TestParkAnswerResumeProtocol:
    async def test_park_answer_resume_completes_without_rerunning_upstream(self, registry, job):
        """The whole point of Phase 3, end to end: a graph run with DatabaseGates
        parks at the angle gate; the answer arrives via the registry (as the API
        records it); a second run consumes it and finishes — without re-running
        the upstream task that produced the angles."""
        from arti_core.tasks.models import Task, TaskStatus, TaskType
        from arti_core.tasks.scheduler import Scheduler

        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        executed: list[str] = []

        async def propose(task, s, ctx):
            executed.append(task.id)
            s.proposed_angles = _angles()

        async def gate_handler(task, s, ctx):
            executed.append(task.id)
            await gates.angle_gate(s)

        async def build(task, s, ctx):
            executed.append(task.id)

        handlers = {
            TaskType.PROPOSE_ANGLES: propose,
            TaskType.ANGLE_GATE: gate_handler,
            TaskType.BUILD_PLAN: build,
        }
        seed = [
            Task(id="propose_angles", type=TaskType.PROPOSE_ANGLES),
            Task(id="angle_gate", type=TaskType.ANGLE_GATE, depends_on=["propose_angles"]),
            Task(id="build_plan", type=TaskType.BUILD_PLAN, depends_on=["angle_gate"]),
        ]

        first = Scheduler(handlers=handlers, ctx=None)
        await first.run(state, seed)
        assert first.parked is True
        assert executed == ["propose_angles", "angle_gate"]

        pending = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING)
        assert pending is not None
        await registry.resolve_gate(pending.id, {"angle_id": 2})

        second = Scheduler(handlers=handlers, ctx=None)
        await second.run(state, first.tasks)

        assert second.parked is False
        assert executed == ["propose_angles", "angle_gate", "angle_gate", "build_plan"]
        assert state.chosen_angle_id == 2
        assert all(t.status == TaskStatus.COMPLETED for t in second.tasks)

    async def test_regenerate_reproposes_before_a_final_choice_lands(self, registry, job):
        """The full loop: park at the angle gate, ask for something different
        with a hint, get a fresh set, then actually choose one — proving the
        hint reaches propose_angles and the graph doesn't build a plan on the
        rejected round."""
        from arti_core.tasks.models import Task, TaskStatus, TaskType
        from arti_core.tasks.scheduler import Scheduler

        gates = DatabaseGates(registry, job.id)
        state = _state(job)
        seen_feedback: list[str | None] = []

        async def propose(task, s, ctx):
            seen_feedback.append(s.angle_feedback)
            if s.angle_feedback:
                s.proposed_angles = [
                    AngleOption(id=9, title="Retry", description="d", target_audience="g", tone="t")
                ]
            else:
                s.proposed_angles = _angles()
            s.angle_feedback = None

        async def gate_handler(task, s, ctx):
            result = await gates.angle_gate(s)
            if result is None:
                round_num = int(task.payload.get("round", 1)) + 1
                propose_again = Task(
                    id=f"propose_angles:r{round_num}",
                    type=TaskType.PROPOSE_ANGLES,
                    depends_on=[task.id],
                )
                gate_again = Task(
                    id=f"angle_gate:r{round_num}",
                    type=TaskType.ANGLE_GATE,
                    payload={"round": round_num},
                    depends_on=[propose_again.id],
                    blocks=["build_plan"],
                )
                return [propose_again, gate_again]
            return None

        async def build(task, s, ctx):
            pass

        handlers = {
            TaskType.PROPOSE_ANGLES: propose,
            TaskType.ANGLE_GATE: gate_handler,
            TaskType.BUILD_PLAN: build,
        }
        seed = [
            Task(id="propose_angles", type=TaskType.PROPOSE_ANGLES),
            Task(
                id="angle_gate",
                type=TaskType.ANGLE_GATE,
                payload={"round": 1},
                depends_on=["propose_angles"],
            ),
            Task(id="build_plan", type=TaskType.BUILD_PLAN, depends_on=["angle_gate"]),
        ]

        # Round 1: park, then ask for something different with a hint.
        run1 = Scheduler(handlers=handlers, ctx=None)
        await run1.run(state, seed)
        pending = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING)
        await registry.resolve_gate(pending.id, {"action": "regenerate", "hint": "less about AI"})

        run2 = Scheduler(handlers=handlers, ctx=None)
        await run2.run(state, run1.tasks)
        assert run2.parked is True  # parked again at the newly emitted angle_gate

        # Round 2: the hint reached propose_angles, producing a different set.
        assert seen_feedback == [None, "less about AI"]
        assert [a.id for a in state.proposed_angles] == [9]

        pending2 = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING)
        assert pending2 is not None
        await registry.resolve_gate(pending2.id, {"angle_id": 9})

        run3 = Scheduler(handlers=handlers, ctx=None)
        await run3.run(state, run2.tasks)

        assert run3.parked is False
        assert state.chosen_angle_id == 9
        assert all(t.status == TaskStatus.COMPLETED for t in run3.tasks)


# ── Runner ────────────────────────────────────────────────────────────────────


class TestRunner:
    @pytest.fixture(autouse=True)
    def _clean_slate(self):
        runner._running.clear()
        runner._orchestrators.clear()
        yield
        runner._running.clear()
        runner._orchestrators.clear()

    async def test_load_state_prefers_database_checkpoint(self, registry, job):
        from backend.orchestrator_factory import load_state

        state = _state(job)
        state.search_queries = ["from-db"]
        await registry.save_state(job.id, state.model_dump(mode="json"))

        loaded = await load_state(registry, job.id, job.project_path)
        assert loaded.search_queries == ["from-db"]

    async def test_load_state_falls_back_to_state_json(self, registry, job):
        from backend.orchestrator_factory import load_state

        state = _state(job)
        state.search_queries = ["from-file"]
        state.save_to(job.project_path)

        loaded = await load_state(registry, job.id, job.project_path)
        assert loaded.search_queries == ["from-file"]

    async def test_start_resume_runs_orchestrator_in_background(
        self, settings, registry, job, monkeypatch
    ):
        ran: dict = {}

        class FakeOrchestrator:
            cancel_reason = None

            async def run(self, state, job_id):
                ran["job_id"] = job_id
                ran["topic"] = state.topic

        monkeypatch.setattr(
            runner, "build_orchestrator", AsyncMock(return_value=FakeOrchestrator())
        )
        _state(job).save_to(job.project_path)

        await runner.start_resume(settings, registry, job.id, job.project_path)
        assert await runner.running_job_id(settings, registry) == job.id
        await runner._running[job.id]

        assert ran["job_id"] == job.id
        assert await runner.running_job_id(settings, registry) is None

    async def test_second_resume_while_running_is_rejected(
        self, settings, registry, job, monkeypatch
    ):
        import asyncio

        release = asyncio.Event()

        class SlowOrchestrator:
            cancel_reason = None

            async def run(self, state, job_id):
                await release.wait()

        monkeypatch.setattr(
            runner, "build_orchestrator", AsyncMock(return_value=SlowOrchestrator())
        )
        _state(job).save_to(job.project_path)

        await runner.start_resume(settings, registry, job.id, job.project_path)
        await asyncio.sleep(0)  # let the task start
        with pytest.raises(runner.JobAlreadyRunningError):
            await runner.start_resume(settings, registry, job.id, job.project_path)
        release.set()
        await runner._running[job.id]

    async def test_background_failure_is_logged_not_raised(
        self, settings, registry, job, monkeypatch, caplog
    ):
        class BrokenOrchestrator:
            cancel_reason = None

            async def run(self, state, job_id):
                raise RuntimeError("provider exploded")

        monkeypatch.setattr(
            runner, "build_orchestrator", AsyncMock(return_value=BrokenOrchestrator())
        )
        _state(job).save_to(job.project_path)

        await runner.start_resume(settings, registry, job.id, job.project_path)
        with caplog.at_level("ERROR"):
            await runner._running[job.id]  # must not raise
        assert "failed" in caplog.text

    async def test_build_orchestrator_wires_database_gates(self, settings, registry, job):
        """The real builder must produce an Orchestrator whose gates are the
        DatabaseGates callables, not the CLI prompts."""
        from backend.orchestrator_factory import build_orchestrator

        settings_with_config = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={"agents": {}, "pipeline": {"max_revisions": 2}},
        )
        orch = await build_orchestrator(settings_with_config, registry, job.id)
        assert orch._gates.query_gate.__self__.__class__ is DatabaseGates
        assert orch._max_revision_rounds == 2

    async def test_model_settings_override_the_yaml_default(
        self, settings, registry, job, monkeypatch
    ):
        """An admin-configured model_settings row for a role must win over
        config/default.yaml's static assignment; a role with no override
        keeps the YAML default untouched."""
        from backend.orchestrator_factory import build_orchestrator

        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
        await registry.upsert_model_setting("researcher_1", "openrouter", "anthropic/claude-opus-5")

        settings_with_config = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {
                    "researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"},
                    "researcher_2": {"provider": "google", "model": "gemini-2.5-pro"},
                }
            },
        )
        orch = await build_orchestrator(settings_with_config, registry, job.id)

        assert orch._router.get_model("researcher_1") == "anthropic/claude-opus-5"
        assert orch._router.get_provider("researcher_1").model == "anthropic/claude-opus-5"
        assert orch._router.get_model("researcher_2") == "gemini-2.5-pro"

    async def test_model_settings_override_does_not_mutate_the_shared_config(
        self, settings, registry, job, monkeypatch
    ):
        """settings.pipeline_config is the same dict instance across every
        job for the life of the process (get_settings()'s lru_cache) — the
        override merge must never edit it in place, or one job's override
        would leak into every other job built afterward."""
        from backend.orchestrator_factory import build_orchestrator

        monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
        shared_config = {
            "agents": {"researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"}}
        }
        settings_with_config = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config=shared_config,
        )
        await registry.upsert_model_setting("researcher_1", "openrouter", "anthropic/claude-opus-5")

        await build_orchestrator(settings_with_config, registry, job.id)

        assert shared_config["agents"]["researcher_1"] == {
            "provider": "anthropic",
            "model": "claude-sonnet-5",
        }

    async def test_job_preferences_override_writing_and_voting_strategy(
        self, settings, registry, tmp_path
    ):
        """The New Article form's Advanced settings section sets these as
        plain preferences keys (JobCreate.to_preferences) — build_orchestrator
        must apply them on top of config/default.yaml's static assignment."""
        from arti_core.writing.strategy import RoundRobinStrategy

        from backend.orchestrator_factory import build_orchestrator

        project_path = tmp_path / "project2"
        project_path.mkdir()
        job = await registry.create_job(
            topic="Advanced settings job",
            preferences={
                "word_count": 1200,
                "writing_strategy": "round_robin",
                "voting_strategy": "unanimous",
                "supervisor_approval_threshold": 6.5,
            },
            project_path=str(project_path),
            config={},
        )
        settings_with_config = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {},
                "writing": {"strategy": "single"},
                "pipeline": {"voting_strategy": "average", "supervisor_approval_threshold": 8.0},
            },
        )

        orch = await build_orchestrator(settings_with_config, registry, job.id)

        assert isinstance(orch._writing_strategy, RoundRobinStrategy)
        assert orch._voting.strategy == "unanimous"
        assert orch._voting.threshold == pytest.approx(6.5)

    async def test_job_preferences_without_advanced_settings_keep_the_yaml_default(
        self, settings, registry, job
    ):
        """A job created without ever touching Advanced settings (the
        `job` fixture's preferences has no writing_strategy/voting_strategy
        keys at all) must fall back to config/default.yaml untouched."""
        from arti_core.writing.strategy import CompetitiveStrategy

        from backend.orchestrator_factory import build_orchestrator

        settings_with_config = Settings(
            db_path=settings.db_path,
            config_path=settings.config_path,
            pipeline_config={
                "agents": {},
                "writing": {"strategy": "competitive"},
                "pipeline": {"voting_strategy": "majority", "supervisor_approval_threshold": 7.0},
            },
        )

        orch = await build_orchestrator(settings_with_config, registry, job.id)

        assert isinstance(orch._writing_strategy, CompetitiveStrategy)
        assert orch._voting.strategy == "majority"
        assert orch._voting.threshold == pytest.approx(7.0)


class TestGateAnswerValidation:
    def test_each_kind_rejects_the_wrong_shape(self):
        from backend.api.schemas import GateAnswer

        assert GateAnswer().validate_for(GateKind.QUERY) is not None
        assert GateAnswer(queries=[]).validate_for(GateKind.QUERY) is not None
        assert GateAnswer(queries=["q"]).validate_for(GateKind.QUERY) is None
        assert GateAnswer().validate_for(GateKind.ANGLE) is not None
        assert GateAnswer(angle_id=1).validate_for(GateKind.ANGLE) is None
        assert GateAnswer(action="regenerate").validate_for(GateKind.ANGLE) is None
        assert (
            GateAnswer(action="regenerate", hint="focus on cost of living").validate_for(
                GateKind.ANGLE
            )
            is None
        )
        assert GateAnswer().validate_for(GateKind.IMAGE) is not None
        assert GateAnswer(action="skip").validate_for(GateKind.IMAGE) is None
