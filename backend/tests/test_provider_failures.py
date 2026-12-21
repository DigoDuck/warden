"""A failed model call ends the task FAILED, at all three call sites (ADR-035).

The failure is caused for real: the real `anthropic` SDK turns a scripted HTTP status into its
real exception class, the real adapter translates it into a `ProviderError`, and the real loop
has to record it. Only the network is replaced (tests/anthropic_stub.py). What is under test is
the bookkeeping: one `model_calls` row and one `model.failed` event for the failed call, the
terminal path every other FAILED uses, and a task that nothing ever claims again.
"""

import json
import pathlib
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fake_secrets
from tests.anthropic_stub import (
    STUB_MODEL,
    AnthropicStub,
    StubReply,
    error_reply,
    message_reply,
)
from tests.fake_tools import FakeWorkspace
from tests.tracing_support import capture_spans
from warden.core import queue
from warden.core.events import read_events
from warden.core.loop import RunResult, run_task
from warden.identity.jwt import KeyPair
from warden.models import AuditLog, Evidence, ModelCall, Task, User, Verdict
from warden.plan.planner import ProviderPlanner
from warden.policy.engine import Effect, Policy, Rule
from warden.providers.anthropic import AnthropicProvider
from warden.verify.reviewer import ProviderReviewer
from warden.verify.runner import KINDS

REQUESTED_MODEL = "claude-opus-5-5"
SPEC = "Fix the average\n\nIt crashes on an empty list."
# 100 input and 50 output tokens at US$ 4 / US$ 20 per million (the requested model's price,
# because STUB_MODEL has none): 0.0004 + 0.001.
ONE_CALL = Decimal("0.001400")


@pytest.fixture(autouse=True)
async def _clean(session: AsyncSession) -> AsyncIterator[None]:
    wipe = text("TRUNCATE audit_log, tasks, users RESTART IDENTITY CASCADE")
    await session.execute(wipe)
    await session.commit()
    yield
    await session.execute(wipe)
    await session.commit()


def _allow_all() -> Policy:
    return Policy(
        [Rule(id="allow-all", effect=Effect.ALLOW, when={"tool": "*"})],
        default=Effect.DENY,
        policy_hash="test",
    )


def _plan() -> StubReply:
    return message_reply(
        tool="submit_plan",
        arguments={"steps": ["read"], "likely_files": [], "risks": [], "tests_to_add": []},
    )


def _finish() -> StubReply:
    return message_reply(tool="finish", arguments={"summary": "done"})


def _verdict() -> StubReply:
    return message_reply(tool="submit_verdict", arguments={"passed": True, "findings": []})


def _overloaded() -> StubReply:
    return error_reply(529, "overloaded_error", "Overloaded")


class _Checks:
    """Answers every kind green and remembers what it was asked."""

    kinds: tuple[str, ...] = KINDS

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def check(self, kind: str) -> dict[str, Any]:
        self.asked.append(kind)
        return {"kind": kind, "status": "passed"}


async def _claimed_task(session: AsyncSession) -> Task:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    await queue.enqueue(session, user_id=user.id, spec=SPEC, idempotency_key=str(uuid.uuid4()))
    await session.commit()
    claimed = await queue.claim(session, "worker-a")
    assert claimed is not None
    return claimed


async def _run(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    task: Task,
    stub: AnthropicStub,
    *,
    planner: bool = True,
    verify: bool = False,
) -> RunResult:
    provider = AnthropicProvider(stub.client(max_retries=0), model=REQUESTED_MODEL)
    return await run_task(
        session,
        task,
        provider,
        FakeWorkspace().registry(),
        _allow_all(),
        keys=keys,
        workspace=tmp_path,
        holder=task.claimed_by,
        planner=ProviderPlanner(provider) if planner else None,
        verifier=_Checks() if verify else None,
        reviewer=ProviderReviewer(provider) if verify else None,
    )


async def _types(session: AsyncSession, task: Task) -> list[str]:
    return [event.type for event in await read_events(session, task.id)]


async def _calls(session: AsyncSession, task: Task) -> list[ModelCall]:
    rows = await session.scalars(
        select(ModelCall).where(ModelCall.task_id == task.id).order_by(ModelCall.created_at)
    )
    return list(rows)


async def test_a_failed_agent_call_ends_the_task_failed_with_the_reason(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    stub = AnthropicStub([_plan(), _overloaded()])

    result = await _run(session, keys, tmp_path, task, stub)

    assert result.status == "FAILED"
    assert result.reason is not None
    assert result.reason.startswith("provider error in the agent call: OverloadedError 529")
    await session.refresh(task)
    assert task.status == "FAILED"
    assert task.finished_at is not None

    kinds = await _types(session, task)
    assert kinds[-3:] == ["iteration.started", "model.failed", "task.finished"]
    assert "model.called" not in kinds
    events = await read_events(session, task.id)
    failed = next(e for e in events if e.type == "model.failed")
    assert failed.payload["purpose"] == "agent"
    assert failed.payload["status_code"] == 529
    assert failed.payload["error_type"] == "OverloadedError"

    planner_row, agent_row = await _calls(session, task)
    assert planner_row.purpose == "planner"
    assert planner_row.error is None
    assert planner_row.cost_usd == ONE_CALL
    assert planner_row.model == STUB_MODEL
    assert agent_row.purpose == "agent"
    assert agent_row.error is not None and "OverloadedError 529" in agent_row.error
    assert agent_row.cost_usd == 0
    assert agent_row.tokens_in == 0
    assert agent_row.latency_ms is not None and agent_row.latency_ms >= 0
    assert task.spent == {"usd": "0.001400"}

    audit = list(await session.scalars(select(AuditLog).where(AuditLog.action == "task.finished")))
    assert len(audit) == 1
    assert audit[0].details["reason"] == result.reason
    assert len(stub.requests) == 2


async def test_a_secret_in_a_provider_error_never_reaches_a_row(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    # The provider's text is untrusted and `audit_log` is append-only (UPDATE and DELETE are
    # revoked), so a secret that got in could never be removed. Two redactions guard it: the one
    # in `provider_failure_reason` (reason, event, audit) and the one in `add_failed_model_call`
    # (`model_calls.error`). Both secrets fit inside the 300-character detail on purpose.
    secrets = [fake_secrets.anthropic_key(), fake_secrets.github_pat()]
    task = await _claimed_task(session)
    stub = AnthropicStub(
        [
            _plan(),
            error_reply(400, "invalid_request_error", f"echoed {secrets[0]} and {secrets[1]}"),
        ]
    )

    result = await _run(session, keys, tmp_path, task, stub)

    assert result.status == "FAILED"
    assert result.reason is not None
    assert "[redacted]" in result.reason
    events = await read_events(session, task.id)
    finished = next(e for e in events if e.type == "task.finished")
    failed = next(e for e in events if e.type == "model.failed")
    audit = list(await session.scalars(select(AuditLog).where(AuditLog.target_id == str(task.id))))
    assert audit
    errors = [row.error or "" for row in await _calls(session, task)]
    for secret in secrets:
        assert secret not in result.reason
        assert secret not in finished.payload["reason"]
        assert all(secret not in json.dumps(entry.details) for entry in audit)
        assert all(secret not in error for error in errors)
        assert secret not in json.dumps(failed.payload)


async def test_a_failed_planner_call_ends_the_task_before_any_iteration(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    stub = AnthropicStub([_overloaded()])

    result = await _run(session, keys, tmp_path, task, stub)

    assert result.status == "FAILED"
    assert result.reason is not None
    assert result.reason.startswith("provider error in the planner call:")
    kinds = await _types(session, task)
    assert "iteration.started" not in kinds
    assert "plan.recorded" not in kinds
    events = await read_events(session, task.id)
    finished = next(e for e in events if e.type == "task.finished")
    assert finished.payload["iterations"] == 0
    [row] = await _calls(session, task)
    assert row.purpose == "planner"
    assert row.error is not None


async def test_a_failed_reviewer_call_fails_the_task_without_a_verdict(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    stub = AnthropicStub([_plan(), _finish(), error_reply(503, "api_error", "unavailable")])

    result = await _run(session, keys, tmp_path, task, stub, verify=True)

    assert result.status == "FAILED"
    assert result.reason is not None
    # The SDK builds InternalServerError for every 5xx but 529: ServiceUnavailableError exists
    # in anthropic/_exceptions.py but `_make_status_error` never produces it (1.7.0).
    assert result.reason.startswith("provider error in the reviewer call: InternalServerError 503")
    evidence = await session.scalar(
        select(text("count(*)")).select_from(Evidence).where(Evidence.task_id == task.id)
    )
    assert evidence == len(KINDS)
    verdicts = await session.scalar(
        select(text("count(*)")).select_from(Verdict).where(Verdict.task_id == task.id)
    )
    assert verdicts == 0
    assert "verify.verdict" not in await _types(session, task)
    reviewer_row = (await _calls(session, task))[-1]
    assert reviewer_row.purpose == "reviewer"
    assert reviewer_row.error is not None


async def test_a_billed_but_unmappable_response_keeps_its_cost(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    stub = AnthropicStub([_plan(), message_reply(text="x", stop_reason="a_reason_from_the_future")])

    result = await _run(session, keys, tmp_path, task, stub)

    assert result.status == "FAILED"
    await session.refresh(task)
    _planner_row, agent_row = await _calls(session, task)
    assert agent_row.purpose == "agent"
    assert agent_row.tokens_in == 100
    assert agent_row.tokens_out == 50
    # Priced as the requested model (D7): the response named a model with no price.
    assert agent_row.cost_usd == ONE_CALL
    assert agent_row.model == STUB_MODEL
    assert task.spent == {"usd": "0.002800"}


async def test_a_failed_task_is_never_claimed_again(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    task = await _claimed_task(session)
    stub = AnthropicStub([_plan(), _overloaded()])
    result = await _run(session, keys, tmp_path, task, stub)
    assert result.status == "FAILED"
    requests_before = len(stub.requests)

    await queue.expire_lease_now(session, task.id)
    await session.commit()

    assert await queue.claim(session, "worker-b", lease_seconds=60) is None
    assert len(stub.requests) == requests_before


async def test_the_failed_call_marks_its_spans_as_errors(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    from opentelemetry.trace import StatusCode

    task = await _claimed_task(session)
    stub = AnthropicStub([_plan(), _overloaded()])

    with capture_spans() as exporter:
        await _run(session, keys, tmp_path, task, stub)
        spans = list(exporter.get_finished_spans())

    [generate] = [s for s in spans if s.name == "model.generate"]
    assert generate.status.status_code is StatusCode.ERROR
    assert generate.attributes is not None
    assert generate.attributes["error.type"] == "ModelCallFailed"
