"""Tests for the task scheduler: dependency order, emission, budgets,
failure semantics, and the seed graph's guard-based pre-completion."""

from __future__ import annotations

import asyncio

import pytest

from arti_core.state import ImagePrompt, PipelineState
from arti_core.tasks.graph import build_seed_graph
from arti_core.tasks.models import Task, TaskStatus, TaskType
from arti_core.tasks.scheduler import Budgets, Scheduler, SchedulerError, TaskParked


def _state(tmp_path) -> PipelineState:
    return PipelineState(topic="T", preferences={}, project_path=str(tmp_path))


def _scheduler(handlers, **kwargs) -> Scheduler:
    return Scheduler(handlers=handlers, ctx=None, **kwargs)


# Handlers used across tests record execution order into `log`.
def _recording_handler(log: list, new_tasks_fn=None):
    async def handle(task, state, ctx):
        log.append(task.id)
        return new_tasks_fn(task) if new_tasks_fn else None

    return handle


class TestDependencyOrder:
    async def test_linear_chain_runs_in_order(self, tmp_path):
        log: list[str] = []
        handler = _recording_handler(log)
        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES),
            Task(id="b", type=TaskType.SEARCH, depends_on=["a"]),
            Task(id="c", type=TaskType.EXPORT, depends_on=["b"]),
        ]
        sched = _scheduler({t.type: handler for t in tasks})
        await sched.run(_state(tmp_path), tasks)
        assert log == ["a", "b", "c"]
        assert all(t.status == TaskStatus.COMPLETED for t in sched.tasks)

    async def test_parallel_tasks_all_run(self, tmp_path):
        log: list[str] = []
        handler = _recording_handler(log)
        tasks = [
            Task(id="root", type=TaskType.SEARCH),
            Task(id="r1", type=TaskType.RESEARCH, depends_on=["root"]),
            Task(id="r2", type=TaskType.RESEARCH, depends_on=["root"]),
            Task(id="r3", type=TaskType.RESEARCH, depends_on=["root"]),
            Task(id="merge", type=TaskType.MERGE_RESEARCH, depends_on=["r1", "r2", "r3"]),
        ]
        sched = _scheduler(
            {TaskType.SEARCH: handler, TaskType.RESEARCH: handler, TaskType.MERGE_RESEARCH: handler}
        )
        await sched.run(_state(tmp_path), tasks)
        assert log[0] == "root"
        assert log[-1] == "merge"
        assert set(log[1:4]) == {"r1", "r2", "r3"}

    async def test_precompleted_tasks_are_skipped(self, tmp_path):
        log: list[str] = []
        handler = _recording_handler(log)
        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES, status=TaskStatus.COMPLETED),
            Task(id="b", type=TaskType.SEARCH, depends_on=["a"]),
        ]
        sched = _scheduler({TaskType.PLAN_QUERIES: handler, TaskType.SEARCH: handler})
        await sched.run(_state(tmp_path), tasks)
        assert log == ["b"]

    async def test_unknown_dependency_raises(self, tmp_path):
        tasks = [Task(id="a", type=TaskType.EXPORT, depends_on=["ghost"])]
        sched = _scheduler({})
        with pytest.raises(SchedulerError, match="unknown task"):
            await sched.run(_state(tmp_path), tasks)


class TestEmission:
    async def test_emitted_task_runs(self, tmp_path):
        log: list[str] = []

        def emit_once(task):
            if task.id == "review":
                return [Task(id="revise", type=TaskType.REVISE_SECTIONS, depends_on=[task.id])]
            return None

        handler = _recording_handler(log, emit_once)
        tasks = [Task(id="review", type=TaskType.REVIEW_ROUND)]
        sched = _scheduler({TaskType.REVIEW_ROUND: handler, TaskType.REVISE_SECTIONS: handler})
        await sched.run(_state(tmp_path), tasks)
        assert log == ["review", "revise"]
        emitted = next(t for t in sched.tasks if t.id == "revise")
        assert emitted.emitted_by == "review"
        assert emitted.depth == 1

    async def test_blocks_inserts_before_downstream_task(self, tmp_path):
        """An emitted task with blocks=[x] must run before x."""
        log: list[str] = []

        def emit(task):
            if task.id == "review:r1":
                return [
                    Task(
                        id="review:r2",
                        type=TaskType.REVISE_SECTIONS,
                        depends_on=[task.id],
                        blocks=["harmonize"],
                    )
                ]
            return None

        handler = _recording_handler(log, emit)
        tasks = [
            Task(id="review:r1", type=TaskType.REVIEW_ROUND),
            Task(id="harmonize", type=TaskType.HARMONIZE, depends_on=["review:r1"]),
        ]
        sched = _scheduler(
            {
                TaskType.REVIEW_ROUND: handler,
                TaskType.REVISE_SECTIONS: handler,
                TaskType.HARMONIZE: handler,
            }
        )
        await sched.run(_state(tmp_path), tasks)
        assert log.index("review:r2") < log.index("harmonize")

    async def test_emission_depth_budget_drops_task(self, tmp_path):
        log: list[str] = []

        def emit_forever(task):
            n = int(task.id.split(":")[1])
            return [Task(id=f"t:{n + 1}", type=TaskType.REVIEW_ROUND, depends_on=[task.id])]

        handler = _recording_handler(log, emit_forever)
        tasks = [Task(id="t:0", type=TaskType.REVIEW_ROUND)]
        sched = _scheduler(
            {TaskType.REVIEW_ROUND: handler},
            budgets=Budgets(max_emission_depth=3),
        )
        await sched.run(_state(tmp_path), tasks)
        # t:0 (depth 0) → t:1..t:3 emitted; t:4 would be depth 4 → dropped
        assert log == ["t:0", "t:1", "t:2", "t:3"]

    async def test_per_type_cap_drops_task(self, tmp_path):
        log: list[str] = []

        def emit_forever(task):
            n = int(task.id.split(":")[1])
            return [Task(id=f"t:{n + 1}", type=TaskType.REVIEW_ROUND, depends_on=[task.id])]

        handler = _recording_handler(log, emit_forever)
        tasks = [Task(id="t:0", type=TaskType.REVIEW_ROUND)]
        sched = _scheduler(
            {TaskType.REVIEW_ROUND: handler},
            budgets=Budgets(max_tasks_per_type={TaskType.REVIEW_ROUND.value: 2}),
        )
        await sched.run(_state(tmp_path), tasks)
        assert log == ["t:0", "t:1"]

    async def test_max_total_tasks_budget_drops_task(self, tmp_path):
        log: list[str] = []

        def emit_forever(task):
            n = int(task.id.split(":")[1])
            return [Task(id=f"t:{n + 1}", type=TaskType.REVIEW_ROUND, depends_on=[task.id])]

        handler = _recording_handler(log, emit_forever)
        tasks = [Task(id="t:0", type=TaskType.REVIEW_ROUND)]
        sched = _scheduler(
            {TaskType.REVIEW_ROUND: handler},
            budgets=Budgets(max_total_tasks=2),
        )
        await sched.run(_state(tmp_path), tasks)
        # t:0 exists (1 task); emitting t:1 would make 2 (at the cap, allowed);
        # emitting t:2 would make 3 (over cap) -> dropped.
        assert log == ["t:0", "t:1"]

    async def test_duplicate_emitted_id_is_skipped(self, tmp_path):
        log: list[str] = []

        def emit_duplicate(task):
            if task.id == "a":
                return [Task(id="b", type=TaskType.SEARCH)]
            return None

        handler = _recording_handler(log, emit_duplicate)
        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES),
            Task(id="b", type=TaskType.SEARCH),  # id "b" already exists in the seed graph
        ]
        sched = _scheduler({TaskType.PLAN_QUERIES: handler, TaskType.SEARCH: handler})
        await sched.run(_state(tmp_path), tasks)
        # The emitted duplicate "b" is dropped; the original seeded "b" still runs once.
        assert log == ["a", "b"]
        assert len(sched.tasks) == 2


class TestFailureSemantics:
    async def test_critical_failure_raises_and_cancels_downstream(self, tmp_path):
        async def fail(task, state, ctx):
            raise RuntimeError("boom")

        log: list[str] = []
        ok = _recording_handler(log)
        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES),
            Task(id="b", type=TaskType.SEARCH, depends_on=["a"]),
        ]
        sched = _scheduler({TaskType.PLAN_QUERIES: fail, TaskType.SEARCH: ok})
        with pytest.raises(RuntimeError, match="boom"):
            await sched.run(_state(tmp_path), tasks)
        assert log == []
        a = next(t for t in sched.tasks if t.id == "a")
        assert a.status == TaskStatus.FAILED
        assert a.error == "boom"

    async def test_noncritical_failure_unblocks_dependents(self, tmp_path):
        """One researcher failing must not stop the merge (parity with today)."""
        log: list[str] = []
        ok = _recording_handler(log)

        async def fail(task, state, ctx):
            if task.id == "r2":
                raise RuntimeError("provider filtered content")
            log.append(task.id)

        tasks = [
            Task(id="r1", type=TaskType.RESEARCH, critical=False),
            Task(id="r2", type=TaskType.RESEARCH, critical=False),
            Task(id="merge", type=TaskType.MERGE_RESEARCH, depends_on=["r1", "r2"]),
        ]
        sched = _scheduler({TaskType.RESEARCH: fail, TaskType.MERGE_RESEARCH: ok})
        await sched.run(_state(tmp_path), tasks)
        assert "merge" in log
        r2 = next(t for t in sched.tasks if t.id == "r2")
        assert r2.status == TaskStatus.FAILED

    async def test_retry_on_failure_with_max_attempts(self, tmp_path):
        calls = {"n": 0}

        async def flaky(task, state, ctx):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("transient")

        tasks = [Task(id="a", type=TaskType.SEARCH, max_attempts=3)]
        sched = _scheduler({TaskType.SEARCH: flaky})
        await sched.run(_state(tmp_path), tasks)
        assert calls["n"] == 2
        assert sched.tasks[0].status == TaskStatus.COMPLETED

    async def test_unregistered_handler_raises_scheduler_error(self, tmp_path):
        tasks = [Task(id="a", type=TaskType.SEARCH)]
        sched = _scheduler({})  # no handler registered for SEARCH
        with pytest.raises(SchedulerError, match="No handler registered"):
            await sched.run(_state(tmp_path), tasks)

    async def test_dependency_cycle_raises_deadlock_error(self, tmp_path):
        """A task depending on itself can never become ready — the scheduler
        must detect it stalled rather than hang or silently succeed."""
        log: list[str] = []
        handler = _recording_handler(log)
        tasks = [Task(id="a", type=TaskType.SEARCH, depends_on=["a"])]
        sched = _scheduler({TaskType.SEARCH: handler})
        with pytest.raises(SchedulerError, match="dependency deadlock"):
            await sched.run(_state(tmp_path), tasks)
        assert log == []

    async def test_finally_cancels_still_running_tasks_on_critical_failure(self, tmp_path):
        """If a critical task fails while a sibling task is still in flight,
        the in-flight task must be cancelled during cleanup, not orphaned."""

        async def slow_ok(task, state, ctx):
            await asyncio.sleep(0.05)
            return None

        async def fast_fail(task, state, ctx):
            raise RuntimeError("boom")

        tasks = [
            Task(id="slow", type=TaskType.RESEARCH),
            Task(id="fast", type=TaskType.SEARCH),
        ]
        sched = _scheduler({TaskType.RESEARCH: slow_ok, TaskType.SEARCH: fast_fail})
        with pytest.raises(RuntimeError, match="boom"):
            await sched.run(_state(tmp_path), tasks)


class TestCascadeCancellation:
    """_cascade_cancellations is exercised directly: a critical failure
    raises immediately from run() (see TestFailureSemantics), which never
    gives a later loop iteration a chance to observe the failed status —
    so this defensive cascade path (for graphs with independent branches
    where cascade could run before an unrelated raise) needs a direct test."""

    def test_cancels_pending_task_whose_critical_dependency_failed(self, tmp_path):
        sched = _scheduler({})
        failed = Task(id="a", type=TaskType.SEARCH, status=TaskStatus.FAILED, critical=True)
        dependent = Task(id="b", type=TaskType.RESEARCH, depends_on=["a"])
        sched._tasks = {"a": failed, "b": dependent}
        sched._cascade_cancellations()
        assert dependent.status == TaskStatus.CANCELLED
        assert "a" in dependent.error

    def test_does_not_cancel_dependent_of_noncritical_failure(self, tmp_path):
        sched = _scheduler({})
        failed = Task(id="a", type=TaskType.RESEARCH, status=TaskStatus.FAILED, critical=False)
        dependent = Task(id="b", type=TaskType.MERGE_RESEARCH, depends_on=["a"])
        sched._tasks = {"a": failed, "b": dependent}
        sched._cascade_cancellations()
        assert dependent.status == TaskStatus.PENDING


class TestConcurrencyLimit:
    async def test_respects_max_concurrency(self, tmp_path):
        active = {"now": 0, "max": 0}

        async def slow(task, state, ctx):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.02)
            active["now"] -= 1

        tasks = [Task(id=f"t{i}", type=TaskType.RESEARCH, critical=False) for i in range(4)]
        sched = _scheduler({TaskType.RESEARCH: slow}, max_concurrency=2)
        await sched.run(_state(tmp_path), tasks)
        assert active["max"] == 2


class TestResourceSerialization:
    async def test_same_resource_runs_serially(self, tmp_path):
        active = {"now": 0, "max": 0}

        async def slow(task, state, ctx):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.01)
            active["now"] -= 1

        tasks = [
            Task(id="r1", type=TaskType.RESEARCH, resource="same-model"),
            Task(id="r2", type=TaskType.RESEARCH, resource="same-model"),
            Task(id="r3", type=TaskType.RESEARCH, resource="same-model"),
        ]
        sched = _scheduler({TaskType.RESEARCH: slow})
        await sched.run(_state(tmp_path), tasks)
        assert active["max"] == 1  # never overlapped

    async def test_distinct_resources_run_in_parallel(self, tmp_path):
        active = {"now": 0, "max": 0}

        async def slow(task, state, ctx):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.01)
            active["now"] -= 1

        tasks = [
            Task(id="r1", type=TaskType.RESEARCH, resource="model-a"),
            Task(id="r2", type=TaskType.RESEARCH, resource="model-b"),
        ]
        sched = _scheduler({TaskType.RESEARCH: slow})
        await sched.run(_state(tmp_path), tasks)
        assert active["max"] == 2


class TestCheckpointing:
    async def test_checkpoint_called_after_each_task(self, tmp_path):
        snapshots: list[int] = []

        # Awaitable because the real checkpoint writes to the database.
        async def checkpoint(state, tasks):
            snapshots.append(sum(1 for t in tasks if t.status == TaskStatus.COMPLETED))

        log: list[str] = []
        handler = _recording_handler(log)
        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES),
            Task(id="b", type=TaskType.SEARCH, depends_on=["a"]),
        ]
        sched = _scheduler(
            {TaskType.PLAN_QUERIES: handler, TaskType.SEARCH: handler},
            checkpoint=checkpoint,
        )
        await sched.run(_state(tmp_path), tasks)
        assert snapshots == [1, 2]


class TestOrchestratorWiring:
    """End-to-end: Orchestrator.run() drives the scheduler with stub handlers."""

    async def test_run_completes_job_and_checkpoints_tasks(self, tmp_path, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        import arti_core.orchestrator as orch_mod
        from arti_core.jobs.models import JobStatus
        from arti_core.jobs.registry import JobRegistry
        from arti_core.orchestrator import Orchestrator

        registry = JobRegistry(db_path=str(tmp_path / "test.db"))
        await registry.initialize()
        project_path = tmp_path / "project"
        project_path.mkdir()
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project_path), config={}
        )

        executed: list[str] = []

        async def stub(task, state, ctx):
            executed.append(task.id)

        monkeypatch.setattr(
            orch_mod,
            "build_handlers",
            lambda: {t: stub for t in TaskType},
        )

        router = MagicMock()
        router.get_provider = MagicMock(return_value=AsyncMock())
        router.get_model = MagicMock(return_value="test-model")
        router.has_role = MagicMock(return_value=True)
        router.get_usage = MagicMock(return_value=[])
        router._assignments = {
            f"researcher_{i}": {"provider": p}
            for i, p in enumerate(["qwen", "google", "openai"], start=1)
        } | {
            f"supervisor_{i}": {"provider": p}
            for i, p in enumerate(["anthropic", "google", "openai"], start=1)
        }

        orch = Orchestrator(
            registry=registry,
            router=router,
            tavily_key="fake",
            prompts_dir="config/prompts",
        )
        state = PipelineState(
            job_id=job.id,
            topic="T",
            preferences={},
            project_path=str(project_path),
        )
        state = await orch.run(state, job.id)

        assert executed[0] == "plan_queries"
        assert executed[-1] == "export"
        assert (await registry.get_job(job.id)).status == JobStatus.COMPLETED

        # The database holds the authoritative checkpoint, including the task
        # snapshot — this is what resume and the web API read.
        stored = await registry.load_state(job.id)
        assert stored is not None, "run() must checkpoint state into the database"
        from_db = PipelineState.model_validate(stored)
        assert {t.id for t in from_db.tasks} >= {"plan_queries", "export"}
        assert all(t.status == TaskStatus.COMPLETED for t in from_db.tasks)

        # state.json is still written next to the job's other artifacts so a
        # project folder stays inspectable on its own.
        from_file = PipelineState.load_from(str(project_path))
        assert {t.id for t in from_file.tasks} == {t.id for t in from_db.tasks}


class TestSeedGraph:
    def _researchers(self):
        return [
            ("researcher_1", "qwen", "qwen-plus"),
            ("researcher_2", "google", "gemini-2.5-pro"),
            ("researcher_3", "openai", "gpt-5.4"),
        ]

    def test_fresh_state_all_pending(self, tmp_path):
        state = _state(tmp_path)
        tasks = build_seed_graph(state, self._researchers())
        assert all(t.status == TaskStatus.PENDING for t in tasks)

    def test_export_waits_for_harmonize_even_when_images_precompleted(self, tmp_path):
        state = _state(tmp_path)
        state.image_prompts_approved = True  # e.g. checkpoint from an odd state
        tasks = build_seed_graph(state, self._researchers())
        by_id = {t.id: t for t in tasks}
        assert by_id["image_gate"].status == TaskStatus.COMPLETED
        assert "harmonize" in by_id["export"].depends_on

    def test_image_tasks_are_chained_and_individually_guarded(self, tmp_path):
        """Each image task has its own guard so a job parked at the approval gate
        resumes without re-planning prompts."""
        state = _state(tmp_path)
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="H", prompt="p", placement="top")
        ]
        tasks = build_seed_graph(state, self._researchers())
        by_id = {t.id: t for t in tasks}

        assert by_id["plan_images"].depends_on == ["harmonize"]
        assert by_id["image_gate"].depends_on == ["plan_images"]
        assert by_id["generate_images"].depends_on == ["image_gate"]
        # Prompts exist but aren't approved: planning is done, the gate is not.
        assert by_id["plan_images"].status == TaskStatus.COMPLETED
        assert by_id["image_gate"].status == TaskStatus.PENDING
        assert by_id["generate_images"].status == TaskStatus.PENDING

    def test_guards_precomplete_phases(self, tmp_path):
        state = _state(tmp_path)
        state.queries_approved = True
        state.merged_research = "notes"
        tasks = build_seed_graph(state, self._researchers())
        by_id = {t.id: t for t in tasks}
        assert by_id["plan_queries"].status == TaskStatus.COMPLETED
        assert by_id["query_gate"].status == TaskStatus.COMPLETED
        assert by_id["search"].status == TaskStatus.COMPLETED
        assert by_id["research:researcher_1"].status == TaskStatus.COMPLETED
        assert by_id["merge_research"].status == TaskStatus.COMPLETED
        assert by_id["propose_angles"].status == TaskStatus.PENDING

    def test_researchers_get_model_as_resource(self, tmp_path):
        tasks = build_seed_graph(_state(tmp_path), self._researchers())
        r1 = next(t for t in tasks if t.id == "research:researcher_1")
        assert r1.resource == "qwen-plus"
        assert r1.critical is False

    def test_graph_has_no_dangling_dependencies(self, tmp_path):
        state = _state(tmp_path)
        state.preferences = {"main_image": True}
        tasks = build_seed_graph(state, self._researchers())
        ids = {t.id for t in tasks}
        for t in tasks:
            assert set(t.depends_on) <= ids


# ── Parking (TaskParked) ──────────────────────────────────────────────────────


class TestParking:
    """TaskParked is a control-flow signal, not a failure: the graph stops
    cleanly, the parked task stays runnable, and a later resume continues."""

    async def test_parking_stops_the_graph_without_failing(self, tmp_path):
        log: list[str] = []
        ok = _recording_handler(log)

        async def park(task, state, ctx):
            log.append(f"{task.id}:parked")
            raise TaskParked

        tasks = [
            Task(id="a", type=TaskType.PLAN_QUERIES),
            Task(id="gate", type=TaskType.ANGLE_GATE, depends_on=["a"]),
            Task(id="after", type=TaskType.BUILD_PLAN, depends_on=["gate"]),
        ]
        sched = _scheduler(
            {
                TaskType.PLAN_QUERIES: ok,
                TaskType.ANGLE_GATE: park,
                TaskType.BUILD_PLAN: ok,
            }
        )
        # Returns normally — no exception, and no deadlock error despite
        # unfinished work.
        await sched.run(_state(tmp_path), tasks)

        assert sched.parked is True
        assert log == ["a", "gate:parked"]
        by_id = {t.id: t for t in sched.tasks}
        assert by_id["a"].status == TaskStatus.COMPLETED
        # Reset to PENDING so a resume re-runs it, by which point the answer exists.
        assert by_id["gate"].status == TaskStatus.PENDING
        assert by_id["after"].status == TaskStatus.PENDING
        # Parking is not a failure, so nothing is marked FAILED or CANCELLED.
        assert not any(t.status in (TaskStatus.FAILED, TaskStatus.CANCELLED) for t in sched.tasks)

    async def test_resume_after_parking_continues_past_the_gate(self, tmp_path):
        """Second run with the gate satisfied completes the graph, and does not
        re-run the already-completed upstream task."""
        log: list[str] = []
        ok = _recording_handler(log)
        answered = {"yet": False}

        async def gate(task, state, ctx):
            if not answered["yet"]:
                raise TaskParked
            log.append(task.id)

        handlers = {
            TaskType.PLAN_QUERIES: ok,
            TaskType.ANGLE_GATE: gate,
            TaskType.BUILD_PLAN: ok,
        }
        state = _state(tmp_path)

        first = _scheduler(handlers)
        await first.run(
            state,
            [
                Task(id="a", type=TaskType.PLAN_QUERIES),
                Task(id="gate", type=TaskType.ANGLE_GATE, depends_on=["a"]),
                Task(id="after", type=TaskType.BUILD_PLAN, depends_on=["gate"]),
            ],
        )
        assert first.parked is True
        assert log == ["a"]

        # The human answers, and the job is resumed from its checkpointed graph.
        answered["yet"] = True
        second = _scheduler(handlers)
        await second.run(state, first.tasks)

        assert second.parked is False
        # "a" is not re-run — it was already COMPLETED in the carried-over graph.
        assert log == ["a", "gate", "after"]
        assert all(t.status == TaskStatus.COMPLETED for t in second.tasks)

    async def test_parking_lets_in_flight_work_finish(self, tmp_path):
        """A parallel task already running when another parks should complete
        rather than be discarded — it may have made a paid LLM call."""
        log: list[str] = []

        async def slow(task, state, ctx):
            await asyncio.sleep(0.03)
            log.append(task.id)

        async def park(task, state, ctx):
            raise TaskParked

        tasks = [
            Task(id="slow", type=TaskType.RESEARCH),
            Task(id="gate", type=TaskType.ANGLE_GATE),
        ]
        sched = _scheduler({TaskType.RESEARCH: slow, TaskType.ANGLE_GATE: park})
        await sched.run(_state(tmp_path), tasks)

        assert sched.parked is True
        assert "slow" in log, "in-flight task should have been awaited, not cancelled"
        by_id = {t.id: t for t in sched.tasks}
        assert by_id["slow"].status == TaskStatus.COMPLETED

    async def test_parking_dispatches_no_further_ready_tasks(self, tmp_path):
        """Once parked, independent tasks that were merely *ready* must not start
        — otherwise a parked job keeps spending money."""
        log: list[str] = []
        ok = _recording_handler(log)

        async def park(task, state, ctx):
            raise TaskParked

        # "independent" has no dependency on the gate, so it is ready from the
        # start; it must not be dispatched after the park.
        tasks = [
            Task(id="gate", type=TaskType.ANGLE_GATE),
            Task(id="independent", type=TaskType.SEO, critical=False),
        ]
        sched = _scheduler({TaskType.ANGLE_GATE: park, TaskType.SEO: ok}, max_concurrency=1)
        await sched.run(_state(tmp_path), tasks)

        assert sched.parked is True
        assert log == [], f"nothing should run after parking, got {log}"


class TestOrchestratorParking:
    async def test_parked_run_marks_job_awaiting_input_and_checkpoints(self, tmp_path, monkeypatch):
        """A parked job is neither complete nor failed: the listing must say it's
        waiting, and the checkpoint must be durable so resume can pick it up."""
        from unittest.mock import AsyncMock, MagicMock

        import arti_core.orchestrator as orch_mod
        from arti_core.jobs.models import JobStatus
        from arti_core.jobs.registry import JobRegistry
        from arti_core.orchestrator import Orchestrator
        from arti_core.state import PipelineStatus
        from arti_core.tasks.scheduler import TaskParked

        registry = JobRegistry(db_path=str(tmp_path / "test.db"))
        await registry.initialize()
        project_path = tmp_path / "project"
        project_path.mkdir()
        job = await registry.create_job(
            topic="T", preferences={}, project_path=str(project_path), config={}
        )

        executed: list[str] = []

        async def stub(task, state, ctx):
            executed.append(task.id)
            if task.type is TaskType.ANGLE_GATE:
                raise TaskParked

        monkeypatch.setattr(orch_mod, "build_handlers", lambda: {t: stub for t in TaskType})

        router = MagicMock()
        router.get_provider = MagicMock(return_value=AsyncMock())
        router.get_model = MagicMock(return_value="test-model")
        router.has_role = MagicMock(return_value=True)
        router.get_usage = MagicMock(return_value=[])
        router._assignments = {"researcher_1": {"provider": "qwen"}}

        orch = Orchestrator(
            registry=registry, router=router, tavily_key="fake", prompts_dir="config/prompts"
        )
        state = PipelineState(
            job_id=job.id, topic="T", preferences={}, project_path=str(project_path)
        )
        result = await orch.run(state, job.id)

        assert result.status is PipelineStatus.AWAITING_APPROVAL
        assert (await registry.get_job(job.id)).status == JobStatus.AWAITING_INPUT

        # Everything downstream of the gate is untouched...
        assert "build_plan" not in executed
        assert "export" not in executed
        # ...and the checkpoint reached the database, so resume can continue.
        stored = await registry.load_state(job.id)
        assert stored is not None
        by_id = {t["id"]: t for t in stored["tasks"]}
        assert by_id["angle_gate"]["status"] == "pending"
        assert by_id["propose_angles"]["status"] == "completed"


class TestPlanningGuardGranularity:
    """Regression tests for the bug durable gates would have exposed: all three
    planning tasks previously shared one `state.plan is not None` guard."""

    def _researchers(self):
        return [("researcher_1", "qwen", "qwen-plus")]

    def _angle(self, angle_id=1):
        from arti_core.state import AngleOption

        return AngleOption(id=angle_id, title="A", description="D", target_audience="G", tone="t")

    def test_parked_at_angle_gate_does_not_replan_angles(self, tmp_path):
        """State when a job parks at the angle gate: angles proposed, none chosen,
        no plan. propose_angles must be treated as done — re-running it would burn
        an LLM call and overwrite the very angles the human is being shown."""
        state = _state(tmp_path)
        state.proposed_angles = [self._angle(1), self._angle(2)]

        by_id = {t.id: t for t in build_seed_graph(state, self._researchers())}
        assert by_id["propose_angles"].status == TaskStatus.COMPLETED
        assert by_id["angle_gate"].status == TaskStatus.PENDING
        assert by_id["build_plan"].status == TaskStatus.PENDING

    def test_after_angle_chosen_only_build_plan_remains(self, tmp_path):
        state = _state(tmp_path)
        state.proposed_angles = [self._angle(1)]
        state.chosen_angle_id = 1

        by_id = {t.id: t for t in build_seed_graph(state, self._researchers())}
        assert by_id["propose_angles"].status == TaskStatus.COMPLETED
        assert by_id["angle_gate"].status == TaskStatus.COMPLETED
        assert by_id["build_plan"].status == TaskStatus.PENDING

    def test_a_built_plan_completes_all_three(self, tmp_path):
        state = _state(tmp_path)
        state.plan = _minimal_article_plan()

        by_id = {t.id: t for t in build_seed_graph(state, self._researchers())}
        for tid in ("propose_angles", "angle_gate", "build_plan"):
            assert by_id[tid].status == TaskStatus.COMPLETED, tid

    def test_parked_at_image_gate_does_not_replan_prompts(self, tmp_path):
        """Same shape for images: prompts exist but aren't approved."""
        state = _state(tmp_path)
        state.image_prompts = [
            ImagePrompt(id="main", type="main", title="H", prompt="p", placement="top")
        ]

        by_id = {t.id: t for t in build_seed_graph(state, self._researchers())}
        assert by_id["plan_images"].status == TaskStatus.COMPLETED
        assert by_id["image_gate"].status == TaskStatus.PENDING
        assert by_id["generate_images"].status == TaskStatus.PENDING


def _minimal_article_plan():
    from arti_core.state import AngleOption, ArticlePlan, SectionPlan

    return ArticlePlan(
        chosen_angle=AngleOption(id=1, title="A", description="D", target_audience="G", tone="t"),
        headline_options=["H"],
        sections=[SectionPlan(id="s0", title="Intro", key_points=["p"], estimated_words=100)],
        voice_guide="Clear",
        total_target_words=100,
    )
