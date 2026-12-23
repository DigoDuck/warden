"""What the worker writes to the log: task lifecycle, and the errors it survives.

The database outages are real: an engine pointed at a loopback port nobody listens on. No
Docker here; the guard's own line is asserted in test_worker_guard.py. The last test starts a
real worker process whose Docker daemon is a closed port.
"""

import asyncio
import contextlib
import os
import pathlib
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Coroutine
from typing import Any, cast

import pytest
import structlog
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.conftest import TEST_DB
from tests.fake_tools import FakeWorkspace
from tests.logs_support import JsonLogs, event_counts, json_lines
from tests.test_loop import _OpenPrCounter, _registry_with_open_pr, _require_approval_policy
from tests.tracing_support import capture_spans
from warden.config import get_settings
from warden.core import queue
from warden.core.worker import Worker, _beat, _watch_cancel, run_claimed_task
from warden.db import make_engine, make_session_factory, with_database
from warden.identity.jwt import KeyPair
from warden.models import Task, User
from warden.policy.engine import Effect, Policy, Rule
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.fake import FakeProvider, ScriptStep
from warden.sandbox.docker import Sandbox

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
async def _empty_tasks_and_users(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


def _closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"postgresql+asyncpg://warden:warden@127.0.0.1:{port}/warden"


@pytest.fixture
async def closed_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = make_engine(_closed_port_url())
    yield make_session_factory(engine)
    await engine.dispose()


def _allow_all() -> Policy:
    return Policy(
        [Rule(id="allow-all", effect=Effect.ALLOW, when={"tool": "*"})],
        default=Effect.DENY,
        policy_hash="test",
    )


def _step(name: str, **arguments: str) -> ScriptStep:
    call = ProviderToolCall(id=f"call-{name}", name=name, arguments=arguments)
    return ScriptStep(tool_calls=[call])


def _named(logs: JsonLogs, event: str) -> list[dict[str, Any]]:
    __tracebackhide__ = True  # as in logs_support: no log text in a failure report
    return [line for line in logs.lines() if line["event"] == event]


async def _run_until_logged(logs: JsonLogs, loop: Coroutine[Any, Any, None], event: str) -> None:
    """Let an endless polling loop run until it logs `event`, or 15 s pass, then cancel it.

    Not a fixed sleep: a refused loopback connect costs about 2 s on Windows and nothing on
    Linux, on top of the loop's own interval.
    """
    task = asyncio.create_task(loop)
    deadline = asyncio.get_running_loop().time() + 15
    # Polls a text buffer: there is no asyncio.Event to await.
    while not _named(logs, event) and asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        await asyncio.sleep(0.1)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _claimed_task(session: AsyncSession) -> Task:
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    await queue.enqueue(
        session, user_id=user.id, spec="log probe", idempotency_key=str(uuid.uuid4())
    )
    await session.commit()
    claimed = await queue.claim(session, "worker-a")
    assert claimed is not None
    await session.commit()
    return claimed


async def test_a_failed_claim_is_logged_with_the_worker_id_and_no_task_id(
    closed_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    tmp_path: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    worker = Worker(closed_factory, lambda: FakeProvider([]), _allow_all(), tmp_path, keys)

    assert await worker.run_once() is None

    failed = _named(json_logs, "worker.claim_failed")
    count = len(failed)
    assert count == 1
    fields_ok = (
        failed[0]["level"] == "warning"
        and failed[0].get("worker_id") == worker.id
        and bool(failed[0].get("error_type"))
        and bool(failed[0].get("error"))
        and "task_id" not in failed[0]
    )
    assert fields_ok


async def test_a_failed_heartbeat_inside_a_task_carries_its_task_id(
    closed_factory: async_sessionmaker[AsyncSession], json_logs: JsonLogs
) -> None:
    task_id = uuid.uuid4()

    with structlog.contextvars.bound_contextvars(task_id=str(task_id)):
        await _run_until_logged(
            json_logs,
            _beat(closed_factory, task_id, "holder", lease_seconds=1),
            "worker.heartbeat_failed",
        )

    failed = _named(json_logs, "worker.heartbeat_failed")
    logged = len(failed) >= 1
    assert logged
    fields_ok = all(
        line["level"] == "warning"
        and line.get("task_id") == str(task_id)
        and bool(line.get("error_type"))
        and bool(line.get("error"))
        for line in failed
    )
    assert fields_ok


async def test_a_failed_cancel_poll_is_logged(
    closed_factory: async_sessionmaker[AsyncSession], json_logs: JsonLogs
) -> None:
    task_id = uuid.uuid4()
    # Never touched: every poll fails before it can read a cancel marker.
    sandbox = cast(Sandbox, None)

    with structlog.contextvars.bound_contextvars(task_id=str(task_id)):
        await _run_until_logged(
            json_logs,
            _watch_cancel(closed_factory, task_id, sandbox),
            "worker.cancel_poll_failed",
        )

    failed = _named(json_logs, "worker.cancel_poll_failed")
    logged = len(failed) >= 1
    assert logged
    fields_ok = all(
        line["level"] == "warning"
        and line.get("task_id") == str(task_id)
        and bool(line.get("error_type"))
        and bool(line.get("error"))
        for line in failed
    )
    assert fields_ok


async def test_a_run_logs_its_start_and_end_with_the_trace_ids(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    tmp_path: pathlib.Path,
    json_logs: JsonLogs,
) -> None:
    with capture_spans():
        task = await _claimed_task(session)
        result = await run_claimed_task(
            session,
            task,
            FakeProvider([_step("finish", summary="done")]),
            _allow_all(),
            tmp_path,
            FakeWorkspace().registry(),
            keys=keys,
            holder="worker-a",
        )

    assert result.status == "SUCCEEDED"
    async with session_factory() as check:
        row = await check.get(Task, task.id)
        assert row is not None and row.trace_id is not None
        trace_id = row.trace_id
    started = _named(json_logs, "task.started")
    finished = _named(json_logs, "task.finished")
    counts = (len(started), len(finished), len(_named(json_logs, "task.paused")))
    assert counts == (1, 1, 0)
    started_ok = (
        started[0]["level"] == "info"
        and started[0].get("resumed") is False
        and started[0].get("trace_id") == trace_id
        and bool(started[0].get("span_id"))
    )
    assert started_ok
    finished_ok = (
        finished[0]["level"] == "info"
        and finished[0].get("status") == "SUCCEEDED"
        and finished[0].get("iterations") == result.iterations
        and finished[0].get("cost_usd") == str(result.cost_usd)
        and finished[0].get("reason") == result.reason
        and finished[0].get("trace_id") == trace_id
        and bool(finished[0].get("span_id"))
    )
    assert finished_ok


async def test_a_parked_task_logs_paused_not_finished(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path, json_logs: JsonLogs
) -> None:
    task = await _claimed_task(session)

    result = await run_claimed_task(
        session,
        task,
        FakeProvider([_step("github.open_pr", title="x")]),
        _require_approval_policy(),
        tmp_path,
        _registry_with_open_pr(_OpenPrCounter()),
        keys=keys,
        holder="worker-a",
    )

    assert result.status == "WAITING_APPROVAL"
    paused = _named(json_logs, "task.paused")
    counts = (len(paused), len(_named(json_logs, "task.finished")))
    assert counts == (1, 0)
    fields_ok = (
        paused[0]["level"] == "info"
        and paused[0].get("status") == "WAITING_APPROVAL"
        and paused[0].get("iterations") == result.iterations
        and paused[0].get("cost_usd") == str(result.cost_usd)
        and "reason" in paused[0]
    )
    assert fields_ok


async def test_a_crash_outside_the_guard_is_logged_and_exits_1(
    session: AsyncSession, keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    # A real worker whose Docker daemon is a closed port: the janitor survives it, then
    # `Sandbox.create` raises after the claim, where no guard catches.
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    queued = await queue.enqueue(
        session, user_id=user.id, spec="no docker probe", idempotency_key=str(uuid.uuid4())
    )
    await session.commit()
    task_id = queued.id

    key_path = tmp_path / "jwt-private.pem"
    key_path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        docker_port = sock.getsockname()[1]
    env = {
        **os.environ,
        "DOCKER_HOST": f"tcp://127.0.0.1:{docker_port}",
        "DATABASE_URL": with_database(get_settings().database_url, TEST_DB),
        "JWT_PRIVATE_KEY_PATH": str(key_path),
        "WARDEN_PROVIDER": "fake",
        "ANTHROPIC_API_KEY": "",
        "GITHUB_TOKEN": "",
        "GITHUB_REPO": "",
    }
    log_path = tmp_path / "worker.log"
    with log_path.open("wb") as log_file:  # a file: nobody drains a pipe here
        proc = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "warden.core.worker"],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            with contextlib.suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(proc.wait, 60)
            code = proc.poll()  # before any kill: a killed process also exits 1 on Windows
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)

    output = log_path.read_text(encoding="utf-8", errors="replace")
    assert code == 1, f"exit code {code}: {event_counts(output)}"
    lines = json_lines(output)
    by_event: dict[str, list[dict[str, Any]]] = {}
    for line in lines:
        by_event.setdefault(line["event"], []).append(line)
    counted = tuple(
        len(by_event.get(event, []))
        for event in ("worker.janitor_failed", "worker.crashed", "worker.stopped", "task.crashed")
    )
    assert counted == (1, 1, 1, 0), event_counts(output)
    janitor_stage = by_event["worker.janitor_failed"][0].get("stage")
    assert janitor_stage == "list_volumes"
    crash = by_event["worker.crashed"][0]
    crash_ok = (
        crash["level"] == "critical"
        and crash.get("error_type") == "DockerException"
        and bool(crash.get("exception"))
        and bool(crash.get("worker_id"))
        and "task_id" not in crash
    )
    assert crash_ok
    order = [line["event"] for line in lines if line["event"].startswith("worker.")]
    assert order[-2:] == ["worker.crashed", "worker.stopped"]
    # The limit ADR-035 accepts, pinned: nothing closes the task, its lease has to expire.
    status = await session.scalar(select(Task.status).where(Task.id == task_id))
    assert status == "RUNNING"
