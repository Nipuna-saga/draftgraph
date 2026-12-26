"""Add jobs.live_cost_usd/live_input_tokens/live_output_tokens

Snapshotted by whichever worker is running a job on every checkpoint, so the
API process (which does not share memory with the worker process once the
queue-backed worker tier lands) can still report progress on an in-flight
job. NULL when nothing is running. See arti_core/jobs/schema.py.

Revision ID: 0004
Revises: 0003
Create Date: 2026-08-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("live_cost_usd", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("live_input_tokens", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("live_output_tokens", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("live_output_tokens")
        batch_op.drop_column("live_input_tokens")
        batch_op.drop_column("live_cost_usd")
