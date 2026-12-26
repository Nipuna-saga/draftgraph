"""Add jobs.queue_job_id

Lets the "Stop" action find procrastinate's own bigint job id for a job's
current/most recent session and call cancel_job_by_id_async(abort=True) on
it (Postgres deployments only — SQLite has no procrastinate connector and
this stays NULL there).

Revision ID: 0009
Revises: 0008
Create Date: 2026-08-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("queue_job_id", sa.Integer()))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("queue_job_id")
