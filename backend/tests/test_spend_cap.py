"""The spend cap gates the claim (plan D4 to D8).

Real rows in a real Postgres: a `ModelCall` with a real cost, then a real `UPDATE` of its
`created_at` to age it. Caps are written relative to `baseline`, the spend already in the window,
because other test files commit priced rows and leave them behind.
"""

import pathlib
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.logs_support import JsonLogs
from tests.test_worker import _allow_all
from warden.core import queue, spend
from warden.core.worker import Worker
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, Task, User
from warden.providers.fake import FakeProvider
from warden.sandbox.docker import Sandbox


@pytest.fixture(autouse=True)
async def _clean(session: AsyncSession) -> Any:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


async def _spend(
    session: AsyncSession, usd: Decimal, *, purpose: str = "agent", hours_ago: int = 0
) -> None:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="submitter")
    session.add(user)
    await session.flush()
    # SUCCEEDED, so the row that carries the spend is never itself claimable.
    task = Task(
        idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="spent", status="SUCCEEDED"
    )
    session.add(task)
    await session.flush()
    call = ModelCall(
        task_id=task.id,
        provider="fake",
        model="fake-model",
        purpose=purpose,
        cost_usd=usd,
        latency_ms=0,
    )
    session.add(call)
    await session.flush()
    if hours_ago:
        await session.execute(
            text(
                "UPDATE model_calls SET created_at = now() - make_interval(hours => :h)"
                " WHERE id = :id"
            ),
            {"h": hours_ago, "id": call.id},
        )
    await session.commit()


async def _queued(session: AsyncSession) -> Task:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="submitter")
    session.add(user)
    await session.flush()
    task = await queue.enqueue(
        session, user_id=user.id, spec="work", idempotency_key=str(uuid.uuid4())
    )
    await session.commit()
    return task


async def test_the_window_sums_every_purpose_of_the_last_24_hours(session: AsyncSession) -> None:
    baseline = await spend.spent_in_window(session)
    await _spend(session, Decimal("0.10"), purpose="agent")
    await _spend(session, Decimal("0.20"), purpose="planner")
    await _spend(session, Decimal("0.40"), purpose="reviewer")
    await _spend(session, Decimal("0.05"), hours_ago=23)
    await _spend(session, Decimal("100"), hours_ago=25)

    assert await spend.spent_in_window(session) - baseline == Decimal("0.75")


def test_reaching_the_cap_exactly_counts_as_reached() -> None:
    assert spend.cap_reached(Decimal("1"), Decimal("1"))


async def test_a_capped_claim_takes_nothing_and_changes_nothing(
    session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    task = await _queued(session)
    baseline = await spend.spent_in_window(session)
    await _spend(session, Decimal("1"))

    claimed = await queue.claim(session, "w1", daily_spend_cap_usd=baseline + 1)
    await session.commit()

    assert claimed is None
    async with session_factory() as fresh:
        again = await fresh.get(Task, task.id)
        assert again is not None
        assert again.status == "QUEUED"
        assert again.claimed_by is None
        assert again.started_at is None


async def test_an_uncapped_claim_still_works_under_the_cap(session: AsyncSession) -> None:
    task = await _queued(session)
    baseline = await spend.spent_in_window(session)

    claimed = await queue.claim(session, "w1", daily_spend_cap_usd=baseline + 1)

    assert claimed is not None
    assert claimed.id == task.id


async def test_without_a_cap_spend_is_ignored(session: AsyncSession) -> None:
    task = await _queued(session)
    await _spend(session, Decimal("1000"))

    claimed = await queue.claim(session, "w1", daily_spend_cap_usd=None)

    assert claimed is not None
    assert claimed.id == task.id


async def test_the_cap_also_holds_back_an_expired_lease(session: AsyncSession) -> None:
    await _queued(session)
    first = await queue.claim(session, "dead-worker")
    assert first is not None
    await queue.expire_lease_now(session, first.id)
    await session.commit()
    baseline = await spend.spent_in_window(session)
    await _spend(session, Decimal("1"))

    reclaimed = await queue.claim(session, "w2", daily_spend_cap_usd=baseline + 1)
    await session.commit()

    assert reclaimed is None


async def test_a_zero_cap_claims_nothing_even_with_no_spend(session: AsyncSession) -> None:
    baseline = await spend.spent_in_window(session)
    if baseline != 0:
        pytest.skip(f"the window already holds US$ {baseline} from other tests")
    await _queued(session)

    assert await queue.claim(session, "w1", daily_spend_cap_usd=Decimal("0")) is None


async def test_a_capped_worker_never_reaches_the_sandbox(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = await _queued(session)
    baseline = await spend.spent_in_window(session)
    await _spend(session, Decimal("1"))

    async def tripwire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("claimed despite the spend cap")

    monkeypatch.setattr(Sandbox, "create", tripwire)
    worker = Worker(
        session_factory,
        lambda: FakeProvider([]),
        _allow_all(),
        tmp_path,
        keys,
        daily_spend_cap_usd=baseline + 1,
    )

    assert await worker.run_once() is None

    async with session_factory() as fresh:
        again = await fresh.get(Task, task.id)
        assert again is not None
        assert again.status == "QUEUED"
        assert again.claimed_by is None


async def test_the_worker_says_once_when_it_is_capped_and_once_when_it_is_not(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    tmp_path: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    baseline = await spend.spent_in_window(session)
    await _spend(session, Decimal("1"))
    worker = Worker(
        session_factory,
        lambda: FakeProvider([]),
        _allow_all(),
        tmp_path,
        keys,
        daily_spend_cap_usd=baseline + 1,
    )

    assert await worker.run_once() is None
    assert await worker.run_once() is None
    reached = [ln for ln in json_logs.lines() if ln["event"] == "worker.spend_cap_reached"]
    count = len(reached)
    assert count == 1
    fields_ok = (
        reached[0]["level"] == "warning"
        and reached[0].get("cap_usd") == str(baseline + 1)
        and isinstance(reached[0].get("spent_usd"), str)
        and reached[0].get("worker_id") == worker.id
    )
    assert fields_ok

    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    assert await worker.run_once() is None
    transitions = [
        (line["event"], line["level"])
        for line in json_logs.lines()
        if line["event"].startswith("worker.spend_cap_")
    ]
    assert transitions == [
        ("worker.spend_cap_reached", "warning"),
        ("worker.spend_cap_cleared", "info"),
    ]
