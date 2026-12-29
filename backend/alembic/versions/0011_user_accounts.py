"""users can log in: role constraint, failed-login counter, lock and disable

Revision ID: 0011_user_accounts
Revises: 0010_model_call_time
Create Date: 2026-12-28

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0011_user_accounts"
down_revision: str | None = "0010_model_call_time"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("failed_logins", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True))
    # Rows from before roles were constrained (the demo wrote "submitter") become `user`,
    # the least privileged role. Downward only: this never widens what anyone may do.
    op.execute("UPDATE users SET role = 'user' WHERE role NOT IN ('user', 'worker', 'admin')")
    op.create_check_constraint("ck_users_role", "users", "role IN ('user', 'worker', 'admin')")


def downgrade() -> None:
    op.drop_constraint("ck_users_role", "users", type_="check")
    op.drop_column("users", "disabled_at")
    op.drop_column("users", "locked_until")
    op.drop_column("users", "failed_logins")
