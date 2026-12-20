"""model_calls record when they happened

Revision ID: 0010_model_call_time
Revises: 0009_verdicts
Create Date: 2026-12-19

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010_model_call_time"
down_revision: str | None = "0009_verdicts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("model_calls", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("model_calls", "created_at")
