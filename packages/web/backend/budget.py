"""Budget: allocated ceiling vs. actual spend across every job.

There's no separate ledger table. Spend is computed on demand: finished work
comes from each job's usage.json (via backend.costs), and every running
job's not-yet-written session comes from backend.runner.live_usage() — the
live Orchestrator in-process, or each worker's DB snapshot. Recomputing on demand is fine at this scale —
personal or small-team job counts — and it means spend can never drift from
what usage.json / the live counters actually say.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend import runner
from backend.costs import ALL_JOBS_LIMIT, read_usage

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry

    from backend.api.config import Settings


@dataclass
class BudgetStatus:
    allocated: float | None
    spent: float
    remaining: float | None


async def compute_spent(
    registry: JobRegistry, live_costs: Mapping[str, float] | None = None
) -> float:
    """Total spend across every job. `live_costs` maps each running job's id
    to its in-flight session's cost, added on top of that job's usage.json
    (which only has its *prior* sessions — the in-flight one hasn't been
    written yet)."""
    live_costs = live_costs or {}
    total = 0.0
    jobs = await registry.list_jobs(limit=ALL_JOBS_LIMIT)
    for job in jobs:
        total += read_usage(job.project_path).total_cost_usd + live_costs.get(job.id, 0.0)
    return total


async def get_status(settings: Settings, registry: JobRegistry) -> BudgetStatus:
    live = await runner.live_usage(settings, registry)
    spent = await compute_spent(registry, {job_id: u.cost_usd for job_id, u in live.items()})
    allocated = settings.budget_usd
    remaining = None if allocated is None else max(allocated - spent, 0.0)
    return BudgetStatus(
        allocated=allocated,
        spent=round(spent, 6),
        remaining=None if remaining is None else round(remaining, 6),
    )
