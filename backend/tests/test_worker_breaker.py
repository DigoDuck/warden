"""Three internal crashes in a row stop the worker (ADR-035 D10).

The last-resort guard ends a crashed task FAILED and lets the worker take the next one. That
leaves a hole: a bug that fires after a paid model call costs one paid call per queued task.
The breaker bounds it. Every crash here is real: the `FakeProvider` really raises
`ScriptExhausted` inside a real run in a real sandbox, and the third test starts a real
`python -m warden.core.worker` process and reads its exit code. Rows and containers are
counted from the outside, never taken from a `finally`.
"""

import asyncio
import os
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import TEST_DB
from tests.logs_support import event_counts, json_lines
from warden.config import get_settings
from warden.core import events, queue
from warden.core.loop import INTERNAL_ERROR_REASON_PREFIX
from warden.core.worker import CrashLoop, Worker
from warden.db import with_database
from warden.identity.jwt import KeyPair
from warden.models import Task, User
from warden.policy.engine import Effect, Policy, Rule
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.fake import FakeProvider, ScriptStep
from warden.sandbox.docker import discard_workspace_volume

pytestmark = pytest.mark.sandbox

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
CRASH_REASON = "internal error: ScriptExhausted; see the worker log"


@pytest.fixture(autouse=True)
async def _empty_tasks_and_users(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


@pytest.fixture(scope="session")
def docker_available() -> None:
    """Same skip-locally-fail-in-CI pattern as test_worker_guard.py."""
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


def _containers_for(task_id: uuid.UUID) -> list[object]:
    import docker as docker_sdk

    return list(
        docker_sdk.from_env().containers.list(all=True, filters={"label": f"warden.task={task_id}"})
    )


async def _event_count(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID
) -> int:
    async with session_factory() as session:
        return len(await events.read_events(session, task_id))


def _crashing_provider() -> FakeProvider:
    # An empty script: the planner gets its default plan for free, the first agent turn finds
    # nothing left and the provider raises ScriptExhausted from inside the real run.
    return FakeProvider([])


async def test_three_crashes_in_a_row_stop_the_worker_from_claiming(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
) -> None:
    user_id = await _new_user(session)
    task_ids = [await _enqueue(session, user_id, f"breaker probe {n}") for n in range(4)]
    worker = Worker(session_factory, _crashing_provider, _allow_all(), _repo_workspace, keys)
    fourth = task_ids[3]
    events_before = await _event_count(session_factory, fourth)
    try:
        results = [await worker.run_once() for _ in range(3)]
        with pytest.raises(CrashLoop):
            await worker.run_once()
        # Still tripped: nothing but a new process resets the count.
        with pytest.raises(CrashLoop):
            await worker.run_once()
    finally:
        for task_id in task_ids:
            discard_workspace_volume(str(task_id))

    for result in results:
        assert result is not None
        assert result.status == "FAILED"
        assert result.reason == CRASH_REASON

    async with session_factory() as check:
        rows = {t.id: t for t in (await check.scalars(select(Task))).all()}
    assert sorted(t.status for t in rows.values()) == ["FAILED", "FAILED", "FAILED", "QUEUED"]
    assert rows[fourth].status == "QUEUED"
    assert rows[fourth].claimed_by is None
    assert _containers_for(fourth) == []
    assert await _event_count(session_factory, fourth) == events_before


async def test_a_run_that_ends_normally_resets_the_count(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
) -> None:
    # Expected GREEN already at RED: it pins that the breaker does not over-trigger. Two
    # crashes, a run that ends normally, two more crashes: never three in a row.
    user_id = await _new_user(session)
    task_ids = [
        await _enqueue(session, user_id, "reset probe 0"),
        await _enqueue(session, user_id, "reset probe 1"),
        await _enqueue(session, user_id, "reset probe 2", budget={"max_iterations": 1}),
        await _enqueue(session, user_id, "reset probe 3"),
        await _enqueue(session, user_id, "reset probe 4"),
    ]
    list_files = ProviderToolCall(id="c1", name="list_files", arguments={})
    providers = iter(
        [
            _crashing_provider(),
            _crashing_provider(),
            FakeProvider([ScriptStep(tool_calls=[list_files])]),
            _crashing_provider(),
            _crashing_provider(),
        ]
    )
    worker = Worker(session_factory, lambda: next(providers), _allow_all(), _repo_workspace, keys)
    try:
        results = [await worker.run_once() for _ in range(5)]
        empty = await worker.run_once()
    finally:
        for task_id in task_ids:
            discard_workspace_volume(str(task_id))

    assert [r.status if r is not None else None for r in results] == [
        "FAILED",
        "FAILED",
        "TIMED_OUT",
        "FAILED",
        "FAILED",
    ]
    assert empty is None


async def test_a_real_worker_exits_non_zero_after_three_crashes_and_leaves_the_rest_queued(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    import docker as docker_sdk

    user_id = await _new_user(session)
    task_ids = [await _enqueue(session, user_id, f"process probe {n}") for n in range(5)]

    key_path = tmp_path / "jwt-private.pem"
    key_path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    # A script whose only step is a reviewer verdict. The planner gets its default plan, but the
    # coder's turns exclude verdict steps, so its first turn finds none and the real
    # FakeProvider raises ScriptExhausted. (An empty `script:` is refused by `from_yaml`
    # itself, and that error would escape outside the guard and kill the worker for a
    # different reason.)
    script_path = tmp_path / "crash-script.yaml"
    script_path.write_text(
        "script:\n"
        "  - tool_call:\n"
        "      name: submit_verdict\n"
        "      args: {passed: true, findings: []}\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "DATABASE_URL": with_database(get_settings().database_url, TEST_DB),
        "JWT_PRIVATE_KEY_PATH": str(key_path),
        "WARDEN_PROVIDER": "fake",
        "ANTHROPIC_API_KEY": "",
        "GITHUB_TOKEN": "",
        "GITHUB_REPO": "",
    }
    # Output to a file, never a pipe nobody reads: a pipe holds 4096 bytes on Windows and the
    # process would block while writing the third traceback.
    log_path = tmp_path / "worker.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-m", "warden.core.worker", "--script", str(script_path)],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    client = docker_sdk.from_env()
    try:
        # Stop waiting when the process is gone OR no task is QUEUED any more. The second
        # condition is what makes a worker without the breaker fail fast: it fails all five
        # tasks and keeps polling, so waiting for its exit would burn the whole bound.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 180
        while loop.time() < deadline and proc.poll() is None:
            session.expire_all()
            queued = await session.scalar(
                select(func.count()).select_from(Task).where(Task.status == "QUEUED")
            )
            await session.rollback()
            if not queued:
                break
            await asyncio.sleep(0.5)
        # Taken BEFORE any kill: on Windows a killed process also reports exit code 1.
        exited_by_itself = proc.poll() is not None
        if not exited_by_itself:
            await asyncio.sleep(2)  # let a worker without the breaker show it keeps going
            exited_by_itself = proc.poll() is not None
        if not exited_by_itself:
            proc.kill()
        proc.wait(timeout=60)
        log_file.close()
        output = log_path.read_text(encoding="utf-8", errors="replace")

        seen = event_counts(output)
        assert exited_by_itself, f"the worker did not exit on its own: {seen}"
        assert proc.returncode == 1, f"exit code {proc.returncode}: {seen}"

        session.expire_all()
        tasks = {t.id: t for t in (await session.scalars(select(Task))).all()}
        failed = [t for t in tasks.values() if t.status == "FAILED"]
        queued_tasks = [t for t in tasks.values() if t.status == "QUEUED"]
        assert len(failed) == 3, seen
        assert len(queued_tasks) == 2, seen
        finished = [
            next(e for e in await events.read_events(session, t.id) if e.type == "task.finished")
            for t in failed
        ]
        assert all(e.payload["reason"].startswith(INTERNAL_ERROR_REASON_PREFIX) for e in finished)
        assert len({t.claimed_by for t in failed}) == 1
        assert all(t.claimed_by is None for t in queued_tasks)

        # The handled exit, not an uncaught CrashLoop: `main()` logs `worker.crash_loop` and
        # then `worker.stopped`. Other failures also exit 1: an exception escaping `asyncio.run` is
        # logged as `process.uncaught_exception`, with neither of those two, and one caught as
        # `worker.crashed` is followed by `worker.stopped` but by no `worker.crash_loop`.
        lines = json_lines(output)
        by_event: dict[str, list[dict[str, Any]]] = {}
        for line in lines:
            by_event.setdefault(line["event"], []).append(line)
        counted = tuple(
            len(by_event.get(event, []))
            for event in (
                "worker.crash_loop",
                "task.crashed",
                "worker.crashed",
                "process.uncaught_exception",
            )
        )
        assert counted == (1, 3, 0, 0), seen
        trip = by_event["worker.crash_loop"][0]
        trip_ok = (
            trip["level"] == "critical"
            and trip.get("worker_id") == failed[0].claimed_by
            and trip.get("consecutive_crashes") == 3
            and "the last 3 runs in a row crashed" in trip.get("error", "")
            and "not claiming any more tasks" in trip.get("error", "")
            and "exception" not in trip
        )
        assert trip_ok
        crashes = by_event["task.crashed"]
        same_tasks = sorted(c.get("task_id", "") for c in crashes) == sorted(
            str(t.id) for t in failed
        )
        assert same_tasks
        with_cause = sum("ScriptExhausted" in c.get("exception", "") for c in crashes)
        assert with_cause == 3
        # The module's name, although `python -m` runs it as `__main__`.
        named = sum(line.get("logger") == "warden.core.worker" for line in [trip, *crashes])
        assert named == 4
        last_worker_event = [e["event"] for e in lines if e["event"].startswith("worker.")][-1]
        assert last_worker_event == "worker.stopped"
        for task_id in task_ids:
            assert _containers_for(task_id) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)
        log_file.close()
        for task_id in task_ids:
            for stray in client.containers.list(
                all=True, filters={"label": f"warden.task={task_id}"}
            ):
                stray.remove(force=True)
            await asyncio.to_thread(discard_workspace_volume, str(task_id))
