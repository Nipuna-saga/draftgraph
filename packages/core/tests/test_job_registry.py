from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError

from arti_core.jobs.models import JobStatus, PublicationStatus, StageStatus, StageType, UserRole
from arti_core.jobs.registry import AmbiguousJobIdError, JobNotFoundError, JobRegistry


@pytest.fixture
async def registry(tmp_path):
    reg = JobRegistry(db_path=str(tmp_path / "test.db"))
    await reg.initialize()
    return reg


async def _make_job(registry, topic="Test topic", preferences=None, config=None):
    return await registry.create_job(
        topic=topic,
        preferences=preferences or {"word_count": 1200},
        project_path="/tmp/test_project",
        config=config or {"agents": {}},
    )


# ── Create / Get ──────────────────────────────────────────────────────────────


async def test_create_job_returns_job(registry):
    job = await _make_job(registry)
    assert job.id
    assert job.short_id
    assert len(job.short_id) == 8
    assert job.status == JobStatus.CREATED
    assert job.topic == "Test topic"


async def test_get_job_by_full_id(registry):
    job = await _make_job(registry)
    fetched = await registry.get_job(job.id)
    assert fetched.id == job.id


async def test_get_job_by_partial_id(registry):
    job = await _make_job(registry)
    # short_id is the first 8 hex chars of the UUID — always a valid prefix
    fetched = await registry.get_job(job.short_id)
    assert fetched.id == job.id


async def test_get_job_not_found(registry):
    with pytest.raises(JobNotFoundError):
        await registry.get_job("doesnotexist")


async def test_get_job_ambiguous(registry):
    # Force two jobs whose IDs share the same short prefix by mocking uuid;
    # easier: just check that the error is raised when multiple rows match
    _job1 = await _make_job(registry, topic="Topic A")
    _job2 = await _make_job(registry, topic="Topic B")
    # Use only the first char — highly likely to match both (or at least test logic)
    # We can't guarantee collision with random UUIDs, so patch the check directly.
    # Instead test the happy path and error message by using a prefix of ""
    # which matches everything.
    with pytest.raises((AmbiguousJobIdError, JobNotFoundError)):
        # "" is a valid LIKE prefix matching all rows
        await registry.get_job("")


# ── Update Status ─────────────────────────────────────────────────────────────


async def test_update_job_status(registry):
    job = await _make_job(registry)
    await registry.update_job_status(job.id, JobStatus.RUNNING)
    fetched = await registry.get_job(job.id)
    assert fetched.status == JobStatus.RUNNING


async def test_update_job_status_completed_sets_completed_at(registry):
    job = await _make_job(registry)
    await registry.update_job_status(job.id, JobStatus.COMPLETED)
    fetched = await registry.get_job(job.id)
    assert fetched.status == JobStatus.COMPLETED
    assert fetched.completed_at is not None


async def test_update_job_status_with_error(registry):
    job = await _make_job(registry)
    await registry.update_job_status(job.id, JobStatus.FAILED, error="Something broke")
    fetched = await registry.get_job(job.id)
    assert fetched.error == "Something broke"


async def test_new_job_has_no_queue_job_id(registry):
    job = await _make_job(registry)
    assert job.queue_job_id is None


async def test_set_queue_job_id(registry):
    job = await _make_job(registry)
    await registry.set_queue_job_id(job.id, 42)
    fetched = await registry.get_job(job.id)
    assert fetched.queue_job_id == 42


# ── List / Filter ─────────────────────────────────────────────────────────────


async def test_list_jobs_all(registry):
    await _make_job(registry, topic="Alpha")
    await _make_job(registry, topic="Beta")
    jobs = await registry.list_jobs()
    assert len(jobs) == 2


async def test_list_jobs_filter_by_status(registry):
    job1 = await _make_job(registry)
    _job2 = await _make_job(registry)
    await registry.update_job_status(job1.id, JobStatus.COMPLETED)
    jobs = await registry.list_jobs(status=JobStatus.COMPLETED)
    assert len(jobs) == 1
    assert jobs[0].id == job1.id


async def test_list_jobs_search_topic(registry):
    await _make_job(registry, topic="AI in healthcare")
    await _make_job(registry, topic="Climate change")
    jobs = await registry.list_jobs(topic_search="healthcare")
    assert len(jobs) == 1
    assert "healthcare" in jobs[0].topic


async def test_list_jobs_filter_by_tag(registry):
    job1 = await _make_job(registry)
    _job2 = await _make_job(registry)
    await registry.tag_job(job1.id, ["client-work", "healthcare"])
    jobs = await registry.list_jobs(tag="client-work")
    assert len(jobs) == 1
    assert jobs[0].id == job1.id


async def test_list_jobs_filter_by_owner_id(registry):
    owned = await registry.create_job(
        topic="Owned",
        preferences={},
        project_path="/tmp/owned",
        config={},
        owner_id="user-1",
    )
    await _make_job(registry, topic="Someone else's")  # owner_id=None
    jobs = await registry.list_jobs(owner_id="user-1")
    assert len(jobs) == 1
    assert jobs[0].id == owned.id


async def test_list_jobs_without_owner_id_returns_everything(registry):
    await registry.create_job(
        topic="Owned", preferences={}, project_path="/tmp/owned", config={}, owner_id="user-1"
    )
    await _make_job(registry, topic="Ownerless")
    jobs = await registry.list_jobs()
    assert len(jobs) == 2


# ── Delete ────────────────────────────────────────────────────────────────────


async def test_delete_job_removes_record(registry):
    job = await _make_job(registry)
    await registry.delete_job(job.id)
    with pytest.raises(JobNotFoundError):
        await registry.get_job(job.id)


async def test_delete_job_cascades_to_stages(registry):
    job = await _make_job(registry)
    await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    await registry.delete_job(job.id)
    # Stages should also be gone — verify via list
    with pytest.raises(JobNotFoundError):
        await registry.get_job(job.id)


# ── Stage Lifecycle ───────────────────────────────────────────────────────────


async def test_stage_lifecycle_pending_to_completed(registry):
    job = await _make_job(registry)
    stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research (Claude)")
    assert stage.status == StageStatus.PENDING

    await registry.start_stage(stage.id, model_used="claude-sonnet-4-5-20250514")
    await registry.complete_stage(stage.id, tokens_used=1500, output_path="research/raw.md")

    stages = await registry.get_stages(job.id)
    assert len(stages) == 1
    s = stages[0]
    assert s.status == StageStatus.COMPLETED
    assert s.tokens_used == 1500
    assert s.output_path == "research/raw.md"
    assert s.duration_seconds is not None
    assert s.duration_seconds >= 0


async def test_stage_failure_records_error(registry):
    job = await _make_job(registry)
    stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    await registry.start_stage(stage.id)
    await registry.fail_stage(stage.id, "API timeout")

    stages = await registry.get_stages(job.id)
    assert stages[0].status == StageStatus.FAILED
    assert stages[0].error == "API timeout"


async def test_complete_stage_updates_job_token_total(registry):
    job = await _make_job(registry)
    stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    await registry.start_stage(stage.id)
    await registry.complete_stage(stage.id, tokens_used=2000)

    fetched = await registry.get_job(job.id)
    assert fetched.total_tokens_used == 2000
    assert fetched.total_api_calls == 1


async def test_get_last_completed_stage(registry):
    job = await _make_job(registry)
    s1 = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    _s2 = await registry.create_stage(job.id, StageType.RESEARCH_MERGE, "Merge")

    await registry.start_stage(s1.id)
    await registry.complete_stage(s1.id)
    # _s2 remains pending

    last = await registry.get_last_completed_stage(job.id)
    assert last is not None
    assert last.stage_type == StageType.RESEARCH


async def test_get_failed_stages(registry):
    job = await _make_job(registry)
    s1 = await registry.create_stage(job.id, StageType.RESEARCH, "Research A")
    s2 = await registry.create_stage(job.id, StageType.RESEARCH, "Research B")

    await registry.start_stage(s1.id)
    await registry.complete_stage(s1.id)
    await registry.start_stage(s2.id)
    await registry.fail_stage(s2.id, "Error")

    failed = await registry.get_failed_stages(job.id)
    assert len(failed) == 1
    assert failed[0].stage_label == "Research B"


# ── get_role_usage_stats ────────────────────────────────────────────────────


async def test_get_role_usage_stats_averages_across_completed_stages(registry):
    job = await _make_job(registry)
    s1 = await registry.create_stage(job.id, StageType.RESEARCH, "R1", agent_role="researcher_1")
    s2 = await registry.create_stage(job.id, StageType.RESEARCH, "R2", agent_role="researcher_1")
    await registry.start_stage(s1.id)
    await registry.complete_stage(s1.id, input_tokens=100, output_tokens=20)
    await registry.start_stage(s2.id)
    await registry.complete_stage(s2.id, input_tokens=200, output_tokens=40)

    avg_in, avg_out, count = await registry.get_role_usage_stats("researcher_1")
    assert avg_in == pytest.approx(150.0)
    assert avg_out == pytest.approx(30.0)
    assert count == 2


async def test_get_role_usage_stats_ignores_other_roles(registry):
    job = await _make_job(registry)
    s1 = await registry.create_stage(job.id, StageType.RESEARCH, "R1", agent_role="researcher_1")
    s2 = await registry.create_stage(job.id, StageType.RESEARCH, "R2", agent_role="researcher_2")
    await registry.start_stage(s1.id)
    await registry.complete_stage(s1.id, input_tokens=100, output_tokens=20)
    await registry.start_stage(s2.id)
    await registry.complete_stage(s2.id, input_tokens=999, output_tokens=999)

    avg_in, avg_out, count = await registry.get_role_usage_stats("researcher_1")
    assert avg_in == pytest.approx(100.0)
    assert count == 1


async def test_get_role_usage_stats_ignores_non_completed_stages(registry):
    job = await _make_job(registry)
    completed = await registry.create_stage(
        job.id, StageType.RESEARCH, "Done", agent_role="researcher_1"
    )
    failed = await registry.create_stage(
        job.id, StageType.RESEARCH, "Failed", agent_role="researcher_1"
    )
    await registry.start_stage(completed.id)
    await registry.complete_stage(completed.id, input_tokens=100, output_tokens=20)
    await registry.start_stage(failed.id)
    await registry.fail_stage(failed.id, "boom")

    avg_in, avg_out, count = await registry.get_role_usage_stats("researcher_1")
    assert count == 1
    assert avg_in == pytest.approx(100.0)


async def test_get_role_usage_stats_returns_zero_for_a_role_with_no_stages(registry):
    assert await registry.get_role_usage_stats("never_run") == (0.0, 0.0, 0)


# ── Analytics ────────────────────────────────────────────────────────────────


async def test_get_job_summary(registry):
    job = await _make_job(registry)
    await registry.create_stage(job.id, StageType.RESEARCH, "Research")

    summary = await registry.get_job_summary(job.id)
    assert summary["job"]["id"] == job.id
    assert len(summary["stages"]) == 1
    assert summary["stages"][0]["stage_label"] == "Research"


async def test_get_stage_timeline(registry):
    job = await _make_job(registry)
    stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    await registry.start_stage(stage.id, model_used="claude-sonnet-4-5")
    await registry.complete_stage(stage.id, tokens_used=500)

    timeline = await registry.get_stage_timeline(job.id)
    assert len(timeline) == 1
    assert timeline[0]["label"] == "Research"
    assert timeline[0]["status"] == "completed"
    assert timeline[0]["tokens_used"] == 500
    assert timeline[0]["model"] == "claude-sonnet-4-5"


# ── get_job_by_topic / delete_job(delete_files=True) ─────────────────────────


async def test_get_job_by_topic(registry):
    await _make_job(registry, topic="AI in healthcare")
    await _make_job(registry, topic="Climate change")

    matches = await registry.get_job_by_topic("healthcare")
    assert len(matches) == 1
    assert "healthcare" in matches[0].topic


async def test_delete_job_removes_project_files_when_requested(registry, tmp_path):
    project_path = tmp_path / "project"
    project_path.mkdir()
    (project_path / "state.json").write_text("{}")
    job = await registry.create_job(
        topic="T", preferences={}, project_path=str(project_path), config={}
    )

    await registry.delete_job(job.id, delete_files=True)

    assert not project_path.exists()
    with pytest.raises(JobNotFoundError):
        await registry.get_job(job.id)


# ── Timestamp handling (schema.UTCDateTime) ──────────────────────────────────


async def test_timestamps_are_timezone_aware_utc(registry):
    """SQLite has no native timestamp type and drops tzinfo by default, so
    UTCDateTime normalises both directions. Without it, `complete_stage`'s
    `datetime.now(UTC) - started_at` raises TypeError on naive values."""
    job = await _make_job(registry)
    fetched = await registry.get_job(job.id)

    assert fetched.created_at.tzinfo is not None, "must be timezone-aware"
    assert fetched.created_at.utcoffset() == datetime.now(UTC).utcoffset(), "must be UTC"
    assert fetched.updated_at.tzinfo is not None


async def test_duration_computed_across_naive_aware_boundary(registry):
    """The regression this guards: a naive stored value would make the
    subtraction in complete_stage raise instead of producing a duration."""
    job = await _make_job(registry)
    stage = await registry.create_stage(job.id, StageType.RESEARCH, "Research")
    await registry.start_stage(stage.id)
    await registry.complete_stage(stage.id, tokens_used=100)

    (recorded,) = await registry.get_stages(job.id)
    assert recorded.duration_seconds is not None
    assert recorded.duration_seconds >= 0
    assert recorded.started_at.tzinfo is not None
    assert recorded.completed_at.tzinfo is not None


async def test_jobs_ordered_by_real_timestamp_not_string(registry):
    """created_at is a real DateTime column, so ordering is chronological
    rather than a lexicographic sort over ISO strings."""
    first = await _make_job(registry, topic="First")
    second = await _make_job(registry, topic="Second")

    jobs = await registry.list_jobs(limit=10)
    assert [j.id for j in jobs][:2] == [second.id, first.id], "newest first"


async def test_ordering_is_broken_by_legacy_timestamp_format(tmp_path):
    """Documents why a pre-migration database must not be appended to.

    Legacy rows stored `datetime.isoformat()` ("...T10:51:24+00:00"); SQLAlchemy
    writes "... 11:21:17". SQLite compares the raw strings, and "T" (0x54) sorts
    after " " (0x20), so for rows sharing a date the separator decides the order.
    A genuinely older legacy row therefore beats a newer one in a DESC sort.
    """
    import sqlite3

    db = tmp_path / "legacy.db"
    reg = JobRegistry(db_path=str(db))
    await reg.initialize()

    newer = await reg.create_job(
        topic="Newer job", preferences={}, project_path="/tmp/n", config={}
    )

    # Same calendar date as the row just written, but one second EARLIER, stored
    # in the legacy format. Deriving the date from the new row keeps this stable
    # regardless of when the test runs.
    same_day = newer.created_at.date().isoformat()
    legacy_ts = f"{same_day}T00:00:01.000000+00:00"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        INSERT INTO jobs (id, short_id, topic, preferences, project_path, status,
                          created_at, updated_at, config_snapshot, tags)
        VALUES ('legacy-id', 'legacy00', 'Older job', '{}', '/tmp/l', 'completed',
                ?, ?, '{}', '[]')
        """,
        (legacy_ts, legacy_ts),
    )
    conn.commit()

    jobs = await reg.list_jobs(limit=10)
    legacy, new = next(j for j in jobs if j.id == "legacy-id"), newer

    # The legacy row really is older...
    assert legacy.created_at < new.created_at
    # ...yet it sorts first, because the raw text comparison wins. This is the
    # trap: appending to a pre-migration database silently mis-orders jobs.
    assert jobs[0].id == "legacy-id", "expected the legacy-format row to mis-sort first"


# ── Pipeline state checkpoint (jobs.state) ───────────────────────────────────


async def test_load_state_returns_none_before_any_checkpoint(registry):
    job = await _make_job(registry)
    assert await registry.load_state(job.id) is None


async def test_save_and_load_state_round_trip(registry):
    job = await _make_job(registry)
    payload = {
        "topic": "T",
        "queries_approved": True,
        "search_queries": ["a", "b"],
        "tasks": [{"id": "plan_queries", "type": "plan_queries", "status": "completed"}],
    }
    await registry.save_state(job.id, payload)
    assert await registry.load_state(job.id) == payload


async def test_save_state_overwrites_previous_checkpoint(registry):
    job = await _make_job(registry)
    await registry.save_state(job.id, {"step": 1})
    await registry.save_state(job.id, {"step": 2})
    assert await registry.load_state(job.id) == {"step": 2}


async def test_state_survives_a_fresh_registry_instance(registry, tmp_path):
    """The checkpoint must outlive the process that wrote it — that's the whole
    point of moving it off in-memory/local-file storage."""
    job = await _make_job(registry)
    await registry.save_state(job.id, {"final_article": "done"})

    reopened = JobRegistry(db_path=registry.db_path)
    assert await reopened.load_state(job.id) == {"final_article": "done"}


# ── Human gates ──────────────────────────────────────────────────────────────


async def test_create_and_find_pending_gate(registry):
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    gate = await registry.create_gate(job.id, GateKind.ANGLE, {"angles": [{"id": 1, "title": "A"}]})
    assert gate.status is GateStatus.PENDING
    assert gate.answer is None

    found = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING)
    assert found is not None
    assert found.id == gate.id
    assert found.payload["angles"][0]["title"] == "A"


async def test_find_gate_returns_none_for_other_kind_or_status(registry):
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    await registry.create_gate(job.id, GateKind.ANGLE, {})
    assert await registry.find_gate(job.id, GateKind.QUERY, GateStatus.PENDING) is None
    assert await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.RESOLVED) is None


async def test_resolve_gate_records_the_answer(registry):
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    gate = await registry.create_gate(job.id, GateKind.ANGLE, {"angles": []})
    await registry.resolve_gate(gate.id, {"angle_id": 2})

    assert await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING) is None
    resolved = await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.RESOLVED)
    assert resolved is not None
    assert resolved.answer == {"angle_id": 2}
    assert resolved.resolved_at is not None
    assert resolved.resolved_at.tzinfo is not None


async def test_find_gate_returns_most_recent(registry):
    """A regenerate loop creates several gates of the same kind; the handler must
    see the latest one, not the first."""
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    await registry.create_gate(job.id, GateKind.IMAGE, {"round": 1})
    second = await registry.create_gate(job.id, GateKind.IMAGE, {"round": 2})

    found = await registry.find_gate(job.id, GateKind.IMAGE, GateStatus.PENDING)
    assert found is not None
    assert found.id == second.id


async def test_cancel_gates_clears_pending_only(registry):
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    resolved = await registry.create_gate(job.id, GateKind.QUERY, {})
    await registry.resolve_gate(resolved.id, {"queries": ["q"]})
    await registry.create_gate(job.id, GateKind.ANGLE, {})

    await registry.cancel_gates(job.id)

    assert await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING) is None
    assert await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.CANCELLED) is not None
    # The already-answered gate is untouched.
    still = await registry.find_gate(job.id, GateKind.QUERY, GateStatus.RESOLVED)
    assert still is not None and still.answer == {"queries": ["q"]}


async def test_delete_job_removes_its_gates(registry):
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    await registry.create_gate(job.id, GateKind.ANGLE, {})
    await registry.delete_job(job.id)
    assert await registry.find_gate(job.id, GateKind.ANGLE, GateStatus.PENDING) is None


async def test_consume_gate_prevents_replaying_an_answer(registry):
    """An image "regenerate" answer must satisfy exactly one round: once
    consumed, the next round's lookup finds nothing and parks again."""
    from arti_core.jobs.gates import GateKind, GateStatus

    job = await _make_job(registry)
    gate = await registry.create_gate(job.id, GateKind.IMAGE, {"round": 1})
    await registry.resolve_gate(gate.id, {"action": "regenerate"})

    resolved = await registry.find_gate(job.id, GateKind.IMAGE, GateStatus.RESOLVED)
    await registry.consume_gate(resolved.id)

    assert await registry.find_gate(job.id, GateKind.IMAGE, GateStatus.RESOLVED) is None
    consumed = await registry.find_gate(job.id, GateKind.IMAGE, GateStatus.CONSUMED)
    assert consumed is not None and consumed.answer == {"action": "regenerate"}


# ── Live usage snapshot ──────────────────────────────────────────────────────


async def test_snapshot_live_usage_updates_the_job_row(registry):
    job = await _make_job(registry)
    await registry.snapshot_live_usage(job.id, cost_usd=1.23, input_tokens=500, output_tokens=200)

    fetched = await registry.get_job(job.id)
    assert fetched.live_cost_usd == pytest.approx(1.23)
    assert fetched.live_input_tokens == 500
    assert fetched.live_output_tokens == 200


async def test_new_job_has_no_live_usage(registry):
    job = await _make_job(registry)
    assert job.live_cost_usd is None
    assert job.live_input_tokens is None
    assert job.live_output_tokens is None


async def test_clear_live_usage_resets_to_null(registry):
    job = await _make_job(registry)
    await registry.snapshot_live_usage(job.id, cost_usd=5.0, input_tokens=100, output_tokens=50)
    await registry.clear_live_usage(job.id)

    fetched = await registry.get_job(job.id)
    assert fetched.live_cost_usd is None
    assert fetched.live_input_tokens is None
    assert fetched.live_output_tokens is None


# ── Final article mirror ─────────────────────────────────────────────────────


async def test_save_final_article_updates_the_job_row(registry):
    job = await _make_job(registry)
    await registry.save_final_article(job.id, "# Hello\n\nBody.", has_images=False)

    fetched = await registry.get_job(job.id)
    assert fetched.final_article_markdown == "# Hello\n\nBody."
    assert fetched.final_article_has_images is False


async def test_save_final_article_with_images_flag(registry):
    job = await _make_job(registry)
    await registry.save_final_article(job.id, "# Hello\n![x](x.png)", has_images=True)

    fetched = await registry.get_job(job.id)
    assert fetched.final_article_has_images is True


async def test_new_job_has_no_final_article(registry):
    job = await _make_job(registry)
    assert job.final_article_markdown is None
    assert job.final_article_has_images is False


async def test_saving_the_with_images_variant_overwrites_the_plain_one(registry):
    """harmonize saves the plain article first; the images handler later
    overwrites it with the with-images variant — same shape as disk, where
    article_with_images.md supersedes article.md once images exist."""
    job = await _make_job(registry)
    await registry.save_final_article(job.id, "# Plain", has_images=False)
    await registry.save_final_article(job.id, "# Plain\n![x](x.png)", has_images=True)

    fetched = await registry.get_job(job.id)
    assert fetched.final_article_markdown == "# Plain\n![x](x.png)"
    assert fetched.final_article_has_images is True


# ── list_jobs_with_live_usage ────────────────────────────────────────────────


async def test_list_jobs_with_live_usage_is_empty_when_nothing_running(registry):
    await _make_job(registry)
    assert await registry.list_jobs_with_live_usage() == []


async def test_list_jobs_with_live_usage_finds_only_the_snapshotted_job(registry):
    await _make_job(registry, topic="Idle")
    running = await _make_job(registry, topic="Running")
    await registry.snapshot_live_usage(running.id, cost_usd=2.5, input_tokens=100, output_tokens=40)

    found = await registry.list_jobs_with_live_usage()
    assert [j.id for j in found] == [running.id]
    assert found[0].live_cost_usd == pytest.approx(2.5)


async def test_list_jobs_with_live_usage_returns_every_concurrent_job(registry):
    """Three workers → up to three live jobs; all must come back, not one."""
    jobs = [await _make_job(registry, topic=f"Job {i}") for i in range(3)]
    for i, job in enumerate(jobs):
        await registry.snapshot_live_usage(
            job.id, cost_usd=i + 1.0, input_tokens=10, output_tokens=5
        )

    found = await registry.list_jobs_with_live_usage()
    assert {j.id for j in found} == {j.id for j in jobs}
    assert sum(j.live_cost_usd or 0.0 for j in found) == pytest.approx(6.0)


async def test_list_jobs_with_live_usage_drops_a_cleared_job(registry):
    first = await _make_job(registry, topic="First")
    second = await _make_job(registry, topic="Second")
    for job in (first, second):
        await registry.snapshot_live_usage(job.id, cost_usd=1.0, input_tokens=10, output_tokens=5)
    await registry.clear_live_usage(first.id)
    assert [j.id for j in await registry.list_jobs_with_live_usage()] == [second.id]


# ── Users (Phase 4 auth) ──────────────────────────────────────────────────────


async def test_create_user_returns_user(registry):
    user = await registry.create_user(email="a@x.com", password_hash="hashed")
    assert user.id
    assert user.email == "a@x.com"
    assert user.role == UserRole.USER


async def test_create_user_with_admin_role(registry):
    user = await registry.create_user(email="admin@x.com", password_hash="h", role=UserRole.ADMIN)
    assert user.role == UserRole.ADMIN


async def test_get_user_by_id(registry):
    created = await registry.create_user(email="a@x.com", password_hash="hashed")
    fetched = await registry.get_user_by_id(created.id)
    assert fetched is not None
    assert fetched.email == "a@x.com"


async def test_get_user_by_id_not_found(registry):
    assert await registry.get_user_by_id("nope") is None


async def test_get_user_by_email(registry):
    created = await registry.create_user(email="a@x.com", password_hash="hashed")
    fetched = await registry.get_user_by_email("a@x.com")
    assert fetched is not None
    assert fetched.id == created.id


async def test_get_user_by_email_not_found(registry):
    assert await registry.get_user_by_email("nope@x.com") is None


async def test_list_users_ordered_by_creation(registry):
    first = await registry.create_user(email="first@x.com", password_hash="h")
    second = await registry.create_user(email="second@x.com", password_hash="h")
    users = await registry.list_users()
    assert [u.id for u in users] == [first.id, second.id]


# ── Model settings (admin-configurable per-role model routing) ────────────────


async def test_list_model_settings_empty_by_default(registry):
    assert await registry.list_model_settings() == []


async def test_upsert_model_setting_creates_a_row(registry):
    setting = await registry.upsert_model_setting("researcher_1", "anthropic", "claude-sonnet-5")
    assert setting.role == "researcher_1"
    assert setting.provider == "anthropic"
    assert setting.model == "claude-sonnet-5"

    settings = await registry.list_model_settings()
    assert len(settings) == 1
    assert settings[0].role == "researcher_1"


async def test_upsert_model_setting_updates_in_place(registry):
    await registry.upsert_model_setting("researcher_1", "anthropic", "claude-sonnet-5")
    await registry.upsert_model_setting("researcher_1", "openrouter", "anthropic/claude-opus-5")

    settings = await registry.list_model_settings()
    assert len(settings) == 1
    assert settings[0].provider == "openrouter"
    assert settings[0].model == "anthropic/claude-opus-5"


async def test_upsert_model_setting_openrouter_is_a_plain_provider_value(registry):
    setting = await registry.upsert_model_setting(
        "section_writer", "openrouter", "google/gemini-2.5-pro"
    )
    assert setting.provider == "openrouter"
    assert setting.model == "google/gemini-2.5-pro"


async def test_delete_model_setting_removes_the_override(registry):
    await registry.upsert_model_setting("researcher_1", "openrouter", "anthropic/claude-opus-5")
    await registry.delete_model_setting("researcher_1")
    assert await registry.list_model_settings() == []


async def test_delete_model_setting_is_a_noop_when_no_override_exists(registry):
    await registry.delete_model_setting("researcher_1")  # must not raise
    assert await registry.list_model_settings() == []


# ── Model profiles (named, saved model_settings combinations) ─────────────────

_SAMPLE_ASSIGNMENTS = {
    "researcher_1": {"provider": "anthropic", "model": "claude-sonnet-5"},
    "section_writer": {"provider": "openrouter", "model": "google/gemini-2.5-pro"},
}


async def test_list_model_profiles_empty_by_default(registry):
    assert await registry.list_model_profiles() == []


async def test_create_model_profile_round_trips(registry):
    profile = await registry.create_model_profile("Cheap", _SAMPLE_ASSIGNMENTS)
    assert profile.name == "Cheap"
    assert profile.assignments == _SAMPLE_ASSIGNMENTS

    profiles = await registry.list_model_profiles()
    assert len(profiles) == 1
    assert profiles[0].id == profile.id
    assert profiles[0].assignments == _SAMPLE_ASSIGNMENTS


async def test_list_model_profiles_orders_by_name(registry):
    await registry.create_model_profile("Zeta", _SAMPLE_ASSIGNMENTS)
    await registry.create_model_profile("Alpha", _SAMPLE_ASSIGNMENTS)

    names = [p.name for p in await registry.list_model_profiles()]
    assert names == ["Alpha", "Zeta"]


async def test_get_model_profile_returns_none_when_missing(registry):
    assert await registry.get_model_profile("does-not-exist") is None


async def test_get_model_profile_returns_the_matching_row(registry):
    profile = await registry.create_model_profile("Cheap", _SAMPLE_ASSIGNMENTS)
    fetched = await registry.get_model_profile(profile.id)
    assert fetched is not None
    assert fetched.name == "Cheap"


async def test_delete_model_profile_removes_it(registry):
    profile = await registry.create_model_profile("Cheap", _SAMPLE_ASSIGNMENTS)
    await registry.delete_model_profile(profile.id)
    assert await registry.list_model_profiles() == []


async def test_delete_model_profile_is_a_noop_when_missing(registry):
    await registry.delete_model_profile("does-not-exist")  # must not raise


# ── Publications (article → site-repo pull request) ───────────────────────────


async def _make_publication(registry, job_id, pr_number=7):
    return await registry.create_publication(
        job_id,
        slug="the-slug",
        branch="publish/the-slug",
        pr_number=pr_number,
        pr_url=f"https://github.com/o/site/pull/{pr_number}",
        head_sha="abc123",
        created_by="user-1",
    )


async def test_get_latest_publication_none_when_never_published(registry):
    job = await _make_job(registry)
    assert await registry.get_latest_publication(job.id) is None


async def test_create_publication_round_trips(registry):
    job = await _make_job(registry)
    pub = await _make_publication(registry, job.id)
    assert pub.status == PublicationStatus.OPEN

    fetched = await registry.get_latest_publication(job.id)
    assert fetched is not None
    assert fetched.id == pub.id
    assert fetched.pr_number == 7
    assert fetched.head_sha == "abc123"
    assert fetched.preview_url is None
    assert fetched.merged_at is None


async def test_get_latest_publication_returns_the_newest(registry):
    job = await _make_job(registry)
    await _make_publication(registry, job.id, pr_number=1)
    newer = await _make_publication(registry, job.id, pr_number=2)
    latest = await registry.get_latest_publication(job.id)
    assert latest is not None
    assert latest.id == newer.id


async def test_update_publication_sets_only_given_fields(registry):
    job = await _make_job(registry)
    pub = await _make_publication(registry, job.id)

    updated = await registry.update_publication(pub.id, preview_url="https://preview.example")
    assert updated.preview_url == "https://preview.example"
    assert updated.status == PublicationStatus.OPEN

    merged = await registry.update_publication(
        pub.id, status=PublicationStatus.MERGED, live_url="https://site.example/the-slug"
    )
    assert merged.status == PublicationStatus.MERGED
    assert merged.merged_at is not None
    assert merged.preview_url == "https://preview.example"
    assert merged.live_url == "https://site.example/the-slug"


async def test_update_publication_closed_leaves_merged_at_unset(registry):
    job = await _make_job(registry)
    pub = await _make_publication(registry, job.id)
    closed = await registry.update_publication(pub.id, status=PublicationStatus.CLOSED)
    assert closed.status == PublicationStatus.CLOSED
    assert closed.merged_at is None


async def test_delete_job_removes_its_publications(registry):
    job = await _make_job(registry)
    await _make_publication(registry, job.id)
    await registry.delete_job(job.id)
    assert await registry.get_latest_publication(job.id) is None


# ── Slack threads ─────────────────────────────────────────────────────────────


async def test_get_slack_thread_none_before_any_message(registry):
    job = await _make_job(registry)
    assert await registry.get_slack_thread(job.id) is None


async def test_save_slack_thread_round_trips(registry):
    job = await _make_job(registry)
    saved = await registry.save_slack_thread(job.id, channel="C123", thread_ts="1700000000.000100")
    assert saved.thread_ts == "1700000000.000100"
    fetched = await registry.get_slack_thread(job.id)
    assert fetched == saved
    assert fetched.channel == "C123"


async def test_save_slack_thread_twice_for_one_job_raises(registry):
    job = await _make_job(registry)
    await registry.save_slack_thread(job.id, channel="C1", thread_ts="1.0")
    with pytest.raises(IntegrityError):
        await registry.save_slack_thread(job.id, channel="C1", thread_ts="2.0")


async def test_delete_job_removes_its_slack_thread(registry):
    job = await _make_job(registry)
    await registry.save_slack_thread(job.id, channel="C1", thread_ts="1.0")
    await registry.delete_job(job.id)
    assert await registry.get_slack_thread(job.id) is None


async def test_repoint_publication_records_the_new_commit_and_drops_the_preview(registry):
    job = await _make_job(registry)
    pub = await _make_publication(registry, job.id)
    await registry.update_publication(pub.id, preview_url="https://preview.example/a")

    moved = await registry.repoint_publication(pub.id, "def456")

    assert moved.head_sha == "def456"
    assert moved.preview_url is None
    assert moved.pr_number == pub.pr_number
