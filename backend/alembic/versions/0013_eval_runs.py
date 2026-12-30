"""results of an experiment, and the coder as a second judge of its own change

Revision ID: 0013_eval_runs
Revises: 0012_task_escalation
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013_eval_runs"
down_revision: str | None = "0012_task_escalation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _money(name: str) -> sa.Column[sa.Numeric]:
    return sa.Column(name, sa.Numeric(12, 6), nullable=False)


def upgrade() -> None:
    op.create_table(
        "eval_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("experiment_id", sa.String(64), nullable=False),
        sa.Column("dataset", sa.String(64), nullable=False),
        sa.Column("strategy", sa.String(64), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("strong_model", sa.String(128), nullable=False),
        sa.Column("cheap_model", sa.String(128), nullable=True),
        sa.Column("effort", sa.String(16), nullable=False),
        sa.Column("git_sha", sa.String(40), nullable=False),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "strategy IN ('frontier_always', 'capability_based', 'cheap_first_escalate')",
            name="ck_eval_runs_strategy",
        ),
        sa.CheckConstraint(
            "effort IN ('low', 'medium', 'high', 'xhigh', 'max')", name="ck_eval_runs_effort"
        ),
    )
    op.create_index("ix_eval_runs_experiment_id", "eval_runs", ["experiment_id"])
    op.create_table(
        "eval_results",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("eval_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("item", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("hidden_passed", sa.Boolean(), nullable=False),
        sa.Column("gating_green", sa.Boolean(), nullable=False),
        sa.Column("verdict_passed", sa.Boolean(), nullable=True),
        sa.Column("self_verdict_passed", sa.Boolean(), nullable=True),
        sa.Column("escalated", sa.Boolean(), nullable=False),
        sa.Column("failure_category", sa.String(32), nullable=True),
        _money("cost_usd"),
        _money("review_cost_usd"),
        _money("self_review_cost_usd"),
        sa.Column("tokens_in", sa.Integer(), nullable=False),
        sa.Column("tokens_out", sa.Integer(), nullable=False),
        sa.Column("latency_s", sa.Float(), nullable=True),
        sa.Column("iterations", sa.Integer(), nullable=False),
        sa.Column("tool_calls", sa.Integer(), nullable=False),
        sa.CheckConstraint("state IN ('done', 'skipped', 'error')", name="ck_eval_results_state"),
        sa.UniqueConstraint("run_id", "item", name="uq_eval_results_run_item"),
    )
    op.drop_constraint("ck_verdicts_verifier", "verdicts", type_="check")
    op.create_check_constraint(
        "ck_verdicts_verifier", "verdicts", "verifier IN ('independent', 'coder_self')"
    )


def downgrade() -> None:
    # Fails if a `coder_self` verdict exists, instead of deleting it: only an experiment's own
    # scratch database ever holds one.
    op.drop_constraint("ck_verdicts_verifier", "verdicts", type_="check")
    op.create_check_constraint("ck_verdicts_verifier", "verdicts", "verifier IN ('independent')")
    op.drop_table("eval_results")
    op.drop_index("ix_eval_runs_experiment_id", table_name="eval_runs")
    op.drop_table("eval_runs")
