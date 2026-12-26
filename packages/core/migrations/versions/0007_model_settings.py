"""Add the model_settings table (admin-configurable per-role model routing)

Lets an admin override which provider/model a pipeline role (researcher_1,
section_writer, ...) uses at runtime, instead of only via config/
default.yaml + redeploy. "openrouter" is a normal provider value here, not
a separate dimension — see arti_core/models/router.py's _create_provider.

Revision ID: 0007
Revises: 0006
Create Date: 2026-08-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from arti_core.jobs.schema import UTCDateTime

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_settings",
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("role"),
    )


def downgrade() -> None:
    op.drop_table("model_settings")
