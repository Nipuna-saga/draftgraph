"""Add the gates table for durable human gates

A gate is a decision the pipeline needs from a person. In CLI mode the gate
callable blocks on a terminal prompt and no row is written. In web mode the
handler records a pending gate, parks the job, and a later resume reads the
answer — see docs/productionization_plan.md §4.

Revision ID: 0003
Revises: 0002
Create Date: 2026-08-13
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from arti_core.jobs.schema import UTCDateTime

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "gates",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column("answer", sa.JSON(), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("resolved_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_gates_job_id", "gates", ["job_id"])
    # "does this job have an unanswered gate" is the hot path.
    op.create_index("idx_gates_job_status", "gates", ["job_id", "status"])


def downgrade() -> None:
    op.drop_index("idx_gates_job_status", table_name="gates")
    op.drop_index("idx_gates_job_id", table_name="gates")
    op.drop_table("gates")
