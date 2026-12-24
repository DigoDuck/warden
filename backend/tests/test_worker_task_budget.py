"""The worker's per-task spend ceiling comes from WARDEN_TASK_MAX_USD (ADR-038).

Before this, a worker started by `python -m warden.core.worker` always ran with the loop's own
default (`Budget().max_usd`, US$ 0.25) and nothing could raise it: the API only ever narrows the
worker's ceiling. The first real `coding_v1` run measured the agent phase at US$ 0.20 to US$ 0.45
per task, so the shipped stack ended real coding tasks BUDGET_EXCEEDED.

The process test starts a real worker against a real `anthropic` SDK client pointed at a scripted
HTTP server on 127.0.0.1. The spend is real arithmetic: the stub reports token usage and the
worker prices it with `providers/pricing.py`, exactly as it prices the real API.
"""

import asyncio
import contextlib
import dataclasses
import os
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives import serialization
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.anthropic_stub import AnthropicStub, message_reply, stub_worker_env
from tests.test_provider_error_worker import _wait_until
from warden.config import Settings
from warden.core import queue
from warden.core.events import read_events
from warden.core.loop import Budget
from warden.core.worker import TERMINAL_STATUSES, ceiling_from_settings
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, User
from warden.sandbox.docker import discard_workspace_volume

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]


def _from_environment() -> Settings:
    """Settings read from os.environ only (monkeypatched by the test), never from a `.env`."""
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_default_ceiling_is_one_dollar() -> None:
    # That this equals the ceiling coding_v1 is measured under is pinned where both sides
    # can be imported: evals/tests/test_coding_checks.py.
    assert Settings.model_fields["warden_task_max_usd"].default == Decimal("1.00")


def test_only_the_dollar_ceiling_differs_from_the_loops_own_defaults() -> None:
    # ADR-038 leaves iterations and the deadline alone on purpose. The process test below
    # makes a single agent call, so it could not tell if the entry point changed them.
    settings = Settings(_env_file=None, warden_task_max_usd=Decimal("0.40"))  # type: ignore[call-arg]
    assert ceiling_from_settings(settings) == dataclasses.replace(Budget(), max_usd=Decimal("0.40"))


def test_the_ceiling_is_read_from_the_environment_as_a_decimal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WARDEN_TASK_MAX_USD", "0.40")
    settings = _from_environment()
    assert settings.warden_task_max_usd == Decimal("0.40")
    assert isinstance(settings.warden_task_max_usd, Decimal)


@pytest.mark.parametrize("raw", ["0", "-0.01", "NaN", "Infinity"])
def test_a_ceiling_that_could_never_stop_a_task_or_never_let_one_run_is_refused(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    # NaN and Infinity: `spent > ceiling` is always false, i.e. no ceiling at all. Zero and
    # negative: every paid call is already over it. The kill switch is the daily cap, not this.
    monkeypatch.setenv("WARDEN_TASK_MAX_USD", raw)
    with pytest.raises(ValidationError):
        _from_environment()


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


@pytest.fixture
async def empty_queue(session: AsyncSession) -> AsyncIterator[None]:
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()
    yield
    await session.execute(text("TRUNCATE tasks, users CASCADE"))
    await session.commit()


# One planner call and one agent call (100 input tokens each), then the reviewer. At
# claude-opus-5-5's US$ 20 per million output tokens, the agent call below costs
# `agent_output_tokens * 0.00002` plus US$ 0.0004 of input, and the planner US$ 0.0014.
@pytest.mark.sandbox
@pytest.mark.parametrize(
    ("ceiling", "agent_output_tokens", "expected_status", "expected_requests"),
    [
        # Spends US$ 0.3018: over the old hard-coded US$ 0.25, under the configured US$ 1.00.
        pytest.param("1.00", 15_000, "SUCCEEDED", 3, id="raised-ceiling-lets-the-task-finish"),
        # Spends US$ 0.1518: under the old US$ 0.25, over the configured US$ 0.10.
        pytest.param("0.10", 7_500, "BUDGET_EXCEEDED", 2, id="lowered-ceiling-stops-the-task"),
    ],
)
async def test_a_real_worker_enforces_the_ceiling_it_was_configured_with(
    docker_available: None,
    empty_queue: None,
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    ceiling: str,
    agent_output_tokens: int,
    expected_status: str,
    expected_requests: int,
) -> None:
    import docker as docker_sdk

    plan = message_reply(
        tool="submit_plan",
        arguments={"steps": ["read"], "likely_files": [], "risks": [], "tests_to_add": []},
    )
    finish = message_reply(
        tool="finish", arguments={"summary": "done"}, output_tokens=agent_output_tokens
    )
    verdict = message_reply(tool="submit_verdict", arguments={"passed": True, "findings": []})
    stub = AnthropicStub([plan, finish, verdict])

    with stub.serve() as base_url:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
        session.add(user)
        await session.flush()
        task = await queue.enqueue(
            session,
            user_id=user.id,
            spec="task budget probe",
            idempotency_key=str(uuid.uuid4()),
        )
        await session.commit()
        task_id = task.id

        key_path = tmp_path / "jwt-private.pem"
        key_path.write_bytes(
            keys.private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        env = {
            **stub_worker_env(base_url),
            "JWT_PRIVATE_KEY_PATH": str(key_path),
            "GITHUB_TOKEN": "",
            "WARDEN_TASK_MAX_USD": ceiling,
        }

        client = docker_sdk.from_env()
        label = {"label": f"warden.task={task_id}"}

        async def containers_left(seconds: float, *, remove: bool = False) -> int:
            """How many of this task's containers still exist once `seconds` have passed
            or none is left, whichever comes first."""
            deadline = asyncio.get_running_loop().time() + seconds
            # The low-level call: one request that returns ids. `client.containers.list` lists
            # and then inspects each container, and the worker removing one in between turns
            # that second request into a 404.
            while left := client.api.containers(all=True, filters=label):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                for stray in left if remove else ():
                    # Docker answers 409 while a removal is already in progress, 404 after it.
                    with contextlib.suppress(docker_sdk.errors.APIError):
                        client.api.remove_container(stray["Id"], force=True)
                await asyncio.sleep(0.5)
            return len(left)

        # A file, not a pipe: see test_provider_error_worker.py for why a pipe nobody reads
        # can freeze the worker on Windows.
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
            status = await _wait_until(session, proc, log_path, task_id, TERMINAL_STATUSES, 240)
            assert status == expected_status

            session.expire_all()
            spent = await session.scalar(
                select(ModelCall.cost_usd)
                .where(ModelCall.task_id == task_id, ModelCall.purpose == "agent")
                .limit(1)
            )
            # The call was billed in full either way: the ceiling stops the NEXT call, it
            # never un-spends this one.
            assert spent == Decimal(agent_output_tokens) * Decimal("0.00002") + Decimal("0.0004")
            # Planner and agent always; the reviewer only when the task was allowed to go on.
            assert len(stub.requests) == expected_requests

            finished = next(
                e for e in await read_events(session, task_id) if e.type == "task.finished"
            )
            # Read before the rollback: it expires the row, and a later attribute access
            # would be a lazy load outside the async context.
            reason = finished.payload.get("reason")
            await session.rollback()
            if expected_status == "BUDGET_EXCEEDED":
                # The reason names the configured ceiling, not the loop's default.
                assert reason is not None and reason.endswith(f"over the {ceiling} ceiling")

            # The worker destroys its sandbox after the status is written, so the status
            # alone says nothing about the container. Counted here, while the worker is
            # still alive to do it: stopping the worker first would race its own cleanup.
            assert await containers_left(60) == 0
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=15)
            log_file.close()
            # Does something only when an assertion above failed and the worker was stopped
            # before its own cleanup. The volume cannot go while a container holds it.
            await containers_left(30, remove=True)
            await asyncio.to_thread(discard_workspace_volume, str(task_id))
