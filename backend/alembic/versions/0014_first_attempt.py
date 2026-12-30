"""what the attempt an escalation replaced was worth

Revision ID: 0014_first_attempt
Revises: 0013_eval_runs
Create Date: 2026-12-30

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0014_first_attempt"
down_revision: str | None = "0013_eval_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    "first_hidden_passed",
    "first_gating_green",
    "first_verdict_passed",
    "first_self_verdict_passed",
)


def upgrade() -> None:
    # Nullable with no default: the rounds kept so far did not measure it, and `false` would say
    # they did.
    for name in COLUMNS:
        op.add_column("eval_results", sa.Column(name, sa.Boolean(), nullable=True))


def downgrade() -> None:
    for name in COLUMNS:
        op.drop_column("eval_results", name)
