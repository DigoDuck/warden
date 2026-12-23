"""Pure budget-merge math (`core/worker.py::merge_budget`), and one end-to-end proof that
`Worker.run_once` actually uses it.

The merge is the one place a value that arrived over the API (`tasks.budget`, validated by
`api.schemas.BudgetIn` on the way in, but just JSONB once it is sitting in the column) gets
to change how much a run is allowed to spend. Everything below is checking the SECURITY
RULE from the spec: a task can only ever tighten the worker's own ceiling, never loosen it,
and a value that does not parse as a sane positive number must not crash the worker.
"""

import asyncio
import contextlib
import os
import pathlib
import socket
import time
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.logs_support import JsonLogs, event_counts
from warden.core import queue
from warden.core.loop import Budget
from warden.core.worker import (
    IDLE_POLL_SECONDS,
    Worker,
    discard_orphaned_workspace_volumes,
    merge_budget,
)
from warden.db import make_engine, make_session_factory
from warden.identity.jwt import KeyPair
from warden.models import Task, User
from warden.policy.engine import Effect, Policy, Rule
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.fake import FakeProvider, ScriptStep
from warden.sandbox.docker import workspace_volume_name

DEFAULT = Budget(max_iterations=10, max_usd=Decimal("0.25"), max_seconds=None)


# --- no override, or an override that widens instead of tightens ---------------------------


def test_an_empty_task_budget_keeps_the_worker_ceiling_untouched() -> None:
    assert merge_budget(DEFAULT, {}) == DEFAULT


@pytest.mark.parametrize("junk", [None, [], "not a dict", 42, True])
def test_a_task_budget_that_is_not_a_dict_is_ignored_not_a_crash(junk: object) -> None:
    """`tasks.budget` is JSONB: nothing at the database level stops a write that never went
    through `BudgetIn` from putting something other than an object in the column."""
    assert merge_budget(DEFAULT, junk) == DEFAULT


# --- max_iterations --------------------------------------------------------------------


def test_a_tighter_max_iterations_wins() -> None:
    assert merge_budget(DEFAULT, {"max_iterations": 3}).max_iterations == 3


def test_a_looser_max_iterations_is_ignored() -> None:
    assert merge_budget(DEFAULT, {"max_iterations": 999}).max_iterations == 10


@pytest.mark.parametrize("bad", [0, -1, "3", 3.5, True, None])
def test_an_invalid_max_iterations_falls_back_to_the_ceiling(bad: object) -> None:
    assert merge_budget(DEFAULT, {"max_iterations": bad}).max_iterations == 10


# --- max_usd -----------------------------------------------------------------------------


def test_a_tighter_max_usd_wins_and_comes_back_as_a_decimal() -> None:
    merged = merge_budget(DEFAULT, {"max_usd": 0.1})
    assert merged.max_usd == Decimal("0.1")
    assert isinstance(merged.max_usd, Decimal)


def test_a_looser_max_usd_is_ignored() -> None:
    assert merge_budget(DEFAULT, {"max_usd": 100}).max_usd == Decimal("0.25")


def test_a_max_usd_given_as_a_numeric_string_still_parses() -> None:
    """JSONB round-trips plain numbers as int/float, but nothing enforces that a future
    writer stuck to that; a numeric string should tighten just as well."""
    assert merge_budget(DEFAULT, {"max_usd": "0.05"}).max_usd == Decimal("0.05")


@pytest.mark.parametrize("bad", [0, -1, "not a number", float("inf"), float("nan"), True, None])
def test_an_invalid_max_usd_falls_back_to_the_ceiling(bad: object) -> None:
    assert merge_budget(DEFAULT, {"max_usd": bad}).max_usd == Decimal("0.25")


# --- max_seconds -------------------------------------------------------------------------


def test_a_task_deadline_tightens_an_unbounded_worker_ceiling() -> None:
    # DEFAULT.max_seconds is None (no deadline); a task-level value is still a tightening.
    assert merge_budget(DEFAULT, {"max_seconds": 30}).max_seconds == 30.0


def test_a_looser_task_deadline_is_ignored() -> None:
    bounded = Budget(max_seconds=60.0)
    assert merge_budget(bounded, {"max_seconds": 120}).max_seconds == 60.0


def test_a_tighter_task_deadline_wins_over_a_bounded_ceiling() -> None:
    bounded = Budget(max_seconds=60.0)
    assert merge_budget(bounded, {"max_seconds": 10}).max_seconds == 10.0


def test_a_missing_max_seconds_keeps_the_ceiling_including_when_it_is_none() -> None:
    assert merge_budget(DEFAULT, {"max_usd": 0.1}).max_seconds is None


@pytest.mark.parametrize("bad", [0, -1, "soon", True])
def test_an_invalid_max_seconds_falls_back_to_the_ceiling(bad: object) -> None:
    bounded = Budget(max_seconds=60.0)
    assert merge_budget(bounded, {"max_seconds": bad}).max_seconds == 60.0


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), 10**400])
def test_a_non_finite_or_unrepresentable_max_seconds_keeps_an_unbounded_ceiling(
    bad: object,
) -> None:
    """JSONB stores any numeric, and `json.loads` hands a 400-digit one back as a Python int
    that `float()` cannot represent: it must degrade to "not set" like any other bad value,
    not raise out of `Worker.run_once` and strand the claimed task RUNNING until its lease
    runs out, only for the next worker to claim it and crash the same way."""
    assert merge_budget(DEFAULT, {"max_seconds": bad}).max_seconds is None


# --- Worker.run_once wiring, end to end -----------------------------------------------------
#
# Needs a real container (`build_registry` gives the loop a real `list_files` tool bound to
# a real `Sandbox`, and `Worker.run_once` creates one unconditionally): marked `sandbox` and
# not run as part of this track's own verification, same convention as test_durability.py.
# The pure tests above are what this track ran and watched go red -> green; this one is
# reported instead of executed, per the wave's instructions, and the final verification
# pass (which owns the Docker tests on this machine right now) runs it for real.


@pytest.fixture(scope="session")
def docker_available() -> None:
    """Same skip-locally-fail-in-CI pattern as test_sandbox.py / test_durability.py."""
    import docker

    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001 - any failure to reach the daemon counts
        if os.environ.get("CI"):
            raise RuntimeError(f"CI requires a working Docker daemon: {exc}") from exc
        pytest.skip(f"Docker is not available on this machine: {exc}")


@pytest.fixture
async def _empty_tasks_and_users(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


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


@pytest.mark.sandbox
async def test_run_once_applies_the_tightened_per_task_budget(
    docker_available: None,
    _empty_tasks_and_users: None,
    session: AsyncSession,
    keys: KeyPair,
    session_factory: async_sessionmaker[AsyncSession],
    _repo_workspace: pathlib.Path,
) -> None:
    """Black-box, not a mock: a task whose stored `budget` tightens `max_iterations` to 1
    has to stop `TIMED_OUT` after exactly one iteration through a *real* `Worker.run_once`,
    even though the worker's own default ceiling (10) would happily run the second step
    below. If `merge_budget` were not wired into `run_once`, this same script would instead
    finish `SUCCEEDED` on its second turn.
    """
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    await queue.enqueue(
        session,
        user_id=user.id,
        spec="budget probe",
        idempotency_key=str(uuid.uuid4()),
        budget={"max_iterations": 1},
    )
    await session.commit()

    list_files = ProviderToolCall(id="c1", name="list_files", arguments={})
    finish = ProviderToolCall(id="c2", name="finish", arguments={"summary": "done"})

    def provider_factory() -> FakeProvider:
        return FakeProvider([ScriptStep(tool_calls=[list_files]), ScriptStep(tool_calls=[finish])])

    worker = Worker(session_factory, provider_factory, _allow_all(), _repo_workspace, keys)
    result = await worker.run_once()

    assert result is not None
    assert result.status == "TIMED_OUT"
    assert result.iterations == 1


# --- surviving the database being unreachable (ADR-025's worker-resilience item) ------------
#
# Seen for real when Docker Desktop restarts mid-poll: `run_forever`'s claim loop hit an
# unhandled asyncpg/OSError and the whole worker process died. Caused here, not simulated: the
# engine really points at a closed TCP port (bound, read back, then released, so nothing is
# listening there), so `queue.claim` really raises the same way a downed database would.


def _closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"postgresql+asyncpg://warden:warden@127.0.0.1:{port}/warden"


@pytest.mark.sandbox
async def test_run_forever_survives_the_database_being_unreachable(
    docker_available: None, keys: KeyPair, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = make_engine(_closed_port_url())
    sessions = make_session_factory(engine)
    worker = Worker(sessions, lambda: FakeProvider([]), _allow_all(), tmp_path, keys)

    # A spy, not a mock: the real claim still runs against the closed port and really fails.
    # It only records when each attempt started and ended, so the test can prove the worker
    # both kept polling after a failure and backed off between attempts instead of spinning.
    attempts: list[tuple[float, float]] = []
    real_claim = queue.claim

    async def timed_claim(*args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        try:
            return await real_claim(*args, **kwargs)
        finally:
            attempts.append((started, time.monotonic()))

    monkeypatch.setattr(queue, "claim", timed_claim)

    running = asyncio.create_task(worker.run_forever())
    try:
        # Two finished attempts, not a fixed sleep: a refused connection fails instantly on
        # Linux but takes ~2 s on Windows (loopback SYN retries), and a window shorter than
        # one attempt would pass without a single failure having been survived.
        async def two_attempts() -> None:
            while len(attempts) < 2:
                assert not running.done(), running.exception()
                await asyncio.sleep(0.05)

        await asyncio.wait_for(two_attempts(), timeout=20)
        assert not running.done()
        # The gap between one failed attempt ending and the next starting is the backoff. A
        # worker that retried immediately would show a gap of ~0 here, busy-looping against
        # a database that is down.
        gap = attempts[1][0] - attempts[0][1]
        assert gap >= IDLE_POLL_SECONDS * 0.5, f"retried after {gap:.3f}s: no backoff"
    finally:
        worker.stop()
        await asyncio.wait_for(running, timeout=10)
        await engine.dispose()


# --- the orphaned-workspace-volume janitor (maintenance track, item 2) ----------------------
#
# ADR-022's open item: cancelling a WAITING_APPROVAL task never runs Worker.run_once's own
# `finally` (there is no worker holding it), so its workspace volume is never discarded. Real
# Docker volumes, not a mock: whether a volume with a given label still exists afterward is
# exactly the fact this janitor exists to get right.


@pytest.mark.sandbox
async def test_the_janitor_discards_only_tasks_it_sees_terminal(
    docker_available: None,
    _empty_tasks_and_users: None,
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    json_logs: JsonLogs,
) -> None:
    import docker as docker_sdk

    client = docker_sdk.from_env()
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()

    def _task(status: str) -> Task:
        task = Task(
            user_id=user.id, spec="janitor probe", idempotency_key=str(uuid.uuid4()), status=status
        )
        session.add(task)
        return task

    terminal_task = _task("SUCCEEDED")
    live_task = _task("WAITING_APPROVAL")
    await session.commit()
    missing_task_id = uuid.uuid4()

    task_ids = [terminal_task.id, live_task.id, missing_task_id]
    volumes = [
        client.volumes.create(
            name=workspace_volume_name(str(tid)),
            labels={"warden.sandbox": "1", "warden.task": str(tid)},
        )
        for tid in task_ids
    ]
    # Hand-made, or written by something that is not Warden: must neither crash the sweep
    # nor be touched by it.
    volumes.append(
        client.volumes.create(
            name=f"warden-janitor-probe-{uuid.uuid4().hex[:8]}",
            labels={"warden.sandbox": "1", "warden.task": "not-a-uuid"},
        )
    )
    try:
        await discard_orphaned_workspace_volumes(session_factory)

        def exists(task_id: uuid.UUID) -> bool:
            return bool(client.volumes.list(filters={"label": f"warden.task={task_id}"}))

        assert not exists(terminal_task.id), "a terminal task's volume must be discarded"
        # One Docker daemon serves every database on the machine (dev, each WARDEN_TEST_DB):
        # "no row here" usually means "another database's task", maybe a paused one.
        assert exists(missing_task_id), "a task this database does not know is not ours"
        assert exists(live_task.id), "a WAITING_APPROVAL task's volume must survive a resume"
        assert client.volumes.list(filters={"label": "warden.task=not-a-uuid"})
        # By label: the daemon is shared and may hold other hand-made volumes.
        foreign = sum(
            line["event"] == "worker.janitor_foreign_volume" and line.get("label") == "not-a-uuid"
            for line in json_logs.lines()
        )
        assert foreign == 1, f"{foreign} lines: {event_counts(json_logs.text)}"
    finally:
        for volume in volumes:
            with contextlib.suppress(docker_sdk.errors.NotFound, docker_sdk.errors.APIError):
                volume.remove(force=True)


async def test_the_janitor_survives_an_unreachable_docker_daemon(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    json_logs: JsonLogs,
) -> None:
    """A Docker hiccup in the janitor must not kill the worker: `run_forever` calls it at
    start and every JANITOR_INTERVAL_SECONDS, so an idle worker that used to ride out a
    Docker Desktop restart would otherwise die at its next sweep.

    Caused, not simulated: DOCKER_HOST points at a closed port, so the daemon is really
    unreachable. docker-py raises a bare `DockerException` there, which is not an `OSError`.
    """
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")
    escaped: Exception | None = None
    try:
        await discard_orphaned_workspace_volumes(session_factory)
    except Exception as exc:
        escaped = exc
    assert escaped is None, f"the janitor let {escaped!r} escape; run_forever dies with it"
    failures = [line for line in json_logs.lines() if line["event"] == "worker.janitor_failed"]
    reported = [(line.get("stage"), bool(line.get("error_type"))) for line in failures]
    assert reported == [("list_volumes", True)], f"{event_counts(json_logs.text)}"
