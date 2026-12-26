"""SQLAlchemy Core table definitions for the job registry.

Core rather than ORM on purpose: `JobRegistry` already converts rows into the
Pydantic models in `models.py`, which are the public interface. Core keeps that
boundary and makes this a query-layer swap rather than a data-model rewrite.

Two deliberate type choices, both about behaving identically on **both**
dialects:

- **Timestamps are real `DateTime` columns**, via the `UTCDateTime` decorator
  below. An earlier iteration used `Text` to stay byte-compatible with databases
  written before this migration; that constraint was dropped, so the schema now
  uses proper timestamp types — native ordering instead of a lexicographic
  string sort, and `timestamptz` on Postgres.
- **JSON columns use the portable `JSON` type, not Postgres `JSONB`.** On SQLite
  it serialises with `json.dumps` to TEXT; on Postgres it becomes a real JSON
  column. `JSONB` would be richer but would make the schema dialect-specific.

NOTE on pre-migration SQLite databases. Older rows stored timestamps as
`datetime.now(UTC).isoformat()` output (`"2026-08-12T10:51:24.152104+00:00"`)
while SQLAlchemy writes `"2026-08-12 11:21:17.790225"`. Those legacy rows still
*read* back correctly — verified across a real 84-job database, zero mismatches.

Writing new rows into such a database is what breaks: SQLite is dynamically
typed, so `ORDER BY created_at` compares the stored strings, and `"T"` (0x54)
sorts after `" "` (0x20). A newly written row therefore sorts *below* legacy rows
from the same day, silently. `list_jobs` is ordered by `created_at DESC`, so the
newest job stops appearing first.

Conclusion: don't append to a pre-migration database — move it aside and let a
fresh one be created. A one-off backfill rewriting legacy values into
SQLAlchemy's format would also work, but there was no data worth keeping here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Dialect,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Table,
    Text,
    TypeDecorator,
)


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes that behave the same on SQLite and Postgres.

    SQLite has no native timestamp type: SQLAlchemy stores a formatted string and
    silently drops `tzinfo`, so a naive value comes back. Postgres with
    `timezone=True` returns an aware value. Left alone, that difference is a real
    bug source — `datetime.now(UTC) - stored_value` raises TypeError when the
    stored value is naive, which is exactly what `complete_stage` does to compute
    a duration.

    This normalises both directions: values are stored as UTC (naive on SQLite,
    aware on Postgres) and always returned aware in UTC.
    """

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(DateTime())
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        # Treat naive input as UTC rather than guessing a local zone.
        value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


metadata_obj = MetaData()

users_table = Table(
    "users",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("email", Text, nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("role", Text, nullable=False, server_default="user"),
    Column("created_at", UTCDateTime, nullable=False),
    Index("idx_users_email", "email", unique=True),
)

jobs_table = Table(
    "jobs",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("short_id", Text, nullable=False),
    Column("topic", Text, nullable=False),
    Column("preferences", JSON, nullable=False),
    Column("project_path", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="created"),
    Column("current_stage", Text),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    Column("completed_at", UTCDateTime),
    Column("error", Text),
    Column("config_snapshot", JSON, nullable=False),
    Column("tags", JSON, server_default="[]"),
    Column("total_tokens_used", Integer, server_default="0"),
    Column("total_api_calls", Integer, server_default="0"),
    Column("revision_count", Integer, server_default="0"),
    Column("final_score", Float),
    # The full PipelineState checkpoint. Authoritative for resume: keeping it
    # here rather than in the job folder's state.json means the web tier and the
    # worker share one copy under transactional control, instead of two
    # processes doing read-modify-write on the same file across machines.
    Column("state", JSON),
    # Spend/tokens for the session currently in flight, snapshotted by the
    # worker on every checkpoint. NULL when nothing is running. Exists because
    # the API process that serves a status request is not the worker process
    # actually running the job (a separate procrastinate worker) — there is no
    # shared in-process Orchestrator to query live counters from, so the worker
    # writes them here instead. `usage.json` remains the source of truth once
    # a session finishes; these three columns are strictly for "still going".
    Column("live_cost_usd", Float),
    Column("live_input_tokens", Integer),
    Column("live_output_tokens", Integer),
    # The finished article's markdown, mirrored here so a web tier never needs
    # filesystem access to render it — only the images stay disk/object-store
    # only, since they're too large to be worth a DB round trip for serving.
    # NULL until harmonize/export writes it.
    Column("final_article_markdown", Text),
    Column("final_article_has_images", Integer, server_default="0"),
    # Who created this job. NULL for jobs predating auth (Phase 4) and for
    # CLI-created jobs, which have no notion of a logged-in user.
    Column("owner_id", Text, ForeignKey("users.id")),
    # procrastinate's own bigint job id (Postgres deployments only) for the
    # currently in-flight or most recent session — lets "Stop" call
    # procrastinate's cancel_job_by_id_async(abort=True) on the right job.
    # NULL on SQLite (no procrastinate connector there) and before the first
    # session is deferred.
    Column("queue_job_id", Integer),
    Index("idx_jobs_status", "status"),
    Index("idx_jobs_topic", "topic"),
    Index("idx_jobs_owner_id", "owner_id"),
)

gates_table = Table(
    "gates",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("jobs.id"), nullable=False),
    # "query" | "angle" | "image"
    Column("kind", Text, nullable=False),
    # What the UI needs to render the decision (queries, angles, image prompts).
    Column("payload", JSON, nullable=False),
    # "pending" | "resolved" | "cancelled"
    Column("status", Text, nullable=False, server_default="pending"),
    # What the human submitted; NULL until resolved.
    Column("answer", JSON),
    Column("created_at", UTCDateTime, nullable=False),
    Column("resolved_at", UTCDateTime),
    Index("idx_gates_job_id", "job_id"),
    # Looking up "does this job have an unanswered gate" is the hot path, both for
    # the API rendering a prompt and for a parked handler checking on resume.
    Index("idx_gates_job_status", "job_id", "status"),
)

stages_table = Table(
    "stages",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("jobs.id"), nullable=False),
    Column("stage_type", Text, nullable=False),
    Column("stage_label", Text, nullable=False),
    Column("status", Text, nullable=False, server_default="pending"),
    Column("started_at", UTCDateTime),
    Column("completed_at", UTCDateTime),
    Column("duration_seconds", Float),
    Column("attempt_number", Integer, server_default="1"),
    Column("agent_role", Text),
    Column("model_used", Text),
    Column("tokens_used", Integer, server_default="0"),
    # Split of tokens_used, populated automatically by StageTracker.track()
    # from the provider's last-call usage whenever agent_role/model_used are
    # known — lets cost estimates price input/output separately instead of
    # combining them at one blended rate.
    Column("input_tokens", Integer, server_default="0"),
    Column("output_tokens", Integer, server_default="0"),
    Column("input_hash", Text),
    Column("output_path", Text),
    Column("error", Text),
    Column("metadata", JSON, server_default="{}"),
    Column("created_at", UTCDateTime, nullable=False),
    Index("idx_stages_job_id", "job_id"),
    Index("idx_stages_type", "stage_type"),
)

model_settings_table = Table(
    "model_settings",
    metadata_obj,
    # Agent role, e.g. "researcher_1", "section_writer" — matches config/
    # default.yaml's agents: keys. An admin-set override for this role;
    # roles with no row here fall back to the YAML default. "openrouter" is
    # a normal value here alongside anthropic/openai/google — ModelRouter
    # treats it as just another provider, not a separate axis.
    Column("role", Text, primary_key=True),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
)

model_profiles_table = Table(
    "model_profiles",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("name", Text, nullable=False, unique=True),
    # {role: {"provider": ..., "model": ...}} — a full snapshot of every
    # known role's assignment at save time (config defaults resolved in,
    # not just the roles with an active model_settings override), so
    # applying it later reproduces the exact combination regardless of
    # what config/default.yaml or model_settings look like by then.
    Column("assignments", JSON, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
)


publications_table = Table(
    "publications",
    metadata_obj,
    Column("id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("jobs.id"), nullable=False),
    Column("slug", Text, nullable=False),
    # The PR's head branch on the site repo, and the commit it points at —
    # head_sha is how the Vercel preview gets found: Vercel reports its
    # deployment against that commit through GitHub's deployments API.
    Column("branch", Text, nullable=False),
    Column("pr_number", Integer, nullable=False),
    Column("pr_url", Text, nullable=False),
    Column("head_sha", Text, nullable=False),
    # "open" | "merged" | "closed" — mirrors the PR, refreshed from GitHub
    # whenever the publication is read, since a PR can also be merged or
    # closed directly on github.com.
    Column("status", Text, nullable=False, server_default="open"),
    # NULL until Vercel's preview deployment succeeds / the PR is merged.
    Column("preview_url", Text),
    Column("live_url", Text),
    # The user who opened it. NULL only if that account is later deleted.
    Column("created_by", Text),
    Column("created_at", UTCDateTime, nullable=False),
    Column("updated_at", UTCDateTime, nullable=False),
    Column("merged_at", UTCDateTime),
    Index("idx_publications_job_id", "job_id"),
)

# The Slack thread a job's notifications go to (backend/slack.py): created by
# the first message posted about the job, replied to by every later one. One
# per job, so job_id is the key. Like publications, this belongs to the web
# app; it lives here only because there's one schema and one migration chain.
slack_threads_table = Table(
    "slack_threads",
    metadata_obj,
    Column("job_id", Text, ForeignKey("jobs.id"), primary_key=True),
    # Slack's channel id, and the root message's ts — Slack's id for it,
    # which is what a reply passes as thread_ts.
    Column("channel", Text, nullable=False),
    Column("thread_ts", Text, nullable=False),
    Column("created_at", UTCDateTime, nullable=False),
)
