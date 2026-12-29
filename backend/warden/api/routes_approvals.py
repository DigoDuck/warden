"""GET /approvals, POST /approvals/{id}/approve, POST /approvals/{id}/reject.

No agent logic here (briefing §10), same boundary routes_tasks.py draws: this module reads
`approvals` and calls `core.approvals.decide_approval`, and maps its exceptions to HTTP
status codes. It never decides anything itself, that stays in `core/approvals.py` and, for
which calls need a human at all, the policy engine.
"""

import uuid
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from warden.api.approval_schemas import (
    ApprovalDecisionIn,
    ApprovalDetailOut,
    ApprovalOut,
    DiffPreview,
)
from warden.api.deps import SessionDep, require_scope
from warden.core import approvals
from warden.core.loop import PER_CALL_TOKEN_TTL_SECONDS
from warden.identity import Claims
from warden.models import Approval, Evidence, ModelCall, User

router = APIRouter(prefix="/approvals", tags=["approvals"])

# The evidence row keeps up to 100,000 characters (verify/runner.py) and the queue is polled
# every few seconds: the preview is shorter, the task page has the rest.
MAX_DIFF_PREVIEW_CHARS = 20_000


def _out(row: Approval) -> ApprovalOut:
    return ApprovalOut(
        id=row.id,
        task_id=row.task_id,
        tool=row.tool,
        args_safe=row.args_safe,
        matched_rules=row.matched_rules,
        reason=row.reason,
        status=row.status,
        requested_at=row.requested_at,
    )


def _is_publication(row: Approval) -> bool:
    # The id `core/loop.py::_publish` gives its own call (ADR-028). The agent has no
    # `github.open_pr` tool, so no call of the model's can be waiting under this pair.
    return row.tool == "github.open_pr" and row.tool_call_id == f"publish-{row.task_id}"


def _preview(payload: dict[str, Any]) -> DiffPreview | None:
    if payload.get("status") != "ok":
        return None
    patch = str(payload.get("patch", ""))
    return DiffPreview(
        patch=patch[:MAX_DIFF_PREVIEW_CHARS],
        truncated=bool(payload.get("patch_truncated")) or len(patch) > MAX_DIFF_PREVIEW_CHARS,
        files_changed=payload.get("files_changed", 0),
        additions=payload.get("additions", 0),
        deletions=payload.get("deletions", 0),
    )


@router.get("", response_model=list[ApprovalDetailOut])
async def list_approvals(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("approvals:read"))],
    status: Annotated[Literal["pending", "approved", "rejected"], Query()] = "pending",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ApprovalDetailOut]:
    query = (
        select(Approval, User.email)
        .outerjoin(User, User.id == Approval.decided_by)
        .where(Approval.status == status)
    )
    if status == "pending":
        # Never cut: the sidebar counts this list, and it is at most one row per task.
        query = query.order_by(Approval.requested_at)
    else:
        query = query.order_by(Approval.decided_at.desc(), Approval.id).limit(limit)
    rows = (await session.execute(query)).all()

    # One grouped query each for the whole list, never one per row.
    cost_rows = await session.execute(
        select(ModelCall.task_id, func.sum(ModelCall.cost_usd))
        .where(ModelCall.task_id.in_([row.task_id for row, _ in rows]))
        .group_by(ModelCall.task_id)
    )
    costs: dict[uuid.UUID, Decimal] = {task_id: cost for task_id, cost in cost_rows}
    publishing = [row.task_id for row, _ in rows if status == "pending" and _is_publication(row)]
    # The very evidence `_publish` compares the workspace against before it sends anything.
    diffs = {
        evidence.task_id: _preview(evidence.payload)
        for evidence in await session.scalars(
            select(Evidence).where(Evidence.kind == "diff", Evidence.task_id.in_(publishing))
        )
    }

    return [
        ApprovalDetailOut(
            **_out(row).model_dump(),
            task_cost_usd=costs.get(row.task_id, Decimal(0)),
            # What `core/loop.py` mints once approved, its `tool:<name>` fallback included.
            # The policy is evaluated again at that moment, so this is the decision as asked.
            released_scopes=row.scopes or [f"tool:{row.tool}"],
            token_ttl_seconds=PER_CALL_TOKEN_TTL_SECONDS,
            is_publication=_is_publication(row),
            diff=diffs.get(row.task_id) if _is_publication(row) else None,
            decided_at=row.decided_at,
            decided_by_email=email,
            note=row.note,
        )
        for row, email in rows
    ]


def _user_id_of(claims: Claims) -> uuid.UUID:
    # Same contract and same defensive shape as routes_tasks.py's own helper: subjects this
    # narrow always parse for a real user token, so a failure here means a bug upstream, not
    # a client mistake (401, not 500).
    try:
        return uuid.UUID(claims.sub.split(":", 1)[1])
    except (IndexError, ValueError) as exc:
        raise HTTPException(401, "token subject is not a user id") from exc


async def _decide(
    session: AsyncSession,
    approval_id: uuid.UUID,
    claims: Claims,
    body: ApprovalDecisionIn,
    *,
    approve: bool,
) -> ApprovalOut:
    user_id = _user_id_of(claims)
    try:
        row = await approvals.decide_approval(
            session, approval_id, approve=approve, user_id=user_id, note=body.note
        )
    except approvals.ApprovalNotFound as exc:
        raise HTTPException(404, "approval not found") from exc
    except approvals.ApprovalAlreadyDecided as exc:
        raise HTTPException(409, "approval already decided") from exc
    except ValueError as exc:
        # decide_approval's own guard: rejecting without a non-empty note.
        raise HTTPException(422, str(exc)) from exc
    await session.commit()
    return _out(row)


@router.post("/{approval_id}/approve", response_model=ApprovalOut)
async def approve(
    approval_id: uuid.UUID,
    body: ApprovalDecisionIn,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("approvals:decide"))],
) -> ApprovalOut:
    return await _decide(session, approval_id, claims, body, approve=True)


@router.post("/{approval_id}/reject", response_model=ApprovalOut)
async def reject(
    approval_id: uuid.UUID,
    body: ApprovalDecisionIn,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("approvals:decide"))],
) -> ApprovalOut:
    return await _decide(session, approval_id, claims, body, approve=False)
