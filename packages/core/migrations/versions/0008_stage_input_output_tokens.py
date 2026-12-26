"""Add stages.input_tokens/output_tokens

Split of the existing tokens_used, populated automatically by
StageTracker.track() from the provider's last-call usage whenever
agent_role/model_used are known (see arti_core/jobs/stage_tracker.py). Lets cost
estimates price input/output tokens separately instead of one blended rate,
and — combined with the already-real agent_role/model_used columns — makes
"how much has this role actually cost historically" a real per-role query
for the first time (arti_core/jobs/registry.py's new get_role_usage_stats).

Revision ID: 0008
Revises: 0007
Create Date: 2026-08-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("stages") as batch_op:
        batch_op.add_column(sa.Column("input_tokens", sa.Integer(), server_default="0"))
        batch_op.add_column(sa.Column("output_tokens", sa.Integer(), server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("stages") as batch_op:
        batch_op.drop_column("output_tokens")
        batch_op.drop_column("input_tokens")
