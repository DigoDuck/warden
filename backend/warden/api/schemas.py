"""Request/response bodies. Pydantic v2, `extra="forbid"` on every request body: this is
the trust boundary the briefing calls out for `api` (§10, "validação de entrada").
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from warden.providers.router import RoutingStrategy


class BudgetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_iterations: int | None = Field(default=None, gt=0, le=1000)
    # allow_inf_nan=False: Python's json parser accepts a bare `Infinity`, `gt=0` passes it,
    # and JSONB then refuses it at insert time as a 500 instead of a 422 here.
    max_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    # Same `allow_inf_nan=False` reasoning as `max_usd`. Bound at a day (86 400s), the same
    # ceiling ADR-020 already uses for a user token's TTL (`identity.USER_TTL_CAP_SECONDS`):
    # a caller can only ever tighten `core.worker`'s own deadline (see
    # `core/worker.py::merge_budget`), so this is a sanity bound on the request body, not the
    # thing that actually protects a run.
    max_seconds: float | None = Field(default=None, gt=0, le=86_400, allow_inf_nan=False)


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # A spec is a task description, not a place to paste a repository: bounded so one
    # request cannot make the row, and every event and audit entry that names it, unbounded.
    spec: str = Field(min_length=1, max_length=20_000)
    target_repo: str | None = Field(default=None, max_length=512)
    budget: BudgetIn | None = None
    # How the control plane picks the model (ADR-041). Absent: the configured one.
    routing_strategy: RoutingStrategy | None = None
    # A label that groups tasks to compare. It names things in reports and URLs, so no spaces.
    experiment_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


class VerdictOut(BaseModel):
    """The independent reviewer's verdict (ADR-010). Model output, not a fact: a client
    must label it as such. The control plane's own decision is `TaskOut.status`."""

    passed: bool
    findings: list[str]
    verifier: str
    # Set when the reviewer's answer was not a well-formed verdict. Then `passed` is False.
    malformed_reason: str | None
    # Which model gave it, and the provider that should have when it was a fallback (ADR-011): a
    # verdict from another model than the configured one must not look like any other.
    model: str | None
    fallback_from: str | None
    created_at: datetime


class PlanOut(BaseModel):
    """The planner's advice (ADR-031). Model output, never evidence: a client must label it as
    generated. Absent from `TaskOut` when there was no planner or its answer was malformed."""

    steps: list[str]
    likely_files: list[str]
    risks: list[str]
    tests_to_add: list[str]


class TaskOut(BaseModel):
    id: uuid.UUID
    status: str
    spec: str
    target_repo: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    cost_usd: Decimal
    iterations: int
    # What the coder said when it finished (read from the event log; no column). Model
    # output, never evidence. None until the agent finishes, and for a task that ended
    # before it did.
    summary: str | None = None
    # None until the reviewer has answered.
    verdict: VerdictOut | None = None
    # What the planner advised before the coder started (read from the event log; no column).
    # None when there is no plan on record.
    plan: PlanOut | None = None
    # The OpenTelemetry trace id (32 hex) of the whole task, set by the worker's first claim
    # (ADR-033). None when tracing was off: the UI shows no link then.
    trace_id: str | None = None
    routing_strategy: RoutingStrategy | None = None
    experiment_id: str | None = None
    # The two attempts of an escalation (ADR-041): the cheaper one this task follows, and the
    # stronger one that follows this task.
    escalated_from: uuid.UUID | None = None
    escalated_to: uuid.UUID | None = None


class TaskListItemOut(BaseModel):
    """The row shape for GET /tasks.

    `cost_usd` comes from one grouped query for the whole page, never one per row. `iterations`
    and the rest of `TaskOut` stay on the detail screen (`GET /tasks/{id}`).
    """

    id: uuid.UUID
    status: str
    spec: str
    target_repo: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    cost_usd: Decimal
    trace_id: str | None
    # Without it the two attempts of an escalation are two rows with the same text.
    escalated_from: uuid.UUID | None


class TaskSummaryOut(BaseModel):
    """Task counts over everything the caller may see. A status with no task is absent."""

    total: int
    by_status: dict[str, int]


class TaskListOut(BaseModel):
    tasks: list[TaskListItemOut]
    # Opaque keyset cursor (created_at, id of the last row), None once the last page
    # returned fewer rows than `limit`. See routes_tasks.py's `_encode_cursor`.
    next_cursor: str | None


class TaskEventOut(BaseModel):
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: datetime


class TaskEventPage(BaseModel):
    events: list[TaskEventOut]
    # The `after` value a follow-up request needs to get the next page; None once the last
    # page returned fewer rows than `limit`, so there is nothing left to ask for.
    next_after: int | None


class EvidenceOut(BaseModel):
    kind: str
    # Returned as `verify/runner.py` recorded it (DiffEvidence or CommandEvidence, both with
    # a `status`). Kept as a plain dict here so a new kind does not need an API change.
    payload: dict[str, Any]
    created_at: datetime


class EvidenceListOut(BaseModel):
    evidence: list[EvidenceOut]


class CostGroupOut(BaseModel):
    """The model calls of one task that share a purpose, or a model."""

    name: str
    calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    # Summed over the calls that recorded one; None when none did, never a made-up zero.
    latency_ms: int | None


class TaskCostOut(BaseModel):
    calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    by_purpose: list[CostGroupOut]
    by_model: list[CostGroupOut]


class AuditVerifyOut(BaseModel):
    ok: bool
    rows_checked: int
    broken_row_id: int | None
    reason: str | None


class AuditEntryOut(BaseModel):
    """One audit row, hashes included: a reader can see the chain link by link."""

    id: int
    ts: datetime
    actor_type: str
    actor_id: str
    action: str
    target_type: str | None
    target_id: str | None
    details: dict[str, Any]
    prev_hash: str
    hash: str


class AuditListOut(BaseModel):
    entries: list[AuditEntryOut]
    # Pass back as `before_id` for the next (older) page. None on the last page.
    next_before_id: int | None


class PolicyRuleOut(BaseModel):
    id: str
    effect: str
    reason: str
    when: dict[str, Any]
    scopes: list[str]


class PolicyOut(BaseModel):
    default: str
    # The same hash every `policy.decided` event carries, so a reader can tell whether a past
    # decision was made under the policy shown here.
    policy_hash: str
    rules: list[PolicyRuleOut]
    # What a rule's `when` may name, besides any `args.<name>`.
    known_fields: list[str]


class PolicySimulateIn(BaseModel):
    """A hypothetical call to judge. Bounded because `args.*` values are matched against the
    policy author's regexes: an unbounded string is the input half of a ReDoS."""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(min_length=1, max_length=128)
    # Taken as written: workspace-relative with `/` separators, the form the gateway hands
    # the engine after its own normalisation. This endpoint does not normalise.
    path: str | None = Field(default=None, max_length=4096)
    args: dict[
        Annotated[str, StringConstraints(max_length=128)],
        Annotated[str, StringConstraints(max_length=4096)],
    ] = Field(default_factory=dict, max_length=32)
    user_role: str = Field(min_length=1, max_length=64)
