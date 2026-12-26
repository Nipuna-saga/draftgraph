"""Add the users table and jobs.owner_id (Phase 4 auth)

Invite-only accounts, created through an admin UI rather than self-serve
signup — see docs/productionization_plan.md §7/§11. `jobs.owner_id` is
nullable so jobs that predate this migration, and jobs created by the CLI
(which has no notion of a logged-in user), keep working unchanged.

Revision ID: 0006
Revises: 0005
Create Date: 2026-08-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from arti_core.jobs.schema import UTCDateTime

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), server_default="user", nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_users_email", "users", ["email"], unique=True)

    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("owner_id", sa.Text(), nullable=True))
        batch_op.create_foreign_key("fk_jobs_owner_id_users", "users", ["owner_id"], ["id"])
    op.create_index("idx_jobs_owner_id", "jobs", ["owner_id"])


def downgrade() -> None:
    op.drop_index("idx_jobs_owner_id", table_name="jobs")
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_constraint("fk_jobs_owner_id_users", type_="foreignkey")
        batch_op.drop_column("owner_id")

    op.drop_index("idx_users_email", table_name="users")
    op.drop_table("users")
