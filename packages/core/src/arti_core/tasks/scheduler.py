from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from arti_core.tasks.models import Task, TaskStatus, TaskType

if TYPE_CHECKING:
    from arti_core.state import PipelineState

logger = logging.getLogger(__name__)

# A handler runs one task, mutates state in place, and may return new tasks
# to enqueue (or None).
Handler = Callable[[Task, "PipelineState", Any], Awaitable["list[Task] | None"]]


class Budgets(BaseModel):
    """Hard caps enforced by the scheduler, independent of handler logic.

    Handlers enforce their own domain limits (e.g. max_revision_rounds);
    these are the backstop so a misbehaving handler can't run away.
    """

    max_tasks_per_type: dict[str, int] = Field(default_factory=dict)
    max_emission_depth: int = 6
    max_total_tasks: int = 200


async def _noop_checkpoint(state: PipelineState, tasks: list[Task]) -> None:
    """Default when no checkpoint is supplied (tests, dry runs)."""
    return None


class SchedulerError(RuntimeError):
    pass


class TaskParked(Exception):  # noqa: N818 — a control-flow signal, not an error
    """Raised by a handler that cannot proceed until external input arrives.

    This is *not* a failure. The scheduler stops dispatching new work, lets
    in-flight tasks finish, and returns normally with `parked` set. The parked
    task is reset to PENDING so a later resume re-runs it — by which point the
    input it was waiting for is available and it proceeds.

    Used by the web app's human gates: rather than holding a coroutine open for
    however long a person takes to answer, the gate records what it needs and
    parks the job. See docs/productionization_plan.md §4.
    """


class Scheduler:
    """Dependency-aware async task scheduler.

    Runs all READY tasks concurrently (up to max_concurrency), lets handlers
    emit follow-up tasks, and checkpoints after every task completes so a
    crash or Ctrl+C resumes cleanly.

    Readiness: a PENDING task is ready when every dependency is terminal and
    every *critical* dependency is COMPLETED. A task whose critical dependency
    failed or was cancelled is cancelled (cascade). Non-critical dependency
    failures do not block dependents — e.g. one researcher of three failing
    still unblocks the research merge.
    """

    def __init__(
        self,
        handlers: dict[TaskType, Handler],
        ctx: Any,
        budgets: Budgets | None = None,
        max_concurrency: int = 8,
        checkpoint: Callable[[PipelineState, list[Task]], Awaitable[None]] | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self._handlers = handlers
        self._ctx = ctx
        self._budgets = budgets or Budgets()
        self._max_concurrency = max_concurrency
        # Awaitable because the checkpoint now writes to the database, not just
        # a local file.
        self._checkpoint = checkpoint or _noop_checkpoint
        self._log = log or (lambda msg: None)
        self._tasks: dict[str, Task] = {}
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._parked: bool = False

    @property
    def tasks(self) -> list[Task]:
        return list(self._tasks.values())

    @property
    def parked(self) -> bool:
        """True when a handler parked the graph awaiting external input."""
        return self._parked

    async def run(self, state: PipelineState, seed: list[Task]) -> PipelineState:
        self._tasks = {t.id: t for t in seed}
        self._validate_graph()

        self._parked = False
        running: dict[asyncio.Task[list[Task] | None], Task] = {}
        try:
            while True:
                self._cascade_cancellations()

                # Once parked, dispatch nothing new — but let whatever is already
                # in flight finish rather than discarding completed work.
                for task in [] if self._parked else self._ready_tasks():
                    if len(running) >= self._max_concurrency:
                        break
                    task.status = TaskStatus.RUNNING
                    task.started_at = datetime.now()
                    new_fut: asyncio.Task[list[Task] | None] = asyncio.ensure_future(
                        self._execute(task, state)
                    )
                    running[new_fut] = task

                if not running:
                    break

                done, _ = await asyncio.wait(running.keys(), return_when=asyncio.FIRST_COMPLETED)
                for done_fut in done:
                    task = running.pop(done_fut)
                    exc = done_fut.exception()
                    if isinstance(exc, TaskParked):
                        self._on_parked(task)
                    elif exc is not None:
                        self._on_failure(task, exc)
                    else:
                        self._on_success(task, done_fut.result())
                    await self._checkpoint(state, self.tasks)
        finally:
            for pending_fut in running:
                pending_fut.cancel()
            if running:
                await asyncio.gather(*running.keys(), return_exceptions=True)

        # Parking leaves work deliberately unfinished, so the deadlock check
        # below would misreport it.
        if self._parked:
            return state

        # A critical failure raises out of _on_failure before we get here, so
        # remaining non-COMPLETED tasks mean either cancellation cascade or a
        # dependency deadlock in the seed graph.
        stuck = [t.id for t in self._tasks.values() if t.status == TaskStatus.PENDING]
        if stuck:
            raise SchedulerError(
                f"Scheduler stopped with unrunnable tasks (dependency deadlock?): {stuck}"
            )
        return state

    # ------------------------------------------------------------------

    async def _execute(self, task: Task, state: PipelineState) -> list[Task] | None:
        handler = self._handlers.get(task.type)
        if handler is None:
            raise SchedulerError(f"No handler registered for task type {task.type}")
        if task.resource:
            sem = self._semaphores.setdefault(task.resource, asyncio.Semaphore(1))
            async with sem:
                return await handler(task, state, self._ctx)
        return await handler(task, state, self._ctx)

    def _ready_tasks(self) -> list[Task]:
        ready = []
        for task in self._tasks.values():
            if task.status != TaskStatus.PENDING:
                continue
            deps = [self._tasks[d] for d in task.depends_on if d in self._tasks]
            if all(d.is_terminal() for d in deps) and all(
                d.status == TaskStatus.COMPLETED for d in deps if d.critical
            ):
                ready.append(task)
        ready.sort(key=lambda t: -t.priority)
        return ready

    def _cascade_cancellations(self) -> None:
        """Cancel PENDING tasks whose critical dependency failed/was cancelled."""
        changed = True
        while changed:
            changed = False
            for task in self._tasks.values():
                if task.status != TaskStatus.PENDING:
                    continue
                for dep_id in task.depends_on:
                    dep = self._tasks.get(dep_id)
                    if (
                        dep
                        and dep.critical
                        and dep.status
                        in (
                            TaskStatus.FAILED,
                            TaskStatus.CANCELLED,
                        )
                    ):
                        task.status = TaskStatus.CANCELLED
                        task.error = f"Cancelled: critical dependency {dep_id} did not complete"
                        changed = True
                        break

    def _on_success(self, task: Task, new_tasks: list[Task] | None) -> None:
        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now()
        for new in new_tasks or []:
            self._emit(task, new)

    def _on_parked(self, task: Task) -> None:
        """Reset the task so a resume re-runs it, and stop the graph."""
        task.status = TaskStatus.PENDING
        task.started_at = None
        self._parked = True
        self._log(f"[cyan]⏸ {task.id} parked — awaiting input[/cyan]")

    def _on_failure(self, task: Task, exc: BaseException) -> None:
        task.attempts += 1
        task.error = str(exc)
        if task.attempts < task.max_attempts:
            task.status = TaskStatus.PENDING
            self._log(
                f"[yellow]⚠ Task {task.id} failed (attempt {task.attempts}), retrying[/yellow]"
            )
            return
        task.status = TaskStatus.FAILED
        task.completed_at = datetime.now()
        if task.critical:
            raise exc
        logger.warning("Non-critical task %s failed: %s", task.id, exc)
        self._log(f"[yellow]⚠ {task.id} failed (non-fatal): {exc}[/yellow]")

    def _emit(self, parent: Task, new: Task) -> None:
        if new.id in self._tasks:
            logger.warning("Emission skipped: task id %s already exists", new.id)
            return

        new.emitted_by = parent.id
        new.depth = parent.depth + 1

        if len(self._tasks) + 1 > self._budgets.max_total_tasks:
            self._log(f"[yellow]⚠ Budget: max_total_tasks reached, dropping {new.id}[/yellow]")
            return
        if new.depth > self._budgets.max_emission_depth:
            self._log(f"[yellow]⚠ Budget: emission depth exceeded, dropping {new.id}[/yellow]")
            return
        cap = self._budgets.max_tasks_per_type.get(new.type.value)
        if cap is not None:
            existing = sum(1 for t in self._tasks.values() if t.type == new.type)
            if existing + 1 > cap:
                self._log(
                    f"[yellow]⚠ Budget: cap for {new.type.value} reached, dropping {new.id}[/yellow]"
                )
                return

        # Insert this task before its `blocks` targets
        for blocked_id in new.blocks:
            blocked = self._tasks.get(blocked_id)
            if blocked and new.id not in blocked.depends_on:
                blocked.depends_on.append(new.id)

        self._tasks[new.id] = new

    def _validate_graph(self) -> None:
        for task in self._tasks.values():
            for dep in task.depends_on:
                if dep not in self._tasks:
                    raise SchedulerError(f"Task {task.id} depends on unknown task {dep}")
