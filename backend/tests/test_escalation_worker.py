"""Cheap first through a real worker process: which model each request really asked for.

The first task's review rejects it; the same worker then claims the escalation on its own.
"""

import os
import pathlib
import subprocess
import sys
import uuid

import pytest
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.anthropic_stub import AnthropicStub, message_reply, stub_worker_env
from tests.test_provider_error_worker import (
    BACKEND_DIR,
    _read_log,
    _wait_until,
    docker_available,  # noqa: F401  (fixture)
    empty_queue,  # noqa: F401  (autouse fixture)
)
from warden.core import queue
from warden.identity.jwt import KeyPair
from warden.models import Task, User

pytestmark = pytest.mark.sandbox


async def test_the_cheap_model_goes_first_and_the_strong_one_reviews_and_follows(
    docker_available: None,  # noqa: F811
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
) -> None:
    plan = message_reply(
        tool="submit_plan",
        arguments={"steps": ["read"], "likely_files": [], "risks": [], "tests_to_add": []},
    )
    finish = message_reply(tool="finish", arguments={"summary": "done"})

    def verdict(passed: bool) -> object:
        return message_reply(tool="submit_verdict", arguments={"passed": passed, "findings": []})

    stub = AnthropicStub([plan, finish, verdict(False), plan, finish, verdict(True)])  # type: ignore[list-item]
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    first = await queue.enqueue(
        session,
        user_id=user.id,
        spec="Delete a widget",
        idempotency_key=str(uuid.uuid4()),
        routing_strategy="cheap_first_escalate",
    )
    await session.commit()
    first_id = first.id

    key_path = tmp_path / "jwt-private.pem"
    key_path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    log_path = tmp_path / "worker.log"
    terminal = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"})
    with stub.serve() as url, log_path.open("wb") as log_file:
        proc = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "warden.core.worker"],
            cwd=str(BACKEND_DIR),
            env={
                **os.environ,
                **stub_worker_env(url),
                "JWT_PRIVATE_KEY_PATH": str(key_path),
                "GITHUB_TOKEN": "",
            },
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            assert (
                await _wait_until(session, proc, log_path, first_id, terminal, 240) == "FAILED"
            ), _read_log(log_path)[-2000:]
            second_id = await session.scalar(select(Task.id).where(Task.escalated_from == first_id))
            await session.rollback()
            assert second_id is not None
            assert (
                await _wait_until(session, proc, log_path, second_id, terminal, 240) == "SUCCEEDED"
            ), _read_log(log_path)[-2000:]
        finally:
            proc.terminate()
            proc.wait(timeout=60)

    cheap, strong = "claude-haiku-4-5", "claude-opus-5-5"
    # Planner and agent on the routed model, the reviewer always on the strong one.
    assert [r["model"] for r in stub.requests] == [cheap, cheap, strong, strong, strong, strong]
    assert ["output_config" in r for r in stub.requests] == [False, False, True, True, True, True]
