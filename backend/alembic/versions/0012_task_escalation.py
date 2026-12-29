"""a task can be the second attempt of another, and its routing strategy is one of three

Revision ID: 0012_task_escalation
Revises: 0011_user_accounts
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012_task_escalation"
down_revision: str | None = "0011_user_accounts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("escalated_from", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_tasks_escalated_from", "tasks", "tasks", ["escalated_from"], ["id"], ondelete="SET NULL"
    )
    op.create_unique_constraint("uq_tasks_escalated_from", "tasks", ["escalated_from"])
    # The column has been there since 0001 with nothing writing it, so there is no old value to
    # reconcile: a row that breaks this is one nobody can explain, and the migration should stop.
    op.create_check_constraint(
        "ck_tasks_routing_strategy",
        "tasks",
        "routing_strategy IN ('frontier_always', 'capability_based', 'cheap_first_escalate')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_tasks_routing_strategy", "tasks", type_="check")
    op.drop_constraint("uq_tasks_escalated_from", "tasks", type_="unique")
    op.drop_constraint("fk_tasks_escalated_from", "tasks", type_="foreignkey")
    op.drop_column("tasks", "escalated_from")
