"""Request/response bodies for routes_approvals.py.

Kept out of api/schemas.py on purpose: that module belongs to routes_tasks.py's track this
wave. Same conventions as api/schemas.py: Pydantic v2, `extra="forbid"` on every request body
(briefing §10, validation at the API's trust boundary).
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ApprovalOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    tool: str
    # Already redacted (core/events.py::redact_args, same as tool_calls.args_safe): a
    # reviewer's dashboard never has to be a trust boundary of its own.
    args_safe: dict[str, Any]
    matched_rules: list[str]
    reason: str
    status: str
    requested_at: datetime


class DiffPreview(BaseModel):
    """The `diff` evidence of a publication, bounded for a list that is polled."""

    patch: str
    truncated: bool
    files_changed: int
    additions: int
    deletions: int


class ApprovalDetailOut(ApprovalOut):
    """A row of `GET /approvals`: the approval plus what a reviewer decides on. A subclass, so
    the approve and reject responses stay exactly `ApprovalOut`."""

    # Every model call of the task up to now, not up to when the approval was requested.
    task_cost_usd: Decimal
    released_scopes: list[str]
    token_ttl_seconds: int
    # True for the control plane's own pull request (ADR-028), where rejecting cancels the
    # task. False for an agent's call, where rejecting only refuses that call (ADR-022).
    is_publication: bool
    # Null for anything that is not a pending publication with a successful diff check.
    diff: DiffPreview | None
    decided_at: datetime | None
    decided_by_email: str | None
    note: str | None


class ApprovalDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Required for a reject (core/approvals.py::decide_approval enforces the non-empty
    # check), optional for an approve. Bounded for the same reason TaskCreate.spec is: every
    # audit entry and event this produces carries it verbatim, and on a reject so does the
    # tool_result the model reads next. 2,000 matches events._MAX_ARG_CHARS.
    note: str | None = Field(default=None, max_length=2_000)
