from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel


class JobStatus(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    PAUSED = "paused"  # user manually paused
    AWAITING_INPUT = "awaiting_input"  # waiting for human approval
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class StageType(str, Enum):
    QUERY_PLANNING = "query_planning"
    QUERY_REVIEW = "query_review"  # human gate: add/remove queries
    RESEARCH = "research"
    RESEARCH_MERGE = "research_merge"
    PLANNING = "planning"
    HUMAN_APPROVAL = "human_approval"
    WRITING = "writing"
    SEO = "seo"
    REVIEW = "review"
    REVISION = "revision"  # tracks each revision loop separately
    HARMONIZE = "harmonize"
    IMAGE_PLANNING = "image_planning"
    IMAGE_GENERATION = "image_generation"
    EXPORT = "export"


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"  # e.g. no revision needed
    RETRYING = "retrying"


class PublicationStatus(str, Enum):
    OPEN = "open"  # PR open — the article is only on its Vercel preview
    MERGED = "merged"  # PR merged — the article is live on the site
    CLOSED = "closed"  # PR closed without merging — abandoned, can publish again


class UserRole(str, Enum):
    ADMIN = "admin"
    USER = "user"


class User(BaseModel):
    id: str  # full UUID
    email: str
    password_hash: str
    role: UserRole = UserRole.USER
    created_at: datetime


class Job(BaseModel):
    id: str  # full UUID
    short_id: str  # first 8 hex chars for CLI display
    topic: str
    preferences: dict
    project_path: str
    status: JobStatus = JobStatus.CREATED
    current_stage: StageType | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    error: str | None = None
    config_snapshot: dict = {}  # frozen copy of config used for this run
    tags: list[str] = []

    # Who created this job. NULL for jobs created before auth landed (Phase 4)
    # or via the CLI, which has no notion of a logged-in user.
    owner_id: str | None = None

    # procrastinate's own bigint job id for the current/most recent session
    # (Postgres deployments only) — see schema.py's jobs_table comment.
    queue_job_id: int | None = None

    # Summary stats (updated as pipeline progresses)
    total_tokens_used: int = 0
    total_api_calls: int = 0
    revision_count: int = 0
    final_score: float | None = None

    # Snapshotted by whichever worker is currently running this job; NULL
    # otherwise. See schema.py's jobs_table comment on live_cost_usd.
    live_cost_usd: float | None = None
    live_input_tokens: int | None = None
    live_output_tokens: int | None = None

    # The finished article's markdown, mirrored from final/article*.md so a web
    # tier reading this row never needs filesystem access to render it. NULL
    # until export/harmonize writes it. See schema.py's jobs_table comment.
    final_article_markdown: str | None = None
    final_article_has_images: bool = False


class StageRecord(BaseModel):
    id: str  # UUID
    job_id: str  # FK to Job
    stage_type: StageType
    stage_label: str  # human-readable, e.g. "Revision Round 2"
    status: StageStatus = StageStatus.PENDING
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = None
    attempt_number: int = 1
    agent_role: str | None = None
    model_used: str | None = None
    tokens_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    input_hash: str | None = None  # hash of input for cache detection
    output_path: str | None = None
    error: str | None = None
    metadata: dict = {}
    created_at: datetime | None = None


class ModelSetting(BaseModel):
    """Admin override of which provider/model a pipeline role uses, in place
    of config/default.yaml's static default. "openrouter" is a normal
    provider value here, not a separate dimension — see schema.py's
    model_settings_table comment."""

    role: str
    provider: str
    model: str
    updated_at: datetime


class ModelProfile(BaseModel):
    """A saved, named snapshot of every role's provider/model assignment —
    lets an admin switch the whole deployment between combinations (e.g.
    "cheap", "highest quality") in one action instead of editing each role's
    model_settings row individually. See schema.py's model_profiles_table."""

    id: str
    name: str
    assignments: dict[str, dict[str, str]]  # {role: {"provider": ..., "model": ...}}
    created_at: datetime
    updated_at: datetime


class Publication(BaseModel):
    """One attempt to publish a job's article to the site: a pull request
    against the site repo. Preview and go-live both hang off it — Vercel
    builds a preview deployment for the PR's branch, and merging the PR is
    what puts the article live. See schema.py's publications_table."""

    id: str
    job_id: str
    slug: str
    branch: str
    pr_number: int
    pr_url: str
    head_sha: str
    status: PublicationStatus = PublicationStatus.OPEN
    preview_url: str | None = None
    live_url: str | None = None
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime
    merged_at: datetime | None = None


class SlackThread(BaseModel):
    """The Slack thread a job's notifications go to. See schema.py's
    slack_threads_table."""

    job_id: str
    channel: str
    thread_ts: str
