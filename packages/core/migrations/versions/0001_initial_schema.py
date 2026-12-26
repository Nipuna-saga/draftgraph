"""Initial schema: jobs and stages

Matches what `JobRegistry.initialize()` creates, so a fresh database reaches the
same state either way.

Timestamps use the UTCDateTime decorator from the schema module so SQLite and
Postgres agree on timezone handling. Databases written before this revision
stored timestamps in a different string format; they still read correctly, but
appending new rows to one breaks `ORDER BY created_at` on SQLite — see the note
in arti_core/jobs/schema.py. Start those fresh rather than stamping and continuing.

Revision ID: 0001
Revises:
Create Date: 2026-08-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from arti_core.jobs.schema import UTCDateTime

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("short_id", sa.Text(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("preferences", sa.JSON(), nullable=False),
        sa.Column("project_path", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="created", nullable=False),
        sa.Column("current_stage", sa.Text(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("config_snapshot", sa.JSON(), nullable=False),
        sa.Column("tags", sa.JSON(), server_default="[]", nullable=True),
        sa.Column("total_tokens_used", sa.Integer(), server_default="0", nullable=True),
        sa.Column("total_api_calls", sa.Integer(), server_default="0", nullable=True),
        sa.Column("revision_count", sa.Integer(), server_default="0", nullable=True),
        sa.Column("final_score", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_jobs_status", "jobs", ["status"])
    op.create_index("idx_jobs_topic", "jobs", ["topic"])

    op.create_table(
        "stages",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("stage_type", sa.Text(), nullable=False),
        sa.Column("stage_label", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=True),
        sa.Column("completed_at", UTCDateTime(), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=True),
        sa.Column("agent_role", sa.Text(), nullable=True),
        sa.Column("model_used", sa.Text(), nullable=True),
        sa.Column("tokens_used", sa.Integer(), server_default="0", nullable=True),
        sa.Column("input_hash", sa.Text(), nullable=True),
        sa.Column("output_path", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("metadata", sa.JSON(), server_default="{}", nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_stages_job_id", "stages", ["job_id"])
    op.create_index("idx_stages_type", "stages", ["stage_type"])


def downgrade() -> None:
    op.drop_index("idx_stages_type", table_name="stages")
    op.drop_index("idx_stages_job_id", table_name="stages")
    op.drop_table("stages")
    op.drop_index("idx_jobs_topic", table_name="jobs")
    op.drop_index("idx_jobs_status", table_name="jobs")
    op.drop_table("jobs")
