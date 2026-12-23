"""A real worker process meets a failing provider and keeps working (ADR-035).

Before the fix a provider error escaped `run_task`, killed the worker process, left the task
RUNNING, and the next worker start repeated the paid call. This starts a real
`python -m warden.core.worker` against a real `anthropic` SDK client pointed at a scripted HTTP
server on 127.0.0.1, makes the call fail through the SDK's own retries, and proves the SAME
process then claims and finishes a second task. Every number is counted from the outside:
requests the server saw, rows, containers, volumes.
"""

import asyncio
import os
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from anthropic import AsyncAnthropic
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fake_secrets
from tests.anthropic_stub import STUB_MODEL, AnthropicStub, error_reply, message_reply
from tests.conftest import TEST_DB
from tests.logs_support import event_counts, json_lines
from warden.config import get_settings
from warden.core import queue
from warden.core.events import read_events
from warden.db import with_database
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, Task, User
from warden.sandbox.docker import discard_workspace_volume, list_task_ids_with_workspace_volumes

pytestmark = pytest.mark.sandbox

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def docker_available() -> None:
    """Same pattern as test_durability.py: skip locally without Docker, never skip in CI."""
    import docker

    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001 - any failure to reach the daemon counts
        if os.environ.get("CI"):
            raise RuntimeError(f"CI requires a working Docker daemon: {exc}") from exc
        pytest.skip(f"Docker is not available on this machine: {exc}")


@pytest.fixture(autouse=True)
async def empty_queue(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


async def _status(session: AsyncSession, task_id: uuid.UUID) -> str:
    # Fresh read each time: this session never holds a transaction open between polls.
    session.expire_all()
    status = await session.scalar(select(Task.status).where(Task.id == task_id))
    await session.rollback()
    assert status is not None
    return status


def _read_log(log: pathlib.Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace")


async def _wait_until(
    session: AsyncSession,
    proc: subprocess.Popen[bytes],
    log: pathlib.Path,
    task_id: uuid.UUID,
    done: frozenset[str],
    seconds: float,
) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    status = await _status(session, task_id)
    while status not in done and loop.time() < deadline:
        assert proc.poll() is None, (
            f"the worker process exited ({proc.returncode}) while task {task_id} was {status}: "
            f"{event_counts(_read_log(log))}"
        )
        await asyncio.sleep(0.3)
        status = await _status(session, task_id)
    exited = proc.poll() is not None
    if status not in done and not exited:
        proc.kill()  # the worker's own output is the only clue to what it was doing
        proc.wait(timeout=30)
    seen = event_counts(_read_log(log)) if status not in done else {}
    assert status in done, (
        f"task {task_id} is {status} after {seconds}s; the worker "
        f"{'had exited' if exited else 'was still alive'}: {seen}"
    )
    return status


async def test_a_real_worker_survives_a_provider_error_and_runs_the_next_task(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import docker as docker_sdk

    plan = message_reply(
        tool="submit_plan",
        arguments={"steps": ["read"], "likely_files": [], "risks": [], "tests_to_add": []},
    )
    finish = message_reply(tool="finish", arguments={"summary": "done"})
    verdict = message_reply(tool="submit_verdict", arguments={"passed": True, "findings": []})
    err529 = error_reply(529, "overloaded_error", "Overloaded")
    # Task A: the planner answers, then the agent call fails on all three attempts (the SDK
    # makes the first try plus ANTHROPIC_MAX_RETRIES=2). Task B: planner, agent, reviewer.
    stub = AnthropicStub([plan, err529, err529, err529, plan, finish, verdict])

    with stub.serve() as base_url:
        # Safety pin, before any process starts: prove the SDK honours ANTHROPIC_BASE_URL, so
        # no request of this test can leave the machine.
        monkeypatch.setenv("ANTHROPIC_BASE_URL", base_url)
        if not str(AsyncAnthropic(api_key="x").base_url).startswith(base_url):
            pytest.fail("the SDK ignored ANTHROPIC_BASE_URL: refusing to start a worker")
        monkeypatch.undo()

        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
        session.add(user)
        await session.flush()
        user_id = user.id
        task_a = await queue.enqueue(
            session,
            user_id=user_id,
            spec="provider error probe A",
            idempotency_key=str(uuid.uuid4()),
        )
        await session.commit()
        a_id = task_a.id

        key_path = tmp_path / "jwt-private.pem"
        key_path.write_bytes(
            keys.private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        env = {
            **os.environ,
            "DATABASE_URL": with_database(get_settings().database_url, TEST_DB),
            "JWT_PRIVATE_KEY_PATH": str(key_path),
            "WARDEN_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": fake_secrets.anthropic_key(),
            "WARDEN_MODEL": "claude-opus-5-5",
            "ANTHROPIC_BASE_URL": base_url,
            "NO_PROXY": "127.0.0.1,localhost",
            "GITHUB_TOKEN": "",
            "GITHUB_REPO": "",
        }

        client = docker_sdk.from_env()
        b_id: uuid.UUID | None = None
        # The worker's output goes to a file, not a pipe. A pipe nobody reads holds 4096 bytes on
        # Windows, and the worker's final chained traceback is about 4.6 KB: the process would
        # block forever while printing it and look like a zombie instead of showing the crash.
        log_path = tmp_path / "worker.log"
        log_file = log_path.open("wb")
        proc = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "warden.core.worker"],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            terminal = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"})
            failed = frozenset({"FAILED"})
            assert await _wait_until(session, proc, log_path, a_id, failed, 60) == "FAILED"

            task_b = await queue.enqueue(
                session,
                user_id=user_id,
                spec="provider error probe B",
                idempotency_key=str(uuid.uuid4()),
            )
            await session.commit()
            b_id = task_b.id
            await _wait_until(session, proc, log_path, b_id, terminal, 240)

            # A's lease is expired on purpose: if anything could still run A, it would now.
            await queue.expire_lease_now(session, a_id)
            await session.commit()
            await asyncio.sleep(3)  # three idle polls

            assert proc.poll() is None, "the worker process died"
            session.expire_all()
            a = await session.get(Task, a_id)
            b = await session.get(Task, b_id)
            assert a is not None and b is not None
            assert a.status == "FAILED"
            a_events = await read_events(session, a_id)
            assert [e.type for e in a_events].count("task.finished") == 1
            finished = next(e for e in a_events if e.type == "task.finished")
            assert finished.payload["reason"].startswith(
                "provider error in the agent call: OverloadedError 529"
            )
            assert b.status == "SUCCEEDED"
            assert a.claimed_by == b.claimed_by  # one worker id: the same process
            # A: planner + three agent attempts. B: planner, agent, reviewer. Anything more is a
            # repeated paid call.
            assert len(stub.requests) == 7

            a_calls = list(
                await session.scalars(
                    select(ModelCall)
                    .where(ModelCall.task_id == a_id)
                    .order_by(ModelCall.created_at)
                )
            )
            assert [c.purpose for c in a_calls] == ["planner", "agent"]
            assert a_calls[0].cost_usd == Decimal("0.001400")
            assert a_calls[0].model == STUB_MODEL
            assert a_calls[1].error is not None
            assert a_calls[1].cost_usd == 0
            b_calls = list(
                await session.scalars(select(ModelCall).where(ModelCall.task_id == b_id))
            )
            assert len(b_calls) == 3
            assert all(c.model == STUB_MODEL for c in b_calls)
            assert all(c.cost_usd == Decimal("0.001400") for c in b_calls)
            await session.rollback()

            proc.terminate()
            proc.wait(timeout=60)
            log_file.close()
            lines = json_lines(_read_log(log_path))
            tracebacks = sum("exception" in line for line in lines)
            assert tracebacks == 0
            ends = sorted(
                (line.get("task_id", ""), line.get("status", ""))
                for line in lines
                if line["event"] == "task.finished"
            )
            ends_ok = ends == sorted([(str(a_id), "FAILED"), (str(b_id), "SUCCEEDED")])
            assert ends_ok, f"{len(ends)} task.finished lines"
            # The stub echoes a model name with no price: the stdlib warning of
            # `providers/pricing.py` must come out through the same pipeline.
            unpriced = sum(
                line["level"] == "warning" and line.get("logger") == "warden.providers.pricing"
                for line in lines
            )
            assert unpriced >= 1

            for task_id in (a_id, b_id):
                assert (
                    client.containers.list(all=True, filters={"label": f"warden.task={task_id}"})
                    == []
                )
            volumes = await asyncio.to_thread(list_task_ids_with_workspace_volumes)
            assert str(a_id) not in volumes
            assert str(b_id) not in volumes
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
            log_file.close()
            for task_id in filter(None, (a_id, b_id)):
                for stray in client.containers.list(
                    all=True, filters={"label": f"warden.task={task_id}"}
                ):
                    stray.remove(force=True)
                await asyncio.to_thread(discard_workspace_volume, str(task_id))
