"""The week 8 criterion, with nothing simulated: the primary's URL is wrong, and a real worker
process finishes its tasks on the fallback (ADR-011).

One task is enough to open the circuit, because the planner, the agent and the reviewer each make
a call with no history. The second task then proves the breaker outlives a task: the same process
does not ask the dead provider again.
"""

import json
import os
import pathlib
import subprocess
import sys
import uuid

import pytest
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.anthropic_stub import AnthropicStub, StubReply, stub_worker_env
from tests.test_openai_compat import _body, _call
from tests.test_provider_error_worker import (
    BACKEND_DIR,
    _read_log,
    _wait_until,
    docker_available,  # noqa: F401  (fixture)
    empty_queue,  # noqa: F401  (autouse fixture)
)
from tests.test_resilient_provider import closed_port  # noqa: F401  (fixture)
from warden.core import queue
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, User

pytestmark = pytest.mark.sandbox


def _reply(tool: str, **arguments: object) -> StubReply:
    return StubReply(200, _body(tool_calls=[_call(tool, json.dumps(arguments))]))


async def test_a_worker_whose_primary_is_gone_finishes_on_the_fallback(
    docker_available: None,  # noqa: F811
    closed_port: str,  # noqa: F811
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
) -> None:
    one_task = [
        _reply("submit_plan", steps=["read"], likely_files=[], risks=[], tests_to_add=[]),
        _reply("finish", summary="done"),
        _reply("submit_verdict", passed=True, findings=[]),
    ]
    fallback = AnthropicStub(one_task * 2)
    user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
    session.add(user)
    await session.flush()
    task_ids = [
        (
            await queue.enqueue(
                session, user_id=user.id, spec=f"probe {n}", idempotency_key=str(uuid.uuid4())
            )
        ).id
        for n in range(2)
    ]
    await session.commit()

    key_path = tmp_path / "jwt-private.pem"
    key_path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    log_path = tmp_path / "worker.log"
    with fallback.serve() as fallback_url, log_path.open("wb") as log_file:
        proc = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "warden.core.worker"],
            cwd=str(BACKEND_DIR),
            env={
                **os.environ,
                **stub_worker_env(closed_port),
                "WARDEN_FALLBACK_PROVIDER": "openai_compat",
                "WARDEN_FALLBACK_MODEL": "qwen2.5-coder:7b",
                "WARDEN_OPENAI_BASE_URL": f"{fallback_url}/v1",
                "WARDEN_OPENAI_INPUT_USD_PER_MTOK": "1",
                "WARDEN_OPENAI_OUTPUT_USD_PER_MTOK": "10",
                "JWT_PRIVATE_KEY_PATH": str(key_path),
                "GITHUB_TOKEN": "",
            },
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        try:
            terminal = frozenset({"SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED"})
            for task_id in task_ids:
                assert (
                    await _wait_until(session, proc, log_path, task_id, terminal, 240)
                    == "SUCCEEDED"
                ), _read_log(log_path)[-2000:]
        finally:
            proc.terminate()
            proc.wait(timeout=60)

    async def rows(task_id: uuid.UUID) -> list[tuple[str, str, str | None, int]]:
        found = await session.scalars(
            select(ModelCall).where(ModelCall.task_id == task_id).order_by(ModelCall.created_at)
        )
        return [(r.purpose, r.provider, r.fallback_from, r.retries) for r in found]

    purposes = ("planner", "agent", "reviewer")
    # Each failed attempt is on record with the two retries the SDK spent on it.
    assert await rows(task_ids[0]) == [
        row
        for purpose in purposes
        for row in (
            (purpose, "anthropic", None, 2),
            (purpose, "openai_compat", "anthropic", 0),
        )
    ]
    # The circuit is open: nothing was tried, and the rows still say who should have answered.
    assert await rows(task_ids[1]) == [
        (purpose, "openai_compat", "anthropic", 0) for purpose in purposes
    ]
    assert len(fallback.requests) == 6
    assert "circuit open" in _read_log(log_path)
