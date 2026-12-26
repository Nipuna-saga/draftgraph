"""Add jobs.state for the PipelineState checkpoint

Moves the authoritative checkpoint off the filesystem (`<project>/state.json`)
and into the database, so the web tier and worker processes share one copy under
transactional control rather than doing read-modify-write on a shared file.

`state.json` is still written alongside it as a human-readable artifact — the
publish pipeline reads `preferences` from it — but nothing reads it back as the
source of truth.

Revision ID: 0002
Revises: 0001
Create Date: 2026-08-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Batch mode so this also works on SQLite, which cannot ALTER most columns
    # in place (configured via render_as_batch in migrations/env.py).
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("state", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("state")
