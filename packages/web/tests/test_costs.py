"""Tests for backend/costs.py's estimate_new_job_cost."""

from __future__ import annotations

import json

import pytest
from arti_core.jobs.models import JobStatus
from arti_core.jobs.registry import JobRegistry

from backend.api.config import Settings
from backend.costs import estimate_new_job_cost
from backend.db import open_registry


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(db_path=str(tmp_path / "jobs.db"), config_path=tmp_path / "default.yaml")


@pytest.fixture
async def registry(settings) -> JobRegistry:
    reg = open_registry(settings)
    await reg.initialize()
    return reg


async def _completed_job(
    registry, tmp_path, name: str, *, word_count: int, cost: float, owner_id: str = "user-1"
):
    project = tmp_path / name
    project.mkdir()
    job = await registry.create_job(
        topic=name,
        preferences={"word_count": word_count},
        project_path=str(project),
        config={},
        owner_id=owner_id,
    )
    (project / "usage.json").write_text(
        json.dumps(
            [
                {
                    "providers": [
                        {
                            "provider": "anthropic",
                            "model": "claude-sonnet-5",
                            "calls": 1,
                            "input": 1000,
                            "output": 500,
                            "cost": cost,
                        }
                    ],
                    "images": {},
                }
            ]
        )
    )
    await registry.update_job_status(job.id, JobStatus.COMPLETED)
    return job


class TestEstimateNewJobCost:
    async def test_none_with_no_completed_jobs(self, registry):
        assert await estimate_new_job_cost(registry, "user-1", 1200) is None

    async def test_averages_jobs_with_similar_word_count(self, registry, tmp_path):
        await _completed_job(registry, tmp_path, "a", word_count=1200, cost=1.0)
        await _completed_job(registry, tmp_path, "b", word_count=1300, cost=3.0)
        # Far off — must not be included in the "similar" match.
        await _completed_job(registry, tmp_path, "c", word_count=5000, cost=100.0)

        estimate = await estimate_new_job_cost(registry, "user-1", 1200)
        assert estimate is not None
        assert estimate.matched_by_word_count is True
        assert estimate.sample_size == 2
        assert estimate.avg_cost_usd == pytest.approx(2.0)

    async def test_falls_back_to_all_completed_jobs_when_none_are_similar(self, registry, tmp_path):
        await _completed_job(registry, tmp_path, "a", word_count=5000, cost=10.0)
        await _completed_job(registry, tmp_path, "b", word_count=6000, cost=20.0)

        estimate = await estimate_new_job_cost(registry, "user-1", 500)
        assert estimate is not None
        assert estimate.matched_by_word_count is False
        assert estimate.sample_size == 2
        assert estimate.avg_cost_usd == pytest.approx(15.0)

    async def test_only_considers_the_given_owners_jobs(self, registry, tmp_path):
        await _completed_job(registry, tmp_path, "mine", word_count=1200, cost=1.0, owner_id="me")
        await _completed_job(
            registry, tmp_path, "theirs", word_count=1200, cost=999.0, owner_id="someone-else"
        )

        estimate = await estimate_new_job_cost(registry, "me", 1200)
        assert estimate is not None
        assert estimate.sample_size == 1
        assert estimate.avg_cost_usd == pytest.approx(1.0)

    async def test_non_completed_jobs_are_excluded(self, registry, tmp_path):
        project = tmp_path / "still-running"
        project.mkdir()
        await registry.create_job(
            topic="running",
            preferences={"word_count": 1200},
            project_path=str(project),
            config={},
            owner_id="user-1",
        )
        # Not marked COMPLETED — should be invisible to the estimate.
        assert await estimate_new_job_cost(registry, "user-1", 1200) is None
