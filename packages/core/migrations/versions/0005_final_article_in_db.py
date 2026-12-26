"""Add jobs.final_article_markdown/final_article_has_images

Mirrors the finished article's markdown into the job row, written by the
harmonize handler (plain) and the images handler (with-images variant), so a
web tier can render it from Postgres without filesystem access to the job
folder. Images themselves stay disk/object-store only — see
docs/productionization_plan.md §2b for why that's a deliberate line, not an
oversight.

Revision ID: 0005
Revises: 0004
Create Date: 2026-08-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.add_column(sa.Column("final_article_markdown", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("final_article_has_images", sa.Integer(), server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("final_article_has_images")
        batch_op.drop_column("final_article_markdown")
