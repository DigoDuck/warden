"""POST /tasks, GET /tasks, GET /tasks/summary,
GET /tasks/{id}, GET /tasks/{id}/events, GET /tasks/{id}/stream,
GET /tasks/{id}/evidence, GET /tasks/{id}/cost.

No agent logic here (briefing §10): this module validates input, calls
`core.queue.enqueue`, and reads rows back. It never touches a provider, a sandbox or the
policy engine.
"""

import asyncio
import base64
import binascii
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import ColumnElement, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from warden import audit
from warden.api.deps import SessionDep, require_scope
from warden.api.schemas import (
    CostGroupOut,
    EvidenceListOut,
    EvidenceOut,
    PlanOut,
    TaskCostOut,
    TaskCreate,
    TaskEventOut,
    TaskEventPage,
    TaskListItemOut,
    TaskListOut,
    TaskOut,
    TaskSummaryOut,
    VerdictOut,
)
from warden.core import cancel, queue
from warden.core import events as core_events
from warden.core import spend as core_spend
from warden.core.events import ITERATION_STARTED, PLAN_RECORDED, VERIFY_STARTED
from warden.identity import Claims
from warden.models import (
    TASK_STATUSES,
    AuditLog,
    Evidence,
    ModelCall,
    Task,
    TaskEvent,
    Verdict,
)
from warden.providers.router import RoutingStrategy

router = APIRouter(prefix="/tasks", tags=["tasks"])

# A page any bigger risks turning "read the events" into "read the whole table" for a long
# task; 500 is generous for a UI timeline and still cheap to serialise.
_MAX_EVENTS_PAGE = 500

# Same reasoning for the task list: a page bounded well below "the whole table".
_MAX_TASKS_PAGE = 100


def _user_id_of(claims: Claims) -> uuid.UUID:
    """`identity.issue_user_token` mints subjects as exactly `user:<uuid>`. A subject that
    does not parse means a bug upstream, not a client mistake, so this is a 401 (the token
    is not usable here) rather than a 500 escaping to the caller.
    """
    try:
        return uuid.UUID(claims.sub.split(":", 1)[1])
    except (IndexError, ValueError) as exc:
        raise HTTPException(401, "token subject is not a user id") from exc


def _visible_to(task: Task, claims: Claims, user_id: uuid.UUID) -> bool:
    return task.user_id == user_id or "admin" in claims.scopes


def _visibility(claims: Claims) -> list[ColumnElement[bool]]:
    """`_visible_to` as a WHERE clause, for the queries that return many tasks."""
    return [] if "admin" in claims.scopes else [Task.user_id == _user_id_of(claims)]


async def _task_or_404(
    session: AsyncSession, task_id: uuid.UUID, claims: Claims, user_id: uuid.UUID
) -> Task:
    task = await session.get(Task, task_id)
    # Someone else's task looks exactly like no task at all: existence is information too,
    # and 403 would hand it out for free (briefing/spec: 404, not 403, unless admin).
    if task is None or not _visible_to(task, claims, user_id):
        raise HTTPException(404, "task not found")
    return task


async def _to_task_out(session: AsyncSession, task: Task) -> TaskOut:
    cost = await session.scalar(
        select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(ModelCall.task_id == task.id)
    )
    iterations = await session.scalar(
        select(func.count())
        .select_from(TaskEvent)
        .where(TaskEvent.task_id == task.id, TaskEvent.type == ITERATION_STARTED)
    )
    # The coder's own words live in the event log (`verify.started` carries them so a resumed
    # worker can finish the task), so reading them costs no new column.
    summary_payload = await session.scalar(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task.id, TaskEvent.type == VERIFY_STARTED)
        .limit(1)
    )
    summary = (summary_payload or {}).get("summary")
    # The planner's advice (ADR-031) is in the log the same way. A malformed answer is recorded
    # without a `plan`, so it reads as no plan: the UI has nothing to show for it.
    plan_payload = await session.scalar(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task.id, TaskEvent.type == PLAN_RECORDED)
        .limit(1)
    )
    plan = (plan_payload or {}).get("plan")
    verdict = await session.scalar(
        select(Verdict).where(Verdict.task_id == task.id, Verdict.verifier == "independent")
    )
    review = (
        await session.get(ModelCall, verdict.model_call_id)
        if verdict is not None and verdict.model_call_id is not None
        else None
    )
    return TaskOut(
        id=task.id,
        status=task.status,
        spec=task.spec,
        target_repo=task.target_repo,
        created_at=task.created_at,
        started_at=task.started_at,
        finished_at=task.finished_at,
        cost_usd=Decimal(cost or 0),
        iterations=iterations or 0,
        summary=str(summary) if summary is not None else None,
        plan=PlanOut.model_validate(plan) if plan else None,
        trace_id=task.trace_id,
        routing_strategy=cast(RoutingStrategy | None, task.routing_strategy),
        experiment_id=task.experiment_id,
        escalated_from=task.escalated_from,
        escalated_to=await session.scalar(select(Task.id).where(Task.escalated_from == task.id)),
        verdict=(
            VerdictOut(
                passed=verdict.passed,
                findings=list(verdict.findings),
                verifier=verdict.verifier,
                malformed_reason=verdict.malformed_reason,
                model=review.model if review is not None else None,
                fallback_from=review.fallback_from if review is not None else None,
                created_at=verdict.created_at,
            )
            if verdict is not None
            else None
        ),
    )


def _encode_cursor(created_at: datetime, task_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{task_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        created_at_raw, id_raw = raw.rsplit("|", 1)
        created_at = datetime.fromisoformat(created_at_raw)
        cursor_id = uuid.UUID(id_raw)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise HTTPException(422, "invalid cursor") from exc
    if created_at.tzinfo is None:
        # Task.created_at is DateTime(timezone=True), but asyncpg does not reject a naive
        # datetime bound against it: it silently assumes UTC instead of raising, so a forged
        # cursor would otherwise compare against the wrong instant rather than fail loudly.
        # Rejected here, at the same boundary as every other malformed cursor.
        raise HTTPException(422, "invalid cursor")
    return created_at, cursor_id


@router.get("", response_model=TaskListOut)
async def list_tasks(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
    status: Annotated[str | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(gt=0, le=_MAX_TASKS_PAGE)] = 50,
    # NUL is refused here because Postgres refuses it in any text value, which would be a 500.
    q: Annotated[str | None, Query(max_length=200, pattern=r"^[^\x00]*$")] = None,
) -> TaskListOut:
    if status is not None and status not in TASK_STATUSES:
        raise HTTPException(422, f"status must be one of {TASK_STATUSES}")

    conditions = _visibility(claims)
    if status is not None:
        conditions.append(Task.status == status)
    if q:
        # `autoescape` makes `%` and `_` in the user's text literal instead of wildcards, so
        # "100%" finds "100%" and not "100 tests".
        conditions.append(
            or_(
                Task.spec.icontains(q, autoescape=True),
                Task.target_repo.icontains(q, autoescape=True),
            )
        )
    if cursor is not None:
        cursor_created_at, cursor_id = _decode_cursor(cursor)
        # Row-value comparison: matches the (created_at DESC, id DESC) order below, so
        # "strictly after the cursor" means exactly the rows the previous page did not
        # already return, whatever ties `created_at` alone would have left ambiguous.
        conditions.append(tuple_(Task.created_at, Task.id) < (cursor_created_at, cursor_id))

    rows = (
        await session.scalars(
            select(Task)
            .where(*conditions)
            .order_by(Task.created_at.desc(), Task.id.desc())
            .limit(limit)
        )
    ).all()

    # One grouped query for the page. It is scoped by the ids selected above, which already
    # passed the visibility rule, so it cannot sum another user's calls into a row.
    costs: dict[uuid.UUID, Decimal] = dict(
        (
            await session.execute(
                select(ModelCall.task_id, func.sum(ModelCall.cost_usd))
                .where(ModelCall.task_id.in_([row.id for row in rows]))
                .group_by(ModelCall.task_id)
            )
        )
        .tuples()
        .all()
    )

    next_cursor = _encode_cursor(rows[-1].created_at, rows[-1].id) if len(rows) == limit else None
    return TaskListOut(
        tasks=[
            TaskListItemOut(
                id=row.id,
                status=row.status,
                spec=row.spec,
                target_repo=row.target_repo,
                created_at=row.created_at,
                started_at=row.started_at,
                finished_at=row.finished_at,
                cost_usd=costs.get(row.id, Decimal(0)),
                trace_id=row.trace_id,
                escalated_from=row.escalated_from,
            )
            for row in rows
        ],
        next_cursor=next_cursor,
    )


@router.post("", response_model=TaskOut, status_code=201)
async def submit_task(
    body: TaskCreate,
    request: Request,
    response: Response,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:write"))],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> TaskOut:
    user_id = _user_id_of(claims)
    budget = body.budget.model_dump(exclude_none=True) if body.budget else None

    task = await queue.enqueue(
        session,
        user_id=user_id,
        spec=body.spec,
        idempotency_key=idempotency_key,
        target_repo=body.target_repo,
        budget=budget,
        routing_strategy=body.routing_strategy,
        experiment_id=body.experiment_id,
    )

    # The unique index on `idempotency_key` is global, not per user, so enqueue() hands back
    # whoever's task already holds the key. Returning it would leak another user's task to
    # anyone who guesses or reuses their key; 409 says "pick another key" and nothing else.
    if task.user_id != user_id:
        raise HTTPException(409, "idempotency key already used")

    # core.queue.enqueue only ever returns a Task, created or pre-existing, it does not say
    # which. Telling them apart without touching that module: Postgres serialises concurrent
    # inserts on `idempotency_key`'s unique index, so a second request with the same key
    # blocks inside enqueue() above until the first request's whole transaction (this same
    # commit, audit row included) has landed or rolled back. By the time we get here, an
    # audit row for a genuine first submission already exists for every caller except the
    # one that actually created it, so a plain existence check doubles as the idempotency
    # test. See ADR-020.
    already_submitted = await session.scalar(
        select(AuditLog.id)
        .where(
            AuditLog.target_type == "task",
            AuditLog.target_id == str(task.id),
            AuditLog.action == "task.submitted",
        )
        .limit(1)
    )
    if already_submitted is None:
        # Only a NEW submission is gated: a replay of an existing key (the else branch) must
        # keep answering 200 even while capped, or a client retrying after a lost response
        # would be told its already-created task does not exist. The check sits before the
        # audit row, and the rollback undoes the enqueue above, so a refusal leaves no task
        # and no task.submitted row. `cap_reached` is the one definition of "capped" that
        # the claim and the worker log use too.
        cap: Decimal | None = request.app.state.daily_spend_cap_usd
        if cap is not None and core_spend.cap_reached(
            await core_spend.spent_in_window(session), cap
        ):
            await session.rollback()
            raise HTTPException(
                429, "spend cap for the last 24 hours reached; the task was not created"
            )
        await audit.append(
            session,
            actor_type="user",
            actor_id=str(user_id),
            action="task.submitted",
            target_type="task",
            target_id=str(task.id),
            details={"idempotency_key": idempotency_key},
        )
    else:
        response.status_code = 200

    await session.commit()
    return await _to_task_out(session, task)


# Must stay declared above "/{task_id}": routes match in order, and the other way round
# "summary" would be parsed as a task id and answered with a 422.
@router.get("/summary", response_model=TaskSummaryOut)
async def summarize_tasks(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
) -> TaskSummaryOut:
    rows = await session.execute(
        select(Task.status, func.count()).where(*_visibility(claims)).group_by(Task.status)
    )
    by_status: dict[str, int] = dict(rows.tuples().all())
    return TaskSummaryOut(total=sum(by_status.values()), by_status=by_status)


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(
    task_id: uuid.UUID,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
) -> TaskOut:
    user_id = _user_id_of(claims)
    task = await _task_or_404(session, task_id, claims, user_id)
    return await _to_task_out(session, task)


@router.post("/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(
    task_id: uuid.UUID,
    response: Response,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:write"))],
) -> TaskOut:
    """Ask a task to stop. Maps `core.cancel.request_cancel`'s outcome enum only, never a
    task status directly: which statuses lead to which outcome is `request_cancel`'s call
    (a task waiting for approval, for one, has no worker to notice a marker), and this route
    must keep working unchanged when that mapping grows.
    """
    user_id = _user_id_of(claims)
    task = await _task_or_404(session, task_id, claims, user_id)
    # Peeked before the race-safe UPDATE below, purely to decide whether *this* request is
    # the one that actually changed something. `request_cancel`'s own COALESCE makes the
    # marker itself idempotent (a second request never moves it), but it always returns
    # MARKED again for a still-running task, so without this peek every poll of an
    # already-marked task would append another audit row. A genuine concurrent double
    # request can still both read the marker as unset and both audit once each; accepted,
    # the same kind of narrow race ADR-021 already tolerates elsewhere, and cheap to
    # tighten later by having `request_cancel` report whether it just transitioned.
    already_marked = task.cancel_requested_at is not None

    outcome = await cancel.request_cancel(session, task_id)

    if outcome is cancel.CancelOutcome.NOT_FOUND:
        # _task_or_404 above already proved this row exists and is visible; reaching this
        # means it vanished between the two statements, which nothing in this codebase
        # does today. Mapped anyway because the outcome enum, not our own prior read, is
        # what this route promises to map.
        raise HTTPException(404, "task not found")
    if outcome is cancel.CancelOutcome.ALREADY_TERMINAL:
        raise HTTPException(409, "task already finished")

    if outcome is cancel.CancelOutcome.CANCELLED or not already_marked:
        await audit.append(
            session,
            actor_type="user",
            actor_id=str(user_id),
            action="task.cancel_requested",
            target_type="task",
            target_id=str(task_id),
        )

    await session.commit()
    response.status_code = 200 if outcome is cancel.CancelOutcome.CANCELLED else 202
    refreshed = await session.get(Task, task_id)
    assert refreshed is not None
    return await _to_task_out(session, refreshed)


@router.get("/{task_id}/events", response_model=TaskEventPage)
async def get_task_events(
    task_id: uuid.UUID,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(gt=0, le=_MAX_EVENTS_PAGE)] = 100,
) -> TaskEventPage:
    user_id = _user_id_of(claims)
    await _task_or_404(session, task_id, claims, user_id)

    rows = (
        await session.scalars(
            select(TaskEvent)
            .where(TaskEvent.task_id == task_id, TaskEvent.seq > after)
            .order_by(TaskEvent.seq)
            .limit(limit)
        )
    ).all()
    events = [
        TaskEventOut(seq=row.seq, type=row.type, payload=row.payload, created_at=row.created_at)
        for row in rows
    ]
    # Payloads are returned exactly as core/loop.py wrote them. `tool.requested` carries the
    # full, unredacted tool arguments (core/loop.py::_request_tools), unlike `tool_calls
    # .args_safe`. Nothing in this control plane's design puts a secret in a tool argument
    # today (the secret broker never hands one to the model, see briefing §10), so this is
    # not a live leak, but `tasks:read` is the boundary that would matter if that ever
    # changed. See ADR-020.
    next_after = events[-1].seq if len(events) == limit else None
    return TaskEventPage(events=events, next_after=next_after)


@router.get("/{task_id}/evidence", response_model=EvidenceListOut)
async def get_task_evidence(
    task_id: uuid.UUID,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
) -> EvidenceListOut:
    """What the control plane's own checks found once the agent finished (ADR-026).

    Empty for a task that has not reached verification yet, or never will (cancelled,
    timed out). At most one row per kind, which the database guarantees.
    """
    user_id = _user_id_of(claims)
    await _task_or_404(session, task_id, claims, user_id)
    rows = (
        await session.scalars(
            select(Evidence).where(Evidence.task_id == task_id).order_by(Evidence.created_at)
        )
    ).all()
    return EvidenceListOut(
        evidence=[
            EvidenceOut(kind=row.kind, payload=row.payload, created_at=row.created_at)
            for row in rows
        ]
    )


async def _cost_groups(
    session: AsyncSession, task_id: uuid.UUID, column: InstrumentedAttribute[str]
) -> list[CostGroupOut]:
    rows = await session.execute(
        select(
            column,
            func.count(),
            func.sum(ModelCall.tokens_in),
            func.sum(ModelCall.tokens_out),
            func.sum(ModelCall.cost_usd),
            func.sum(ModelCall.latency_ms),
        )
        .where(ModelCall.task_id == task_id)
        .group_by(column)
        .order_by(column)
    )
    return [
        CostGroupOut(
            name=name,
            calls=calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
            latency_ms=latency,
        )
        for name, calls, tokens_in, tokens_out, cost, latency in rows.tuples()
    ]


@router.get("/{task_id}/cost", response_model=TaskCostOut)
async def get_task_cost(
    task_id: uuid.UUID,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
) -> TaskCostOut:
    """Where a task's money went: its model calls, grouped in the database."""
    user_id = _user_id_of(claims)
    await _task_or_404(session, task_id, claims, user_id)
    by_purpose = await _cost_groups(session, task_id, ModelCall.purpose)
    by_model = await _cost_groups(session, task_id, ModelCall.model)
    # Totals come from the purpose groups (a handful), not from a third query: a call committed
    # between queries of a running task can then never make the totals disagree with that table.
    return TaskCostOut(
        calls=sum(g.calls for g in by_purpose),
        tokens_in=sum(g.tokens_in for g in by_purpose),
        tokens_out=sum(g.tokens_out for g in by_purpose),
        cost_usd=sum((g.cost_usd for g in by_purpose), Decimal(0)),
        by_purpose=by_purpose,
        by_model=by_model,
    )


# How often the stream polls the database for new events, and how often it sends a
# comment-line heartbeat when nothing new shows up. Module-level so tests can monkeypatch
# them down instead of waiting on real wall-clock seconds.
_STREAM_POLL_SECONDS = 1.0
_STREAM_HEARTBEAT_SECONDS = 15.0

# Mirrors core/worker.py::TERMINAL_STATUSES (kept local, not imported: worker.py pulls in
# the sandbox/docker/policy stack, which this API module must never depend on — briefing
# §10, "api does not have agent logic"). A task in one of these never runs again, so once
# an empty poll finds one here, the stream has nothing left to ever wait for.
_TERMINAL_TASK_STATUSES = frozenset(
    {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "BUDGET_EXCEEDED"}
)


@router.get("/{task_id}/stream")
async def stream_task_events(
    task_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
    after: Annotated[int, Query(ge=0)] = 0,
) -> StreamingResponse:
    """Server-Sent Events of `task_events` for one task, newest-appended-first is not a
    thing here: it is always in `seq` order, the same order the event log is written in.

    Visibility and the `after` param are resolved with the request's `SessionDep`, which
    is then closed by hand below. FastAPI (>= 0.118) only exits a yield dependency after the
    response has been fully sent, which for a stream is the life of the browser tab: left
    open, that session would sit "idle in transaction" holding a pool connection and an
    ACCESS SHARE lock on `tasks`. See ADR-019: no transaction may sit open for the life of a
    connection that waits on something external, and a browser holding this one open is
    exactly that.
    """
    user_id = _user_id_of(claims)
    await _task_or_404(session, task_id, claims, user_id)

    # EventSource cannot set a custom Authorization header, which is why the frontend uses
    # fetch + ReadableStream instead and can set Last-Event-ID by hand on a reconnect; ?after
    # covers the very first connection, before there is any last event id to send.
    last_event_id = request.headers.get("last-event-id")
    if last_event_id is not None:
        try:
            start_after = int(last_event_id)
        except ValueError as exc:
            raise HTTPException(422, "Last-Event-ID must be an integer") from exc
    else:
        start_after = after

    # Ends the checks' transaction and returns the connection to the pool now, not when the
    # stream ends. The dependency's own `async with` closes it again later: a no-op.
    await session.close()

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory

    async def event_source() -> AsyncIterator[str]:
        last = start_after
        last_activity = time.monotonic()
        while True:
            if await request.is_disconnected():
                return

            # A fresh, short-lived session per poll (never the request's own SessionDep):
            # it is opened, used for one SELECT and closed before the sleep below, so no
            # transaction or connection sits idle for the ~1s between polls. See ADR-019.
            # The status is only read here, inside the same short poll session, when the
            # event query comes back empty: no point spending a second round trip on a poll
            # that already found rows to send.
            status: str | None = None
            async with session_factory() as poll_session:
                rows = (
                    await poll_session.scalars(
                        select(TaskEvent)
                        .where(TaskEvent.task_id == task_id, TaskEvent.seq > last)
                        .order_by(TaskEvent.seq)
                        .limit(_MAX_EVENTS_PAGE)
                    )
                ).all()
                if not rows:
                    status = await poll_session.scalar(
                        select(Task.status).where(Task.id == task_id)
                    )

            if rows:
                for row in rows:
                    out = TaskEventOut(
                        seq=row.seq, type=row.type, payload=row.payload, created_at=row.created_at
                    )
                    yield f"id: {out.seq}\nevent: {out.type}\ndata: {out.model_dump_json()}\n\n"
                    last = out.seq
                    if row.type == core_events.TASK_FINISHED:
                        # The terminal marker: every path to a terminal status writes this
                        # event (core/loop.py::_finish, core/cancel.py::request_cancel), so
                        # seeing it is exactly "the task reached a terminal status and that
                        # was the last thing it had to say".
                        return
                last_activity = time.monotonic()
                continue

            # Nothing new, and the task is already done (or gone): a client resuming with
            # Last-Event-ID at or past task.finished's own seq never sees that event again,
            # and a task fixed up by hand can reach a terminal status without ever writing
            # it. Either way there is nothing left to ever arrive, so the stream ends here
            # instead of polling and heartbeating until the client disconnects.
            if status is None or status in _TERMINAL_TASK_STATUSES:
                return

            now = time.monotonic()
            if now - last_activity >= _STREAM_HEARTBEAT_SECONDS:
                yield ": heartbeat\n\n"
                last_activity = now
            await asyncio.sleep(_STREAM_POLL_SECONDS)

    return StreamingResponse(event_source(), media_type="text/event-stream")
