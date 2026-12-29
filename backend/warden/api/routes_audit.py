"""GET /audit: read the trail, filtered. GET /audit/verify: recompute the hash chain."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime
from sqlalchemy import select

from warden import audit
from warden.api.deps import SessionDep, require_scope
from warden.api.schemas import AuditEntryOut, AuditListOut, AuditVerifyOut
from warden.identity import Claims
from warden.models import AuditLog

router = APIRouter(prefix="/audit", tags=["audit"])


_MAX_PAGE = 500


@router.get("", response_model=AuditListOut)
async def list_audit_log(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("audit:read"))],
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor_type: Annotated[str | None, Query(max_length=32)] = None,
    actor_id: Annotated[str | None, Query(max_length=128)] = None,
    target_type: Annotated[str | None, Query(max_length=32)] = None,
    target_id: Annotated[str | None, Query(max_length=128)] = None,
    # Aware only: asyncpg silently reads a naive datetime as UTC, which would answer a
    # different window than the one the caller meant instead of refusing it.
    since: Annotated[AwareDatetime | None, Query()] = None,
    until: Annotated[AwareDatetime | None, Query()] = None,
    before_id: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(gt=0, le=_MAX_PAGE)] = 100,
) -> AuditListOut:
    """Newest first. Every filter is an exact match and they combine with AND.

    Not scoped per user, unlike GET /tasks: the trail is one chain about the whole system,
    and `audit:read` is the scope that says its holder may read all of it.

    The cursor is the row id, not a timestamp: ids are the chain's own order (`verify()`
    walks them), and append-only means a page boundary can never shift under the reader.
    """
    exact = {
        AuditLog.action: action,
        AuditLog.actor_type: actor_type,
        AuditLog.actor_id: actor_id,
        AuditLog.target_type: target_type,
        AuditLog.target_id: target_id,
    }
    conditions = [column == value for column, value in exact.items() if value is not None]
    if since is not None:
        conditions.append(AuditLog.ts >= since)
    if until is not None:
        conditions.append(AuditLog.ts <= until)
    if before_id is not None:
        conditions.append(AuditLog.id < before_id)

    rows = (
        await session.scalars(
            select(AuditLog).where(*conditions).order_by(AuditLog.id.desc()).limit(limit)
        )
    ).all()
    return AuditListOut(
        entries=[AuditEntryOut.model_validate(row, from_attributes=True) for row in rows],
        # A full page may be the last one; the next request then comes back empty. Cheaper
        # than a COUNT or a limit+1 fetch on every page.
        next_before_id=rows[-1].id if len(rows) == limit else None,
    )


@router.get("/verify", response_model=AuditVerifyOut)
async def verify_audit_log(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("audit:read"))],
) -> AuditVerifyOut:
    result = await audit.verify(session)
    return AuditVerifyOut(
        ok=result.ok,
        rows_checked=result.rows_checked,
        broken_row_id=result.broken_row_id,
        reason=result.reason,
    )
