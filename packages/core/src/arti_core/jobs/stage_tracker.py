from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from .models import StageStatus, StageType
from .registry import JobRegistry

if TYPE_CHECKING:
    from arti_core.models.router import ModelRouter


class _StageContext:
    """Passed to the 'as' clause of `async with tracker.track(...)`.
    Call set_output() to record tokens and output path before exiting."""

    def __init__(self, stage_id: str, registry: JobRegistry):
        self._stage_id = stage_id
        self._registry = registry
        self._tokens: int = 0
        self._input_tokens: int = 0
        self._output_tokens: int = 0
        self._output_path: str | None = None
        self._metadata: dict = {}

    def set_output(
        self,
        result: Any = None,
        tokens: int = 0,
        output_path: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        self._tokens = tokens
        self._output_path = output_path
        self._metadata = metadata or {}


class StageTracker:
    """Context manager that automatically tracks stage lifecycle in the registry."""

    def __init__(self, registry: JobRegistry, job_id: str, router: ModelRouter | None = None):
        self.registry = registry
        self.job_id = job_id
        # Optional: when given, track() auto-derives model_used and captures
        # real input/output tokens for any stage with a known agent_role —
        # see the class-level note on _capture_usage for how and why.
        self.router = router

    def _capture_usage(self, ctx: _StageContext, agent_role: str | None) -> None:
        """Reads the provider's *last call* usage for `agent_role` (not its
        cumulative counter — see LLMProvider.last_input_tokens) and stashes
        it on `ctx`. Safe under concurrent callers sharing one provider
        instance: this runs synchronously right after `yield ctx` resumes,
        i.e. immediately after the stage's own coroutine (which made the
        actual provider call) finished — no await in between for another
        coroutine to interleave through."""
        if self.router is None or agent_role is None or not self.router.has_role(agent_role):
            return
        provider = self.router.get_provider(agent_role)
        ctx._input_tokens = provider.last_input_tokens
        ctx._output_tokens = provider.last_output_tokens

    @asynccontextmanager
    async def track(
        self,
        stage_type: StageType,
        label: str,
        agent_role: str | None = None,
        model_used: str | None = None,
    ):
        """Async context manager for a single stage.

        Usage:
            async with tracker.track(StageType.RESEARCH, "Claude Research", "researcher_1") as stage:
                result = await researcher.run(state)
                stage.set_output(result, output_path="research/claude_raw.md")

        model_used and input/output tokens are auto-derived from `router`
        (see __init__) whenever `agent_role` names a real role — no need for
        callers to pass them by hand.

        On success: marks COMPLETED with duration, tokens, output.
        On failure: marks FAILED with error, then re-raises.
        """
        if model_used is None and self.router is not None and agent_role is not None:
            if self.router.has_role(agent_role):
                model_used = self.router.get_model(agent_role)

        stage = await self.registry.create_stage(
            self.job_id, stage_type, label, agent_role=agent_role, model_used=model_used
        )
        await self.registry.start_stage(stage.id, model_used=model_used)
        ctx = _StageContext(stage.id, self.registry)

        try:
            yield ctx
            self._capture_usage(ctx, agent_role)
            await self.registry.complete_stage(
                stage.id,
                tokens_used=ctx._tokens or (ctx._input_tokens + ctx._output_tokens),
                input_tokens=ctx._input_tokens,
                output_tokens=ctx._output_tokens,
                output_path=ctx._output_path,
                metadata=ctx._metadata,
            )
        except Exception as exc:
            await self.registry.fail_stage(stage.id, str(exc))
            raise

    async def track_parallel(self, stages: list[dict]) -> list[Any]:
        """Track multiple parallel stages.

        Each stage dict must have: type, label, coro
        Optional keys: agent_role, model_used, tokens, output_path

        `output_path` records where the caller already wrote (or is about to
        write) this stage's content on disk — e.g. a per-section draft file —
        so the UI can offer it as a viewable artifact. It is metadata only;
        this method does not write anything itself.

        Runs all coroutines with asyncio.gather. If a stage fails, others
        continue and the exception is recorded — it is NOT re-raised here.
        Returns a list where each entry is the result or the exception.

        Usage:
            results = await tracker.track_parallel([
                {"type": StageType.RESEARCH, "label": "Claude Research",
                 "agent_role": "researcher_1", "coro": researcher.run(state)},
                {"type": StageType.SEO, "label": "SEO Analysis",
                 "coro": seo.run(state)},
            ])
        """

        async def _run_one(stage_def: dict) -> Any:
            async with self.track(
                stage_def["type"],
                stage_def["label"],
                agent_role=stage_def.get("agent_role"),
                model_used=stage_def.get("model_used"),
            ) as ctx:
                result = await stage_def["coro"]
                ctx.set_output(
                    result,
                    tokens=stage_def.get("tokens", 0),
                    output_path=stage_def.get("output_path"),
                )
                return result

        return await asyncio.gather(
            *[_run_one(s) for s in stages],
            return_exceptions=True,
        )

    async def get_resume_point(self) -> StageType | None:
        """Find the right stage to resume from:
        - FAILED stage → resume from that stage (retry it)
        - RUNNING stage (interrupted) → resume from that stage
        - AWAITING_INPUT → resume from human approval gate
        - All completed → nothing to resume (returns None)
        """
        stages = await self.registry.get_stages(self.job_id)

        for stage in stages:
            if stage.status in (StageStatus.FAILED, StageStatus.RUNNING):
                return stage.stage_type
            if stage.status == StageStatus.PENDING:
                # A pending stage that was never started means we stopped before it
                return stage.stage_type

        # Check for awaiting_input status on the job
        job = await self.registry.get_job(self.job_id)
        from .models import JobStatus

        if job.status == JobStatus.AWAITING_INPUT:
            return StageType.HUMAN_APPROVAL

        return None
