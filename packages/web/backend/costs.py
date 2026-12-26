"""Cost aggregation from a job's usage.json.

Extracted from the /cost endpoint so the same logic can total spend across
every job (for the budget guard and the dashboard stats bar) without
duplicating the parsing and aggregation.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from arti_core.jobs.registry import JobRegistry

logger = logging.getLogger(__name__)

# Large enough to mean "all of them" for a personal/small-team deployment.
# Revisit if this tool ever needs to page through jobs at real scale.
ALL_JOBS_LIMIT = 10_000


@dataclass
class ModelUsage:
    provider: str
    model: str
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


@dataclass
class ImageUsage:
    model: str = ""
    generated: int = 0
    failed: int = 0
    cost_usd: float = 0.0


@dataclass
class Usage:
    per_model: list[ModelUsage] = field(default_factory=list)
    images: ImageUsage = field(default_factory=ImageUsage)
    sessions: int = 0

    @property
    def total_input_tokens(self) -> int:
        return sum(m.input_tokens for m in self.per_model)

    @property
    def total_output_tokens(self) -> int:
        return sum(m.output_tokens for m in self.per_model)

    @property
    def total_cost_usd(self) -> float:
        return sum(m.cost_usd for m in self.per_model) + self.images.cost_usd


def read_usage(project_path: str) -> Usage:
    """Aggregate by (provider, model) across every session in usage.json.

    Returns an empty Usage (not an error) when the file is missing or
    unreadable — "no usage recorded yet" is a normal state for a job that
    hasn't finished a round of LLM calls.
    """
    usage_path = Path(project_path) / "usage.json"
    if not usage_path.exists():
        return Usage()

    try:
        sessions: list[dict] = json.loads(usage_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read usage.json at %s: %s", usage_path, exc)
        return Usage()

    agg: dict[tuple[str, str], ModelUsage] = {}
    images = ImageUsage()
    for session in sessions:
        for row in session.get("providers", []):
            key = (row.get("provider", ""), row.get("model", ""))
            entry = agg.setdefault(key, ModelUsage(provider=key[0], model=key[1]))
            entry.calls += row.get("calls", 0)
            entry.input_tokens += row.get("input", 0)
            entry.output_tokens += row.get("output", 0)
            entry.cost_usd += row.get("cost", 0.0)

        img = session.get("images", {})
        images.model = img.get("model") or images.model
        images.generated += img.get("generated", 0)
        images.failed += img.get("failed", 0)
        images.cost_usd += img.get("cost", 0.0)

    per_model = sorted(agg.values(), key=lambda m: m.cost_usd, reverse=True)
    return Usage(per_model=per_model, images=images, sessions=len(sessions))


@dataclass
class JobCostEstimate:
    avg_cost_usd: float
    avg_input_tokens: float
    avg_output_tokens: float
    sample_size: int
    # False when no completed job was within ~30% of the requested word
    # count, so the estimate fell back to averaging every completed job
    # instead — the frontend should say so rather than imply precision that
    # isn't there.
    matched_by_word_count: bool


# How close a past job's word_count has to be to count as "similar" — wide
# enough that a personal/small-team job history has a chance of a match,
# tight enough to mean something (word count is the one preference most
# directly tied to how much gets written, even though it doesn't scale
# research/planning stages at all).
_WORD_COUNT_TOLERANCE = 0.30


async def estimate_new_job_cost(
    registry: JobRegistry, owner_id: str, word_count: int
) -> JobCostEstimate | None:
    """Average actual cost/tokens from this user's own completed articles
    with a similar word count, falling back to all of their completed
    articles if none are close. None if they have no completed articles at
    all yet — nothing to estimate from.

    Deliberately not a per-word linear model: word count doesn't map
    linearly to token usage in this pipeline (research/planning stages don't
    scale with target length at all, only writing does), so a fabricated
    formula would be less honest than an average of real past runs.

    Always scoped to `owner_id`'s own jobs, even for an admin — this answers
    "what will *my* article cost", not a deployment-wide figure.
    """
    from arti_core.jobs.models import JobStatus

    completed = await registry.list_jobs(
        status=JobStatus.COMPLETED, owner_id=owner_id, limit=ALL_JOBS_LIMIT
    )
    if not completed:
        return None

    lo, hi = word_count * (1 - _WORD_COUNT_TOLERANCE), word_count * (1 + _WORD_COUNT_TOLERANCE)
    similar = [j for j in completed if lo <= (j.preferences or {}).get("word_count", -1) <= hi]

    matched_by_word_count = bool(similar)
    sample = similar if similar else completed

    usages = [read_usage(j.project_path) for j in sample]
    n = len(usages)
    return JobCostEstimate(
        avg_cost_usd=sum(u.total_cost_usd for u in usages) / n,
        avg_input_tokens=sum(u.total_input_tokens for u in usages) / n,
        avg_output_tokens=sum(u.total_output_tokens for u in usages) / n,
        sample_size=n,
        matched_by_word_count=matched_by_word_count,
    )
