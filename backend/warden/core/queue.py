"""The task queue, which is a table.

PostgreSQL rather than Redis or a broker (ADR-002). The volume this project will ever see
fits comfortably, and one store means the queue and the event log commit in the same
transaction: a task cannot be marked running without its events, and vice versa. That
property is worth more here than throughput nobody needs.

Two mechanisms carry the whole design:

- `FOR UPDATE SKIP LOCKED` makes two workers take *different* rows instead of one waiting
  on the other. Without it the queue serialises and a second worker buys nothing.
- A lease with a heartbeat is what tells a dead worker apart from a slow one. A worker that
  dies holds its task only until the lease expires; a worker that is alive keeps extending.

`claim` is also where the global spend cap bites (`core/spend.py`): every worker passes through
it, so one check there holds back queued, re-queued and expired-lease tasks alike.
"""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from warden.core import spend
from warden.models import Task

DEFAULT_LEASE_SECONDS = 60

# A worker holds a lease on RUNNING and on VERIFYING. VERIFYING (ADR-026) is the control
# plane checking a task the agent already finished, still inside the same worker's run: it
# can crash like RUNNING, so every statement below reclaims, heartbeats and releases it
# exactly like RUNNING.

# Claims the oldest runnable task and marks it in one statement, so there is no window
# between choosing a row and owning it.
_CLAIM = text("""
    UPDATE tasks
       SET status = 'RUNNING',
           claimed_by = :worker_id,
           claimed_until = now() + make_interval(secs => :lease_seconds),
           started_at = COALESCE(started_at, now())
     WHERE id = (
           SELECT id FROM tasks
            WHERE status = 'QUEUED'
               OR (status IN ('RUNNING', 'VERIFYING') AND claimed_until < now())
            ORDER BY created_at
              FOR UPDATE SKIP LOCKED
            LIMIT 1
     )
    RETURNING id
""")

# Refuses to extend a lease the caller does not hold: a worker that was declared dead and
# whose task was reclaimed must not be able to quietly take it back.
_HEARTBEAT = text("""
    UPDATE tasks
       SET claimed_until = now() + make_interval(secs => :lease_seconds)
     WHERE id = :task_id
       AND claimed_by = :worker_id
       AND status IN ('RUNNING', 'VERIFYING')
    RETURNING id
""")

# Locks the row while checking who holds it. Taken inside the same transaction a
# per-step checkpoint (ADR-019) is about to commit, so a worker that lost its lease either
# observes the new owner's `claimed_by` and fails the check, or briefly waits behind the new
# owner's own write to that row and then observes it. There is no third outcome where it
# commits believing it still owns a task someone else has already reclaimed.
_VERIFY_HOLDER = text("SELECT claimed_by FROM tasks WHERE id = :task_id FOR UPDATE")


class LeaseLost(RuntimeError):
    """A checkpoint tried to commit after another worker had already reclaimed the task.

    Raised by callers of `verify_holder` (`core/loop.py`'s checkpoint helper): this module
    only answers whether the lease still belongs to the caller, and leaves what a lost lease
    means for a run in progress to the loop.
    """


async def enqueue(
    session: AsyncSession,
    *,
    user_id: UUID,
    spec: str,
    idempotency_key: str,
    target_repo: str | None = None,
    budget: dict[str, object] | None = None,
    routing_strategy: str | None = None,
    experiment_id: str | None = None,
    escalated_from: UUID | None = None,
) -> Task:
    """Add a task, or return the one that already exists for this key.

    Idempotency is enforced by the UNIQUE constraint, not by checking first and inserting
    after: between the check and the insert, a concurrent caller could slip in. Here the
    database decides, and `DO NOTHING` turns the loser of that race into a read.
    """
    statement = (
        insert(Task)
        .values(
            user_id=user_id,
            spec=spec,
            idempotency_key=idempotency_key,
            target_repo=target_repo,
            budget=budget or {},
            routing_strategy=routing_strategy,
            experiment_id=experiment_id,
            escalated_from=escalated_from,
            status="QUEUED",
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Task.id)
    )
    inserted = await session.scalar(statement)
    await session.flush()

    if inserted is None:
        existing = await session.scalar(select(Task).where(Task.idempotency_key == idempotency_key))
        if existing is None:  # pragma: no cover - only if the row vanished mid-flight
            raise RuntimeError(f"idempotency key {idempotency_key!r} conflicted but has no row")
        return existing

    task = await session.get(Task, inserted)
    assert task is not None
    return task


async def claim(
    session: AsyncSession,
    worker_id: str,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    daily_spend_cap_usd: Decimal | None = None,
) -> Task | None:
    """Take ownership of one runnable task, or return None if there is nothing to take.

    `daily_spend_cap_usd=None` means no cap: only the capability evals and tests pass it; the
    worker's `main` always passes Settings' value. A capped claim is refused BEFORE a row is
    chosen, so it locks nothing and changes nothing. The check is not atomic with the UPDATE
    below, on purpose: two workers reading the same total is the concurrency the ADR's
    worst-case bound already counts, and atomicity would buy nothing.
    """
    if daily_spend_cap_usd is not None and spend.cap_reached(
        await spend.spent_in_window(session), daily_spend_cap_usd
    ):
        return None
    claimed_id = await session.scalar(
        _CLAIM, {"worker_id": worker_id, "lease_seconds": lease_seconds}
    )
    await session.flush()
    if claimed_id is None:
        return None
    # expire_all so the ORM does not hand back a stale copy of a row the raw UPDATE changed.
    session.expire_all()
    return await session.get(Task, claimed_id)


async def heartbeat(
    session: AsyncSession,
    task_id: UUID,
    worker_id: str,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> bool:
    """Extend the lease. False means the task is no longer this worker's to extend."""
    extended = await session.scalar(
        _HEARTBEAT,
        {"task_id": task_id, "worker_id": worker_id, "lease_seconds": lease_seconds},
    )
    await session.flush()
    return extended is not None


async def verify_holder(session: AsyncSession, task_id: UUID, holder: str) -> bool:
    """True if `holder` is still the worker holding this task's lease.

    Used to fence a per-step commit: durability alone is not enough once a run can commit
    more than once, because a worker that lost its lease keeps running and would otherwise
    interleave events with the new owner mid-task and corrupt replay. Called with the row
    already locked by `_VERIFY_HOLDER`'s `FOR UPDATE`, so the answer is never stale by the
    time the caller's commit lands.
    """
    current: str | None = await session.scalar(_VERIFY_HOLDER, {"task_id": task_id})
    return current == holder


async def release(session: AsyncSession, task_id: UUID, worker_id: str) -> bool:
    """Hand a task back to the queue on a graceful shutdown.

    Better than letting the lease run out: the task becomes claimable immediately instead of
    waiting for a timeout that exists to detect crashes, not planned exits.
    """
    result = await session.execute(
        text("""
            UPDATE tasks
               SET status = 'QUEUED', claimed_by = NULL, claimed_until = NULL
             WHERE id = :task_id AND claimed_by = :worker_id
               AND status IN ('RUNNING', 'VERIFYING')
            RETURNING id
        """),
        {"task_id": task_id, "worker_id": worker_id},
    )
    await session.flush()
    return result.scalar() is not None


async def expire_lease_now(session: AsyncSession, task_id: UUID) -> None:
    """Force a lease to look expired. For tests that simulate a worker dying."""
    await session.execute(
        text("UPDATE tasks SET claimed_until = now() - make_interval(secs => 1) WHERE id = :id"),
        {"id": task_id},
    )
    await session.flush()
