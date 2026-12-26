"""Cross-job endpoints: aggregate stats and the budget ceiling.

Separate from routers/jobs.py because these aren't scoped to one job — they
read every job's usage.json plus (for /budget) the live cost of whichever job
is currently running.
"""

from __future__ import annotations

from fastapi import APIRouter
from arti_core.jobs.models import UserRole

from backend import budget as budget_mod
from backend import runner
from backend.api.deps import CurrentUserDep, RegistryDep
from backend.api.schemas import STYLE_PRESETS, BudgetOut, StatsOut, StyleOut
from backend.costs import ALL_JOBS_LIMIT, read_usage

router = APIRouter(tags=["meta"])


@router.get("/stats", response_model=StatsOut)
async def get_stats(registry: RegistryDep, user: CurrentUserDep) -> StatsOut:
    """Total spend and tokens across the current user's jobs (every job, for
    an admin), including whatever each running job has spent so far this
    session.

    Scoped by owner_id like GET /jobs — unlike /budget below, which stays
    deployment-wide on purpose (it's the operator's actual spend ceiling
    against a shared platform-key bill, not a per-user quota, and the
    pre-flight check that blocks job creation uses that same total)."""
    from backend.api.config import get_settings

    settings = get_settings()
    owner_id = None if user.role == UserRole.ADMIN else user.id
    jobs = await registry.list_jobs(limit=ALL_JOBS_LIMIT, owner_id=owner_id)
    live = await runner.live_usage(settings, registry)

    total_cost = 0.0
    total_in = 0
    total_out = 0
    for job in jobs:
        usage = read_usage(job.project_path)
        total_cost += usage.total_cost_usd
        total_in += usage.total_input_tokens
        total_out += usage.total_output_tokens
        if (running := live.get(job.id)) is not None:
            total_cost += running.cost_usd
            total_in += running.input_tokens
            total_out += running.output_tokens

    return StatsOut(
        total_cost_usd=round(total_cost, 6),
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        job_count=len(jobs),
    )


@router.get("/styles", response_model=list[StyleOut])
async def list_styles(user: CurrentUserDep) -> list[StyleOut]:
    """Suggested writing styles for the new-job form (also Slack's /write
    form). Any other style is fine too — see STYLE_PRESETS."""
    return [StyleOut(label=label, value=value) for label, value in STYLE_PRESETS]


@router.get("/budget", response_model=BudgetOut)
async def get_budget(registry: RegistryDep) -> BudgetOut:
    # Local import, like jobs.py's write endpoints: resolved at call time so
    # tests can monkeypatch backend.api.config.get_settings per request.
    from backend.api.config import get_settings

    status = await budget_mod.get_status(get_settings(), registry)
    return BudgetOut(
        allocated_usd=status.allocated,
        spent_usd=status.spent,
        remaining_usd=status.remaining,
    )
