"""The worker's last-resort guard (ADR-035): an unexpected error fails the task, not the worker.

Before the guard, anything but a provider error escaping `run_claimed_task` (a bug in the
loop, `ScriptExhausted`, an unpriced model) killed the worker process, left the task RUNNING,
and the next worker start reclaimed it after the lease and repeated a call it had already
paid for. The first three tests drive `fail_after_internal_error` directly (Postgres only);
the rest run a real `Worker` against a real container and cause the failure with real code.
"""

import os
import pathlib
import socket
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal

import pytest
import structlog
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.logs_support import JsonLogs
from warden.core import events, queue
from warden.core.loop import fail_after_internal_error
from warden.core.worker import Worker
from warden.db import make_engine, make_session_factory
from warden.identity.jwt import KeyPair
from warden.models import AuditLog, ModelCall, Task, TaskEvent, User
from warden.policy.engine import Effect, Policy, Rule
from warden.providers.base import Completion, Message, ToolSchema
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.fake import FakeProvider, ScriptStep
from warden.sandbox.docker import discard_workspace_volume, list_task_ids_with_workspace_volumes

REASON = "internal error: KeyError; see the worker log"


@pytest.fixture(autouse=True)
async def _empty_tasks_and_users(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


@pytest.fixture(scope="session")
def docker_available() -> None:
    """Same skip-locally-fail-in-CI pattern as test_worker.py."""
    import docker

    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001 - any failure to reach the daemon counts
        if os.environ.get("CI"):
            raise RuntimeError(f"CI requires a working Docker daemon: {exc}") from exc
        pytest.skip(f"Docker is not available on this machine: {exc}")


@pytest.fixture
def _repo_workspace(tmp_path: pathlib.Path) -> pathlib.Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8", newline="\n")
    return root


def _allow_all() -> Policy:
    return Policy(
        [Rule(id="allow-all", effect=Effect.ALLOW, when={"tool": "*"})],
        default=Effect.DENY,
        policy_hash="test",
    )


async def _new_user(session: AsyncSession) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    return user.id


async def _enqueue(
    session: AsyncSession, user_id: uuid.UUID, spec: str, **kwargs: object
) -> uuid.UUID:
    task = await queue.enqueue(
        session,
        user_id=user_id,
        spec=spec,
        idempotency_key=str(uuid.uuid4()),
        **kwargs,  # type: ignore[arg-type]
    )
    await session.commit()
    return task.id


async def _finished_events(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID
) -> list[TaskEvent]:
    async with session_factory() as session:
        return [e for e in await events.read_events(session, task_id) if e.type == "task.finished"]


async def _audit_finished(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID
) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.target_id == str(task_id), AuditLog.action == "task.finished")
        )
        return int(count or 0)


def _containers_for(task_id: uuid.UUID) -> list[object]:
    import docker as docker_sdk

    return list(
        docker_sdk.from_env().containers.list(all=True, filters={"label": f"warden.task={task_id}"})
    )


# --- fail_after_internal_error, no Docker -------------------------------------------------


async def test_fail_after_internal_error_closes_a_running_task_with_what_it_spent(
    session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    task_id = await _enqueue(session, await _new_user(session), "guard probe")
    claimed = await queue.claim(session, "worker-a")
    assert claimed is not None and claimed.id == task_id
    await events.append_event(session, task_id, events.ITERATION_STARTED, {"n": 1})
    await events.append_event(session, task_id, events.ITERATION_STARTED, {"n": 2})
    for cost in ("0.010000", "0.002500"):
        session.add(
            ModelCall(
                task_id=task_id,
                provider="fake",
                model="fake-model",
                purpose="agent",
                cost_usd=Decimal(cost),
                latency_ms=1,
            )
        )
    await session.commit()

    async with session_factory() as fresh:
        result = await fail_after_internal_error(fresh, task_id, "worker-a", reason=REASON)

    assert result is not None
    assert result.status == "FAILED"
    async with session_factory() as check:
        task = await check.get(Task, task_id)
        assert task is not None
        assert task.status == "FAILED"
        assert task.spent == {"usd": "0.012500"}
    finished = await _finished_events(session_factory, task_id)
    assert len(finished) == 1
    assert finished[0].payload["iterations"] == 2
    assert finished[0].payload["reason"] == REASON
    assert await _audit_finished(session_factory, task_id) == 1


async def test_fail_after_internal_error_reports_the_last_iteration_after_a_resume(
    session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    # A resume after a hard death re-appends iteration.started with the same n, so counting the
    # events says 3 where the loop itself had reached iteration 2.
    task_id = await _enqueue(session, await _new_user(session), "guard probe")
    claimed = await queue.claim(session, "worker-a")
    assert claimed is not None
    for n in (1, 2, 2):
        await events.append_event(session, task_id, events.ITERATION_STARTED, {"n": n})
    await session.commit()

    async with session_factory() as fresh:
        result = await fail_after_internal_error(fresh, task_id, "worker-a", reason=REASON)

    assert result is not None
    finished = await _finished_events(session_factory, task_id)
    assert len(finished) == 1
    assert finished[0].payload["iterations"] == 2


async def test_fail_after_internal_error_leaves_a_finished_task_alone(
    session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    # Expected GREEN already at RED (the skeleton also returns None): it guards the real
    # implementation against overwriting a task that already reached a terminal state.
    from warden.core.loop import _finish

    task_id = await _enqueue(session, await _new_user(session), "guard probe")
    claimed = await queue.claim(session, "worker-a")
    assert claimed is not None
    await _finish(session, claimed, "SUCCEEDED", 1, Decimal("0"), "worker-a", summary="done")

    async with session_factory() as fresh:
        result = await fail_after_internal_error(fresh, task_id, "worker-a", reason=REASON)

    assert result is None
    async with session_factory() as check:
        task = await check.get(Task, task_id)
        assert task is not None and task.status == "SUCCEEDED"
    assert len(await _finished_events(session_factory, task_id)) == 1


def _closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"postgresql+asyncpg://warden:warden@127.0.0.1:{port}/warden"


async def test_fail_after_internal_error_raises_when_the_database_is_down() -> None:
    # "Never swallows" is what makes the worker die instead of looping on a paid call when it
    # cannot record a failure (the re-raise rule). The engine really points at a closed port.
    engine = make_engine(_closed_port_url())
    try:
        async with make_session_factory(engine)() as session:
            with pytest.raises((OSError, SQLAlchemyError)):
                await fail_after_internal_error(session, uuid.uuid4(), "worker-a", reason=REASON)
    finally:
        await engine.dispose()


# --- a real Worker, a real container ------------------------------------------------------


@pytest.mark.sandbox
async def test_an_unexpected_error_fails_the_task_and_the_worker_takes_the_next_one(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    user_id = await _new_user(session)
    task_a = await _enqueue(session, user_id, "guard probe A")
    task_b = await _enqueue(session, user_id, "guard probe B", budget={"max_iterations": 1})

    list_files = ProviderToolCall(id="c1", name="list_files", arguments={})
    providers = iter([FakeProvider([]), FakeProvider([ScriptStep(tool_calls=[list_files])])])
    worker = Worker(session_factory, lambda: next(providers), _allow_all(), _repo_workspace, keys)
    try:
        first = await worker.run_once()
        second = await worker.run_once()
    finally:
        for task_id in (task_a, task_b):
            discard_workspace_volume(str(task_id))

    assert first is not None
    assert first.status == "FAILED"
    assert first.reason == "internal error: ScriptExhausted; see the worker log"
    finished = await _finished_events(session_factory, task_a)
    assert len(finished) == 1
    assert finished[0].payload["reason"] == first.reason
    assert await _audit_finished(session_factory, task_a) == 1

    assert second is not None
    assert second.status == "TIMED_OUT"
    assert second.iterations == 1

    async with session_factory() as check:
        a = await check.get(Task, task_a)
        b = await check.get(Task, task_b)
        assert a is not None and b is not None
        assert a.status == "FAILED"
        assert a.claimed_by == worker.id
        assert b.claimed_by == worker.id

    lines = json_logs.lines()
    crashes = [n for n, line in enumerate(lines) if line["event"] == "task.crashed"]
    count = len(crashes)
    assert count == 1
    crash = lines[crashes[0]]
    crash_ok = (
        crash["level"] == "error"
        and crash.get("task_id") == str(task_a)
        and crash.get("worker_id") == worker.id
        and crash.get("error_type") == "ScriptExhausted"
        and "ScriptExhausted" in crash.get("exception", "")
    )
    assert crash_ok
    # Nothing of task A's context leaks into what follows, or stays bound after the runs.
    later = {line["task_id"] for line in lines[crashes[0] + 1 :] if "task_id" in line}
    only_b = later == {str(task_b)}
    assert only_b
    assert "task_id" not in structlog.contextvars.get_contextvars()
    assert _containers_for(task_a) == []
    assert _containers_for(task_b) == []
    assert str(task_a) not in list_task_ids_with_workspace_volumes()


@pytest.mark.sandbox
async def test_an_unpriced_call_fails_the_task_and_the_worker_takes_the_next_one(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    # The call SUCCEEDS but cannot be priced (neither the echoed nor the requested model has a
    # price), so there is no model_calls row: the documented residual (one paid, unrecorded
    # call, never repeated). The first call that cannot be priced is the planner's.
    user_id = await _new_user(session)
    task_a = await _enqueue(session, user_id, "unpriced probe A")
    task_b = await _enqueue(session, user_id, "unpriced probe B", budget={"max_iterations": 1})

    list_files = ProviderToolCall(id="c1", name="list_files", arguments={})
    providers = iter(
        [
            FakeProvider([], model="warden-test-unpriced-model"),
            FakeProvider([ScriptStep(tool_calls=[list_files])]),
        ]
    )
    worker = Worker(session_factory, lambda: next(providers), _allow_all(), _repo_workspace, keys)
    try:
        first = await worker.run_once()
        second = await worker.run_once()
    finally:
        for task_id in (task_a, task_b):
            discard_workspace_volume(str(task_id))

    assert first is not None
    assert first.status == "FAILED"
    assert first.reason == "internal error: UnknownModelError; see the worker log"
    async with session_factory() as check:
        a = await check.get(Task, task_a)
        b = await check.get(Task, task_b)
        assert a is not None and b is not None
        assert a.status == "FAILED"
        assert a.claimed_by == worker.id and b.claimed_by == worker.id
        rows = await check.scalar(
            select(func.count()).select_from(ModelCall).where(ModelCall.task_id == task_a)
        )
        assert rows == 0
    assert len(await _finished_events(session_factory, task_a)) == 1
    assert await _audit_finished(session_factory, task_a) == 1
    assert second is not None and second.status == "TIMED_OUT"
    crashes = [line for line in json_logs.lines() if line["event"] == "task.crashed"]
    count = len(crashes)
    assert count == 1
    unpriced = crashes[0].get("error_type") == "UnknownModelError"
    assert unpriced
    assert _containers_for(task_a) == []
    assert _containers_for(task_b) == []


class _LeaseMovingProvider:
    """Answers the planner through an inner FakeProvider. On the first call that is not the
    planner's, another worker really takes the task (lease expired, claimed as "worker-b",
    committed) and only then does this raise. The lease really moves; only the raise is scripted."""

    name = "fake"

    def __init__(self, sessions: async_sessionmaker[AsyncSession], task_id: uuid.UUID) -> None:
        self._inner = FakeProvider([])
        self._sessions = sessions
        self._task_id = task_id

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        if any(tool.name == "submit_plan" for tool in tools or ()):
            return await self._inner.generate(
                messages, tools=tools, system=system, model=model, max_tokens=max_tokens
            )
        async with self._sessions() as other:
            await queue.expire_lease_now(other, self._task_id)
            stolen = await queue.claim(other, "worker-b")
            assert stolen is not None and stolen.id == self._task_id
            await other.commit()
        raise RuntimeError("after the lease moved")


@pytest.mark.sandbox
async def test_the_guard_does_not_fail_a_task_another_worker_now_holds(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    task_id = await _enqueue(session, await _new_user(session), "lease probe")
    worker = Worker(
        session_factory,
        lambda: _LeaseMovingProvider(session_factory, task_id),
        _allow_all(),
        _repo_workspace,
        keys,
    )
    try:
        result = await worker.run_once()

        assert result is None
        async with session_factory() as check:
            task = await check.get(Task, task_id)
            assert task is not None
            assert task.status == "RUNNING"
            assert task.claimed_by == "worker-b"
        assert await _finished_events(session_factory, task_id) == []
        names = [line["event"] for line in json_logs.lines()]
        counts = (names.count("task.crashed"), names.count("task.lease_lost"))
        assert counts == (1, 1)
        # The new owner may still need what the first run left in the workspace.
        assert str(task_id) in list_task_ids_with_workspace_volumes()
    finally:
        discard_workspace_volume(str(task_id))
