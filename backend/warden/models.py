"""Warden database schema.

Briefing principle (section 12): a task is an event log. `tasks` holds the current
snapshot, `task_events` holds everything that happened, in order, append-only.
Resume means rebuilding the messages from those events.

ponytail: every table in a single file. Ceiling: around 20 tables by week 11. One file
keeps Alembic's `target_metadata` trivial and avoids circular imports between the
relationships; split into per-package modules when the file starts to get in the way.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# The state machine from section 16 of the briefing. It lives as a CHECK in the database
# rather than as a rule in application code: this repository lets the database guarantee
# whatever the database can guarantee, so week 2's core/ cannot invent a new state
# silently.
TASK_STATUSES = (
    "QUEUED",
    "RUNNING",
    "VERIFYING",
    "WAITING_APPROVAL",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    "TIMED_OUT",
    "BUDGET_EXCEEDED",
)


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


# One column, three roles (ADR-039). `identity/roles.py` maps each to its API scopes, and
# the policy reads the same value as `user.role` (ADR-030).
USER_ROLES = ("user", "worker", "admin")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        # Constraint before code: a role outside the map would be a user no login can give
        # scopes to, and a typo in one is a privilege nobody decided on.
        CheckConstraint(
            "role IN (" + ", ".join(f"'{r}'" for r in USER_ROLES) + ")", name="ck_users_role"
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Consecutive wrong passwords, and until when login is refused because of them. In the
    # row rather than in memory: it has to hold across API processes and restarts, and there
    # is no Redis (`identity/accounts.py::authenticate`).
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Disabled, never deleted: tasks and the audit trail keep naming this user.
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


# `providers/router.py` says what each one does. NULL is a task that asked for none.
ROUTING_STRATEGIES = ("frontier_always", "capability_based", "cheap_first_escalate")
# How much a model is asked to think, from less to more.
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "routing_strategy IN (" + ", ".join(f"'{s}'" for s in ROUTING_STRATEGIES) + ")",
            name="ck_tasks_routing_strategy",
        ),
        # One second attempt per task, whatever the code does: a resumed run that got here twice
        # would otherwise pay for the strong model twice.
        UniqueConstraint("escalated_from", name="uq_tasks_escalated_from"),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in TASK_STATUSES) + ")",
            name="ck_tasks_status",
        ),
        # A QUEUED task is unclaimed by definition (nothing is running it to cooperate with
        # a marker), so `core/cancel.py::request_cancel` cancels it outright instead of
        # setting this column. The constraint keeps that invariant true in the database
        # itself, not only in whichever code path happens to be the only writer today.
        CheckConstraint(
            "status != 'QUEUED' OR cancel_requested_at IS NULL",
            name="ck_tasks_cancel_requested_only_after_claim",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    # UNIQUE is what makes enqueueing idempotent. Without it, two POST /tasks carrying
    # the same Idempotency-Key become two tasks and the agent runs twice.
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # No foreign key yet: `agent_versions` is born with the registry. The FK lands in that
    # week's migration, next to the table it references.
    agent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, default=None)
    spec: Mapped[str] = mapped_column(Text)
    target_repo: Mapped[str | None] = mapped_column(String(512), default=None)
    status: Mapped[str] = mapped_column(String(32), default="QUEUED")
    experiment_id: Mapped[str | None] = mapped_column(String(64), default=None)
    routing_strategy: Mapped[str | None] = mapped_column(String(64), default=None)
    # The task whose cheaper attempt failed verification and queued this one (ADR-041).
    escalated_from: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL", name="fk_tasks_escalated_from"), default=None
    )
    budget: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    spent: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    trace_id: Mapped[str | None] = mapped_column(String(64), default=None)
    # claimed_by plus claimed_until are the lease behind the SKIP LOCKED claim (week 2):
    # a dead worker holds the task only until the lease expires, then another can claim.
    claimed_by: Mapped[str | None] = mapped_column(String(128), default=None)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Set by `core/cancel.py::request_cancel` on a RUNNING task; the loop polls it
    # cooperatively (`core/loop.py::_check_stoppable`). NULL means no cancel is pending.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class TaskEvent(Base):
    __tablename__ = "task_events"
    # UNIQUE(task_id, seq): two workers never write the same step. Concurrency is settled
    # in the database, not with a lock in application code. This is what makes resume safe.
    __table_args__ = (UniqueConstraint("task_id", "seq", name="uq_task_events_task_seq"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ToolCall(Base):
    __tablename__ = "tool_calls"

    id: Mapped[uuid.UUID] = _pk()
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    iteration: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String(128))
    # args_safe: arguments with secrets redacted and values truncated. Raw arguments never
    # reach telemetry or the database (briefing, section 13).
    args_safe: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    args_hash: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(32))
    result_summary: Mapped[str | None] = mapped_column(Text, default=None)
    exit_code: Mapped[int | None] = mapped_column(Integer, default=None)
    duration_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)


class PolicyDecision(Base):
    """Why one tool call was allowed, refused or escalated.

    One row per decided tool call. `matched_rules` keeps every rule that matched, not just
    the deciding one, and `policy_hash` pins which version of the policy produced it: an
    audit months later has to answer "under which rules was this allowed".
    """

    __tablename__ = "policy_decisions"

    id: Mapped[uuid.UUID] = _pk()
    tool_call_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tool_calls.id", ondelete="CASCADE"), index=True
    )
    effect: Mapped[str] = mapped_column(String(32))
    matched_rules: Mapped[list[str]] = mapped_column(JSONB, default=list)
    reason: Mapped[str] = mapped_column(Text)
    policy_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Approval(Base):
    """A `REQUIRE_APPROVAL` decision the loop paused on, and how a human resolved it.

    See `core/approvals.py` and ADR-022. `tool_call_id` is the provider's own id for the
    call (`providers.base.ToolCall.id`, e.g. `"fake-0-0"`), not a foreign key into
    `tool_calls`: at request time no `tool_calls` row exists yet for a call that never ran,
    and after a reject it never will. Replay (`core/replay.py`) matches a resumed call back
    to its decision by this id, read straight off the event log, so this table itself is
    never queried mid-resume (it is pure, briefing §12).
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')",
            name="ck_approvals_status",
        ),
        # At most one open question per task. `core/loop.py::_pause_for_approval` only ever
        # creates one of these after parking the task WAITING_APPROVAL, and
        # `core/approvals.decide_approval` resolves it before the task can run again, so two
        # pending rows for the same task would mean two decisions in flight for a task only
        # one worker ever held at a time.
        Index(
            "uq_approvals_one_pending_per_task",
            "task_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        # A given call is asked about at most once, ever, whatever the outcome: replay
        # builds "which pending call was this" from the event log by id (ADR-022), so a
        # second approval row for the same call would be a second question replay cannot
        # tell apart from the first.
        UniqueConstraint("task_id", "tool_call_id", name="uq_approvals_task_tool_call"),
    )

    id: Mapped[uuid.UUID] = _pk()
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    tool_call_id: Mapped[str] = mapped_column(String(128))
    tool: Mapped[str] = mapped_column(String(128))
    # Redacted the same way as `tool_calls.args_safe` (`core/events.py::redact_args`): raw
    # arguments never reach a table a reviewer's dashboard reads from.
    args_safe: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    matched_rules: Mapped[list[str]] = mapped_column(JSONB, default=list)
    reason: Mapped[str] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), default=None
    )
    note: Mapped[str | None] = mapped_column(Text, default=None)


class ModelCall(Base):
    __tablename__ = "model_calls"
    __table_args__ = (
        # Constraint before code: the spend cap sums `cost_usd`, and one negative row would
        # make it undercount. NULL latency is legal (rows from before it was written).
        CheckConstraint("cost_usd >= 0", name="ck_model_calls_cost_usd_nonnegative"),
        CheckConstraint(
            "latency_ms IS NULL OR latency_ms >= 0", name="ck_model_calls_latency_ms_nonnegative"
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(128))
    purpose: Mapped[str] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(64), default=None)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    # Numeric, not float: cost is money and gets summed per task, per experiment and
    # published in docs/metrics.md. Accumulated floating point error there would be a lie.
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal("0"))
    latency_ms: Mapped[int | None] = mapped_column(Integer, default=None)
    retries: Mapped[int] = mapped_column(Integer, default=0)
    fallback_from: Mapped[str | None] = mapped_column(String(64), default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    # Database clock, like tasks.started_at: the spend cap's rolling 24 h window compares it
    # with the database's now(), so no worker or API clock ever enters the calculation.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class IssuedToken(Base):
    """One row per JWT this control plane has signed. See warden/identity/jwt.py and ADR-005.

    Keyed by `jti` itself rather than a separate surrogate id: the token's own identifier is
    already the row's natural key, so a second uuid column would only duplicate it. Unlike
    `audit_log`, this table has a real foreign key to `tasks`: it is bookkeeping for a token's
    own lifecycle (verify's fail-closed lookup, revocation), not an independent trail that has
    to keep making sense after the task it names is gone.
    """

    __tablename__ = "issued_tokens"

    jti: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    subject: Mapped[str] = mapped_column(String(128))
    # NULL for a user token: only an agent token is scoped to one run of one task.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True, default=None
    )
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLog(Base):
    """One append-only, hash-chained entry. See warden/audit/log.py and ADR-007.

    Independent of the other tables on purpose (briefing, section on the data model): it
    references a task or actor by id in `target_id`/`actor_id`, not by foreign key, so
    deleting or rewriting unrelated data can never cascade into the audit trail, and the
    trail keeps making sense even for actors (an approver, a revoked token) that never had
    a row of their own here.

    `prev_hash`/`hash` are fixed-width `CHAR(64)`, not `String`, because every row always
    holds exactly one lowercase hex sha256 digest: the column type says so instead of
    relying on application code to keep them that length.
    """

    __tablename__ = "audit_log"
    __table_args__ = (
        # `api/routes_tasks.py::submit_task` looks up an existing `task.submitted` row by
        # this pair on every submission (new task vs. idempotent replay), on a table that is
        # append-only (ADR-007) and only ever grows. See migration 0007 and
        # tests/test_audit.py for the covering-index proof.
        Index("ix_audit_log_target", "target_type", "target_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Generated in Python, not server_default=func.now(): the value has to be known
    # *before* the insert so it can be part of what gets hashed (see audit/log.py).
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor_type: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str | None] = mapped_column(String(32), default=None)
    target_id: Mapped[str | None] = mapped_column(String(128), default=None)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    prev_hash: Mapped[str] = mapped_column(CHAR(64))
    hash: Mapped[str] = mapped_column(CHAR(64))


# What `verify/runner.py` collects. A CHECK rather than an Enum type, same as `tasks.status`:
# `sast`, `http` and `screenshot` (briefing §13) join this list with the migration that
# first writes them, not before.
EVIDENCE_KINDS = ("diff", "lint", "types", "tests")


class Evidence(Base):
    """One deterministic check the control plane ran on a finished task (ADR-026).

    Collected by the control plane itself after the agent calls `finish`, never taken from
    the agent's own report. `UNIQUE(task_id, kind)` is what makes verification safe to
    resume: a worker that dies halfway through and a second one that picks the task up can
    never both record the same check, whatever the application code does.
    """

    __tablename__ = "evidence"
    __table_args__ = (
        CheckConstraint(
            "kind IN (" + ", ".join(f"'{k}'" for k in EVIDENCE_KINDS) + ")",
            name="ck_evidence_kind",
        ),
        UniqueConstraint("task_id", "kind", name="uq_evidence_task_kind"),
    )

    id: Mapped[uuid.UUID] = _pk()
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Who produced a verdict. Only `independent` decides anything (ADR-010). `coder_self` is the coder
# grading its own change, written by an experiment and read by nothing else (ADR-042).
VERDICT_VERIFIERS = ("independent", "coder_self")


class Verdict(Base):
    """The independent reviewer's judgement of a finished task (ADR-010).

    Model output, not a fact: the control plane records it and decides what it is worth
    (`verify.reviewer.decide`). `UNIQUE(task_id, verifier)` is the same promise
    `uq_evidence_task_kind` makes for evidence: a worker that dies after recording the verdict
    and a second one that resumes can never both write it, whatever the application does.

    `passed` is NOT NULL on purpose: a response that is not a well-formed verdict is recorded
    as `passed = false` with `malformed_reason` set, so no code path can read "no verdict" as
    "approved".
    """

    __tablename__ = "verdicts"
    __table_args__ = (
        CheckConstraint(
            "verifier IN (" + ", ".join(f"'{v}'" for v in VERDICT_VERIFIERS) + ")",
            name="ck_verdicts_verifier",
        ),
        UniqueConstraint("task_id", "verifier", name="uq_verdicts_task_verifier"),
    )

    id: Mapped[uuid.UUID] = _pk()
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    verifier: Mapped[str] = mapped_column(String(32))
    passed: Mapped[bool] = mapped_column(Boolean)
    findings: Mapped[list[str]] = mapped_column(JSONB, default=list)
    malformed_reason: Mapped[str | None] = mapped_column(Text, default=None)
    # The reviewer's own `model_calls` row (purpose "reviewer"), for cost and provenance.
    model_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("model_calls.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EvalRun(Base):
    """One arm of an experiment (ADR-042): a strategy, at an effort, over one dataset. Runs that
    share an `experiment_id` were made to be compared. No summary is stored: it is computed from
    the results, so the two cannot disagree."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint(
            "strategy IN (" + ", ".join(f"'{s}'" for s in ROUTING_STRATEGIES) + ")",
            name="ck_eval_runs_strategy",
        ),
        CheckConstraint(
            "effort IN (" + ", ".join(f"'{e}'" for e in EFFORTS) + ")", name="ck_eval_runs_effort"
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    experiment_id: Mapped[str] = mapped_column(String(64), index=True)
    dataset: Mapped[str] = mapped_column(String(64))
    strategy: Mapped[str] = mapped_column(String(64))
    # `fake` is a rehearsal: its numbers are scripted and must never be shown as measured.
    provider: Mapped[str] = mapped_column(String(32))
    strong_model: Mapped[str] = mapped_column(String(128))
    cheap_model: Mapped[str | None] = mapped_column(String(128), default=None)
    # The coder's and the planner's. The reviewer always runs at the default one.
    effort: Mapped[str] = mapped_column(String(16))
    git_sha: Mapped[str] = mapped_column(String(40))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # NULL: it died half way, so its results are not the whole dataset.
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)


class EvalResult(Base):
    """What one item gave in one run. It does not point at the task: evals run in a scratch
    database that the next run drops."""

    __tablename__ = "eval_results"
    __table_args__ = (
        CheckConstraint("state IN ('done', 'skipped', 'error')", name="ck_eval_results_state"),
        UniqueConstraint("run_id", "item", name="uq_eval_results_run_item"),
    )

    id: Mapped[uuid.UUID] = _pk()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"))
    item: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    detail: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(32), default="")
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    hidden_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    gating_green: Mapped[bool] = mapped_column(Boolean, default=False)
    verdict_passed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    self_verdict_passed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    failure_category: Mapped[str | None] = mapped_column(String(32), default=None)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    review_cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    # Not part of `cost_usd`: the experiment asked for it, the task did not.
    self_review_cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    latency_s: Mapped[float | None] = mapped_column(Float, default=None)
    iterations: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    # The attempt an escalation replaced (ADR-043). NULL without an escalation, and in the rounds
    # from before it was measured.
    first_hidden_passed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    first_gating_green: Mapped[bool | None] = mapped_column(Boolean, default=None)
    first_verdict_passed: Mapped[bool | None] = mapped_column(Boolean, default=None)
    first_self_verdict_passed: Mapped[bool | None] = mapped_column(Boolean, default=None)
