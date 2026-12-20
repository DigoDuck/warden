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
    # Added nullable first: the existing rows have no value yet, and NOT NULL needs one.
    op.add_column("model_calls", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))
    # Existing calls are dated by their task, not by the day of this migration: otherwise the
    # whole history would count as "spent in the last 24 hours" right after deploying it.
    # model_calls.task_id is NOT NULL with a foreign key, so every row matches a task and no
    # NULL is left for SET NOT NULL to trip on.
    op.execute(
        """
        UPDATE model_calls AS m
           SET created_at = COALESCE(t.started_at, t.created_at)
          FROM tasks AS t
         WHERE t.id = m.task_id
        """
    )
    op.alter_column("model_calls", "created_at", server_default=sa.text("now()"), nullable=False)
    # The spend cap's rolling window filters on this column.
    op.create_index(op.f("ix_model_calls_created_at"), "model_calls", ["created_at"])
    # Constraint before code: a negative cost would make the cap undercount.
    op.create_check_constraint(
        "ck_model_calls_cost_usd_nonnegative", "model_calls", "cost_usd >= 0"
    )
    op.create_check_constraint(
        "ck_model_calls_latency_ms_nonnegative",
        "model_calls",
        "latency_ms IS NULL OR latency_ms >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_model_calls_latency_ms_nonnegative", "model_calls", type_="check")
    op.drop_constraint("ck_model_calls_cost_usd_nonnegative", "model_calls", type_="check")
    op.drop_index(op.f("ix_model_calls_created_at"), table_name="model_calls")
    op.drop_column("model_calls", "created_at")
