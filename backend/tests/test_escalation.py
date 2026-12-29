"""Cheap first, then the strong model (ADR-041): what an escalation is made of and what causes one.

Through the real loop, with a scripted model and a verifier that answers whatever the test needs.
"""

import pathlib
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.anthropic_stub import AnthropicStub, StubReply, message_reply
from tests.fake_tools import FakeWorkspace
from tests.test_provider_failures import (
    _Checks,
    _claimed_task,
    _clean,  # noqa: F401  (autouse fixture: the loop commits for real)
    _finish,
    _overloaded,
    _verdict,
)
from warden.core import queue
from warden.core.events import read_events
from warden.core.loop import Budget, RunResult, run_task
from warden.core.replay import ResumeState, rebuild
from warden.core.worker import merge_budget, route_for
from warden.identity.jwt import KeyPair
from warden.models import AuditLog, Task
from warden.policy.engine import DEFAULT_POLICY_FILE, load_policy
from warden.providers.anthropic import AnthropicProvider
from warden.providers.router import ModelTiers, Route, choose_route
from warden.verify.reviewer import ProviderReviewer

TIERS = ModelTiers(strong="claude-opus-5-5", cheap="claude-haiku-5-5")


class _RedTests(_Checks):
    async def check(self, kind: str) -> dict[str, Any]:
        return {"kind": kind, "status": "failed" if kind == "tests" else "passed"}


def _rejection() -> StubReply:
    return message_reply(tool="submit_verdict", arguments={"passed": False, "findings": ["no"]})


async def _run(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    task: Task,
    replies: list[StubReply],
    *,
    strategy: str = "cheap_first_escalate",
    checks: _Checks | None = None,
    budget: Budget | None = None,
    resume: ResumeState | None = None,
) -> RunResult:
    task.routing_strategy = strategy
    task.experiment_id = "exp-1"
    await session.commit()
    provider = AnthropicProvider(AnthropicStub(replies).client(), model="claude-opus-5-5")
    return await run_task(
        session,
        task,
        provider,
        FakeWorkspace().registry(),
        load_policy(DEFAULT_POLICY_FILE),
        keys=keys,
        workspace=tmp_path,
        holder=task.claimed_by,
        budget=budget or Budget(max_usd=Decimal("1.00")),
        verifier=checks or _Checks(),
        reviewer=ProviderReviewer(provider),
        resume=resume,
        route=choose_route(strategy, task.spec, TIERS),  # type: ignore[arg-type]
    )


async def _children(session: AsyncSession, task: Task) -> list[Task]:
    rows = await session.scalars(select(Task).where(Task.escalated_from == task.id))
    return list(rows)


@pytest.mark.parametrize("why", ["the reviewer rejects", "the tests are red"])
async def test_a_cheap_attempt_that_fails_verification_queues_the_strong_one(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path, why: str
) -> None:
    task = await _claimed_task(session)
    task.budget = {"max_iterations": 4}
    replies = [_finish(), _rejection() if why == "the reviewer rejects" else _verdict()]
    checks = _RedTests() if why == "the tests are red" else None

    result = await _run(session, keys, tmp_path, task, replies, checks=checks)

    assert result.status == "FAILED"
    [child] = await _children(session, task)
    assert child.status == "QUEUED"
    assert (child.user_id, child.spec, child.target_repo) == (
        task.user_id,
        task.spec,
        task.target_repo,
    )
    assert (child.routing_strategy, child.experiment_id) == ("cheap_first_escalate", "exp-1")
    # Money is what is left of it (two calls at US$ 0.0014, billed at the strong model's price
    # here because nothing routed them); the other limits describe one attempt and start over.
    assert child.budget == {"max_iterations": 4, "max_usd": "0.997200"}
    assert merge_budget(Budget(max_usd=Decimal("1.00")), child.budget).max_usd == Decimal("0.9972")

    finished = (await read_events(session, task.id))[-1]
    assert finished.type == "task.finished"
    assert finished.payload["escalated_to"] == str(child.id)
    audited = await session.scalar(select(AuditLog).where(AuditLog.action == "task.escalated"))
    assert audited is not None and audited.target_id == str(task.id)
    assert audited.details["to"] == str(child.id)


async def test_a_worker_that_loses_the_task_while_escalating_leaves_one_attempt_not_two(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lease is really taken, from another connection, after the second attempt was inserted
    and before the first one ended. Neither may survive without the other."""
    task = await _claimed_task(session)
    real_enqueue = queue.enqueue

    async def enqueue_then_lose_the_lease(*args: Any, **kwargs: Any) -> Task:
        queued = await real_enqueue(*args, **kwargs)
        async with session_factory() as other:
            await other.execute(
                update(Task).where(Task.id == task_id).values(claimed_by="worker-b")
            )
            await other.commit()
        return queued

    task_id = task.id
    monkeypatch.setattr(queue, "enqueue", enqueue_then_lose_the_lease)
    with pytest.raises(queue.LeaseLost):
        await _run(session, keys, tmp_path, task, [_finish(), _rejection()])
    monkeypatch.undo()

    await session.refresh(task)
    assert (task.status, task.claimed_by) == ("VERIFYING", "worker-b")
    assert await _children(session, task) == []

    # The new owner has the verdict on record, so it pays for no model call: no replies to give.
    resume = rebuild(await read_events(session, task.id))
    result = await _run(session, keys, tmp_path, task, [], resume=resume)
    assert result.status == "FAILED"
    [child] = await _children(session, task)
    assert child.budget["max_usd"] == "0.997200"


async def test_the_strong_attempt_is_the_last_one(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    await _run(session, keys, tmp_path, task, [_finish(), _rejection()])
    [child] = await _children(session, task)
    route = await route_for(session, child, TIERS)
    assert route is not None
    assert (route.model, route.escalates) == ("claude-opus-5-5", False)


@pytest.mark.parametrize(
    ("strategy", "replies"),
    [
        ("cheap_first_escalate", [_finish(), _verdict()]),
        # Not the attempt's fault: the strong model would have met the same outage.
        ("cheap_first_escalate", [_overloaded()]),
        ("frontier_always", [_finish(), _rejection()]),
        ("capability_based", [_finish(), _rejection()]),
    ],
)
async def test_nothing_else_escalates(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    strategy: str,
    replies: list[StubReply],
) -> None:
    task = await _claimed_task(session)
    await _run(session, keys, tmp_path, task, replies, strategy=strategy)
    assert await _children(session, task) == []


async def test_with_the_budget_spent_there_is_no_second_attempt_and_the_reason_says_so(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    # The agent's call fits (0.0014); with the review on top (0.0028) nothing is left.
    result = await _run(
        session,
        keys,
        tmp_path,
        task,
        [_finish(), _rejection()],
        budget=Budget(max_usd=Decimal("0.0020")),
    )
    assert await _children(session, task) == []
    assert result.reason is not None and "not escalated" in result.reason


async def test_the_database_allows_one_escalation_per_task(session: AsyncSession) -> None:
    task = await _claimed_task(session)
    for _ in range(2):
        session.add(
            Task(
                user_id=task.user_id,
                spec="again",
                idempotency_key=str(uuid.uuid4()),
                escalated_from=task.id,
            )
        )
    with pytest.raises(IntegrityError, match="uq_tasks_escalated_from"):
        await session.flush()
    await session.rollback()


async def test_the_database_refuses_a_strategy_nobody_wrote(session: AsyncSession) -> None:
    task = await _claimed_task(session)
    task.routing_strategy = "cheapest_ever"
    with pytest.raises(IntegrityError, match="ck_tasks_routing_strategy"):
        await session.flush()
    await session.rollback()


# --- the route is decided once ---------------------------------------------------------------


async def test_a_resumed_task_keeps_its_model_when_the_configuration_changed(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    """A conversation started by one model must not be continued by another."""
    task = await _claimed_task(session)
    await _run(session, keys, tmp_path, task, [_finish(), _verdict()])
    created = (await read_events(session, task.id))[0]
    assert created.payload["route"]["model"] == "claude-haiku-5-5"

    route = await route_for(session, task, ModelTiers(strong="newer", cheap="cheaper"))
    assert route == Route.model_validate(created.payload["route"])


async def test_a_task_with_no_strategy_has_no_route(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    assert await route_for(session, task, TIERS) is None


async def test_enqueue_carries_the_strategy_and_the_experiment(session: AsyncSession) -> None:
    owner = await _claimed_task(session)
    task = await queue.enqueue(
        session,
        user_id=owner.user_id,
        spec="x",
        idempotency_key=str(uuid.uuid4()),
        routing_strategy="capability_based",
        experiment_id="exp-2",
    )
    assert (task.routing_strategy, task.experiment_id) == ("capability_based", "exp-2")
