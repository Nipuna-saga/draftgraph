"""Builds an Orchestrator wired for web-mode: database-backed gates, pipeline
config resolved from Settings. Shared by both execution paths — the interim
in-process runner (backend/runner.py, SQLite dev) and the procrastinate
worker (backend/worker.py, Postgres production) — so gate wiring and config
resolution can't drift between them.

Each caller supplies its own `on_checkpoint`: the two paths snapshot live
usage and broadcast differently (in-process pub/sub vs. Postgres LISTEN/NOTIFY),
which is the one thing that has to differ between them.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from arti_core.orchestrator import GateCallables, Orchestrator
from arti_core.state import PipelineState

from backend.gates import DatabaseGates

if TYPE_CHECKING:
    from arti_core.jobs.models import ModelSetting
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings


def resolve_pipeline_config(pipeline_config: dict, overrides: list[ModelSetting]) -> dict:
    """Applies admin-configured model_settings overrides (see the "Model
    Settings" admin screen) on top of the static YAML config, without
    mutating `pipeline_config` in place — it's `settings.pipeline_config`,
    cached for the whole process lifetime via get_settings()'s lru_cache and
    shared by every job, so an in-place edit here would leak into every
    other job built afterward.
    """
    if not overrides:
        return pipeline_config
    agents = {**pipeline_config.get("agents", {})}
    for setting in overrides:
        agents[setting.role] = {
            **agents.get(setting.role, {}),
            "provider": setting.provider,
            "model": setting.model,
        }
    return {**pipeline_config, "agents": agents}


# Preference keys the New Article form's "Advanced settings" section can
# set, and where each one lands in the pipeline config. Only ever present in
# preferences when the user actually changed it from the config default (see
# JobCreate.to_preferences) — absent means "use config/default.yaml as-is".
_PIPELINE_OVERRIDE_KEYS = {
    "writing_strategy": ("writing", "strategy"),
    "voting_strategy": ("pipeline", "voting_strategy"),
    "supervisor_approval_threshold": ("pipeline", "supervisor_approval_threshold"),
}


def apply_job_overrides(config: dict, preferences: dict) -> dict:
    """Per-job writing/voting-strategy overrides on top of the (already
    model_settings-resolved) config, without mutating the shared config
    object — same reasoning as resolve_pipeline_config's own docstring."""
    sections: dict[str, dict] = {}
    for pref_key, (section, config_key) in _PIPELINE_OVERRIDE_KEYS.items():
        if pref_key not in preferences:
            continue
        if section not in sections:
            sections[section] = {**config.get(section, {})}
        sections[section][config_key] = preferences[pref_key]
    if not sections:
        return config
    return {**config, **sections}


async def build_orchestrator(
    settings: Settings,
    registry: JobRegistry,
    job_id: str,
    *,
    on_checkpoint: Callable[[str, PipelineState], Awaitable[None]] | None = None,
) -> Orchestrator:
    from arti_core.models.router import ModelRouter
    from arti_core.writing.strategy import WritingStrategy

    config = resolve_pipeline_config(settings.pipeline_config, await registry.list_model_settings())
    job = await registry.get_job(job_id)
    config = apply_job_overrides(config, job.preferences or {})
    pipeline = config.get("pipeline", {})
    gates = DatabaseGates(registry, job_id)
    return Orchestrator(
        registry=registry,
        router=ModelRouter(config),
        tavily_key=os.getenv("TAVILY_API_KEY", ""),
        prompts_dir=str(settings.config_path.parent / "prompts"),
        max_revision_rounds=pipeline.get("max_revisions", 3),
        voting_strategy=pipeline.get("voting_strategy", "average"),
        voting_threshold=pipeline.get("supervisor_approval_threshold", 8.0),
        writing_strategy=WritingStrategy.from_config(config),
        gates=GateCallables(
            query_gate=gates.query_gate,
            angle_gate=gates.angle_gate,
            image_gate=gates.image_gate,
        ),
        on_checkpoint=on_checkpoint,
    )


async def load_state(registry: JobRegistry, job_id: str, project_path: str) -> PipelineState:
    """The checkpoint if one exists, else the job folder's state.json (jobs
    that finished a session before the DB checkpoint existed)."""
    stored = await registry.load_state(job_id)
    if stored is not None:
        return PipelineState.model_validate(stored)
    return PipelineState.load_from(project_path)
