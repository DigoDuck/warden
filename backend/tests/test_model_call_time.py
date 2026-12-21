"""model_calls say when and how long (migration 0010, ADR on the spend cap).

`created_at` is the database clock the rolling 24 hour spend window reads; `latency_ms` is the
provider call alone. Both are checked against real rows in a real Postgres, and the two CHECK
constraints are exercised by letting the database refuse a real INSERT/UPDATE.
"""

import asyncio
import pathlib
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fake_tools import FakeWorkspace
from tests.test_plan_loop import PLAN, _allow_all, _finish
from tests.test_verify_loop import _Checks, _verdict_step
from warden.core import events
from warden.core.loop import run_task
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, Task, User
from warden.plan.planner import PLAN_TOOL, ProviderPlanner
from warden.providers.base import Completion, Message, ToolSchema, Usage
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.fake import FakeProvider, ScriptStep
from warden.verify.reviewer import ProviderReviewer


@pytest.fixture(autouse=True)
async def _clean(session: AsyncSession) -> Any:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


async def _a_task(session: AsyncSession) -> Task:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="submitter")
    session.add(user)
    await session.flush()
    task = Task(idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="fix the bug")
    session.add(task)
    await session.flush()
    return task


def _completion() -> Completion:
    return Completion(provider="fake", model="fake-model", stop_reason="end_turn", usage=Usage())


class _SlowProvider:
    """A real sleep before every call, so the measured latency has a floor to be checked against."""

    name = "fake"

    def __init__(self, steps: Sequence[ScriptStep]) -> None:
        self._inner = FakeProvider(list(steps))

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        **kwargs: Any,
    ) -> Completion:
        await asyncio.sleep(0.05)
        return await self._inner.generate(messages, tools=tools, **kwargs)


async def test_a_model_call_is_dated_by_the_database_clock(session: AsyncSession) -> None:
    task = await _a_task(session)
    row = await events.add_model_call(session, task.id, _completion(), latency_ms=1)

    # now() is the transaction's timestamp in Postgres: the same value the column default used.
    same = await session.scalar(
        text("SELECT created_at = now() FROM model_calls WHERE id = :id"), {"id": row.id}
    )
    assert same is True


async def test_every_model_call_records_how_long_the_provider_took(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _a_task(session)
    plan_step = ScriptStep(tool_calls=[ProviderToolCall(id="p", name=PLAN_TOOL, arguments=PLAN)])
    slow = _SlowProvider([plan_step, _finish(), _verdict_step()])

    await run_task(
        session,
        task,
        slow,
        FakeWorkspace().registry(),
        _allow_all(),
        keys=keys,
        workspace=tmp_path,
        verifier=_Checks(),
        reviewer=ProviderReviewer(slow),
        planner=ProviderPlanner(slow),
    )

    calls = (await session.scalars(select(ModelCall).where(ModelCall.task_id == task.id))).all()
    assert {c.purpose for c in calls} == {"planner", "agent", "reviewer"}
    assert all(c.latency_ms is not None and c.latency_ms >= 50 for c in calls), [
        (c.purpose, c.latency_ms) for c in calls
    ]


async def test_a_negative_cost_is_refused_by_the_database(session: AsyncSession) -> None:
    task = await _a_task(session)
    row = await events.add_model_call(session, task.id, _completion(), latency_ms=1)
    await session.commit()

    with pytest.raises(IntegrityError, match="ck_model_calls_cost_usd_nonnegative"):
        await session.execute(
            text("UPDATE model_calls SET cost_usd = -0.01 WHERE id = :id"), {"id": row.id}
        )
    await session.rollback()


async def test_a_negative_latency_is_refused_by_the_database(session: AsyncSession) -> None:
    task = await _a_task(session)

    with pytest.raises(IntegrityError, match="ck_model_calls_latency_ms_nonnegative"):
        await session.execute(
            text(
                "INSERT INTO model_calls (id, task_id, provider, model, purpose, "
                "tokens_in, tokens_out, cost_usd, retries, latency_ms) "
                "VALUES (:id, :task, 'fake', 'fake-model', 'agent', 0, 0, 0, 0, -1)"
            ),
            {"id": uuid.uuid4(), "task": task.id},
        )
    await session.rollback()


async def test_a_call_answered_under_an_unpriced_name_is_recorded_at_the_requested_price(
    session: AsyncSession,
) -> None:
    task = await _a_task(session)
    completion = Completion(
        provider="anthropic",
        model="claude-opus-5-5-20261231",
        requested_model="claude-opus-5-5",
        stop_reason="end_turn",
        usage=Usage(input_tokens=1000, output_tokens=1000),
    )
    await events.add_model_call(session, task.id, completion, latency_ms=5)
    await session.commit()

    rows = (await session.scalars(select(ModelCall).where(ModelCall.task_id == task.id))).all()
    assert len(rows) == 1
    assert rows[0].model == "claude-opus-5-5-20261231"
    assert rows[0].cost_usd == Decimal("0.024000")


async def test_a_call_answered_under_an_overlong_name_keeps_its_row(
    session: AsyncSession,
) -> None:
    # The echoed name is untrusted. model_calls.model is String(128): a longer one used to make
    # the flush raise, and the row of a call that was paid for was lost.
    task = await _a_task(session)
    completion = Completion(
        provider="anthropic",
        model="m" * 300,
        requested_model="claude-opus-5-5",
        stop_reason="end_turn",
        usage=Usage(input_tokens=1000, output_tokens=1000),
    )
    await events.add_model_call(session, task.id, completion, latency_ms=5)
    await session.commit()

    rows = (await session.scalars(select(ModelCall).where(ModelCall.task_id == task.id))).all()
    assert len(rows) == 1
    assert len(rows[0].model) == 128
    assert rows[0].cost_usd == Decimal("0.024000")
