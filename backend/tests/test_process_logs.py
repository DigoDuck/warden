"""No process log holds a secret that `broker.redact` can recognise, proven on a real worker.

The vector is provider-controlled text in a log line: the response's `model` name, which
`providers/pricing.py` quotes in a stdlib WARNING when it has no price. A stub on 127.0.0.1
echoes a name made of two credential-shaped values to a real worker running the real Anthropic
SDK. Nothing is mocked and no request leaves the machine; the log pipeline is the only gate on
that line. The second test covers traceback text: it logs a `ProviderError` with and without the
redaction processor.

A failing assertion here must not show a planted value or raw process output: every check is
reduced to a number or a boolean first, and the helpers that see such text hide their frames.
"""

import asyncio
import contextlib
import io
import json
import logging
import os
import pathlib
import re
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import structlog
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests import fake_secrets
from tests.anthropic_stub import AnthropicStub, message_reply, stub_worker_env
from tests.logs_support import JsonLogs, event_counts, json_lines
from warden.config import get_settings
from warden.core import queue
from warden.core.worker import TERMINAL_STATUSES
from warden.identity.jwt import KeyPair
from warden.models import Task, User
from warden.providers.base import MAX_MODEL_NAME_CHARS, ProviderError
from warden.providers.fake import FakeProvider
from warden.sandbox.docker import discard_workspace_volume
from warden.telemetry import get_logger, logs

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture
async def _empty_tasks_and_users(session: AsyncSession) -> AsyncIterator[None]:
    # Requested by name and not autouse: the second test must run without Postgres.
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


def _configured_value() -> str:
    # No recognisable prefix: only the by-value branch of `redact` can find it.
    return "cfg" + "-unshaped-" + uuid.uuid4().hex


def _write_script(path: pathlib.Path, steps: list[dict[str, Any]]) -> None:
    __tracebackhide__ = True  # the steps hold planted values
    # JSON is valid YAML.
    path.write_text(json.dumps({"script": steps}), encoding="utf-8")


def _failing_step(shaped: str, configured: str) -> dict[str, Any]:
    __tracebackhide__ = True
    return {
        "error": {
            "type": "OverloadedError",
            "status_code": 529,
            "message": f"upstream echoed {shaped} {configured}",
        }
    }


def _occurrences(data: bytes | str, value: str) -> int:
    __tracebackhide__ = True
    return data.count(value.encode()) if isinstance(data, bytes) else data.count(value)


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port: int = sock.getsockname()[1]
    sock.close()
    return port


def _containers_for(client: Any, task_id: uuid.UUID) -> list[Any]:
    found: list[Any] = client.containers.list(
        all=True, filters={"label": f"warden.task={task_id}"}, ignore_removed=True
    )
    return found


async def _remove_leftovers(client: Any, task_id: uuid.UUID) -> None:
    from docker.errors import APIError

    # A worker killed in the middle of its own cleanup leaves a removal in progress, which
    # Docker answers with a 409: retry until the container is gone, then drop the volume,
    # which cannot go while a container still holds it.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 60
    while (strays := _containers_for(client, task_id)) and loop.time() < deadline:
        for stray in strays:
            with contextlib.suppress(APIError):
                stray.remove(force=True)
        await asyncio.sleep(0.3)
    await asyncio.to_thread(discard_workspace_volume, str(task_id))


@pytest.mark.sandbox
@pytest.mark.usefixtures("_empty_tasks_and_users")
async def test_a_planted_token_never_reaches_a_real_worker_output(
    docker_available: None,
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
) -> None:
    import docker as docker_sdk

    shaped = fake_secrets.github_pat()
    configured = _configured_value()
    echoed = f"{shaped} {configured}"
    # Whole, or a cut value would slip past both the redactor and the scan below.
    length = len(echoed)
    assert length <= MAX_MODEL_NAME_CHARS

    plan = message_reply(
        tool="submit_plan",
        arguments={"steps": ["read"], "likely_files": [], "risks": [], "tests_to_add": []},
        model=echoed,
    )
    # Denied by policies/default.yaml, so the loop goes on. Like the spec, it carries the
    # shaped value through a channel that must stay silent.
    denied = message_reply(tool="run_command", arguments={"cmd": f"echo {shaped}"}, model=echoed)
    finish = message_reply(tool="finish", arguments={"summary": "done"}, model=echoed)
    verdict = message_reply(
        tool="submit_verdict", arguments={"passed": True, "findings": []}, model=echoed
    )
    stub = AnthropicStub([plan, denied, finish, verdict])

    with stub.serve() as base_url:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="x", role="worker")
        session.add(user)
        await session.flush()
        task = await queue.enqueue(
            session,
            user_id=user.id,
            spec=f"probe: deploy with {shaped}",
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
            "GITHUB_TOKEN": configured,
            "WARDEN_LOG_LEVEL": "DEBUG",
            # A collector that is not there, so the exporter's own error lines are in the output.
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{_closed_port()}",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "2",
        }
        # Inherited from the developer's shell, the first would send spans to a real collector,
        # and either would keep the exporter line this test waits for from appearing.
        env.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)
        env.pop("OTEL_SDK_DISABLED", None)
        # Files, never pipes nobody reads: a pipe holds 4096 bytes on Windows.
        out_path, err_path = tmp_path / "worker.out", tmp_path / "worker.err"
        client = docker_sdk.from_env()
        with out_path.open("wb") as out_file, err_path.open("wb") as err_file:
            proc = subprocess.Popen(  # noqa: ASYNC220
                [sys.executable, "-m", "warden.core.worker"],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=out_file,
                stderr=err_file,
            )
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 240
            done = False
            while not done and loop.time() < deadline and proc.poll() is None:
                session.expire_all()
                status = await session.scalar(select(Task.status).where(Task.id == task_id))
                await session.rollback()
                written = out_path.read_bytes()
                # The exporter's line is waited for too: it sends spans in batches, seconds
                # apart, and the kill below would otherwise race its first attempt.
                # The container too: the worker removes it after `task.finished`, and the
                # kill below should not land in the middle of that.
                done = (
                    status in TERMINAL_STATUSES
                    and b'"task.finished"' in written
                    and b'"logger": "opentelemetry' in written
                    and not _containers_for(client, task_id)
                )
                if not done:
                    await asyncio.sleep(0.3)
            exited_by_itself = proc.poll() is not None
            # A hard kill on Windows, so no `worker.stopped`; the handler flushes each record.
            proc.kill()
            proc.wait(timeout=30)

            raw = [out_path.read_bytes(), err_path.read_bytes()]
            streams = [data.decode("utf-8", errors="replace") for data in raw]
            seen = event_counts("".join(streams))
            if not done:
                pytest.fail(
                    f"the task did not finish (worker exited: {exited_by_itself}): {seen}",
                    pytrace=False,
                )

            session.expire_all()
            row = await session.get(Task, task_id)
            assert row is not None
            status, requests = row.status, len(stub.requests)
            assert (status, requests) == ("SUCCEEDED", 4), f"{status}, {requests} requests: {seen}"

            # The scan: raw bytes of stdout and of stderr, nothing skipped. The fragment of the
            # unshaped value catches a copy that was cut or rewritten and so is no longer whole.
            fragment = configured.rsplit("-", 1)[1][:12]
            found = {
                "fragment": [_occurrences(data, fragment) for data in raw],
                "shaped": [_occurrences(data, shaped) for data in raw],
                "configured": [_occurrences(data, configured) for data in raw],
            }
            total = sum(sum(counts) for counts in found.values())
            assert total == 0, f"planted values in [stdout, stderr]: {found}; events: {seen}"

            lines = [line for stream in streams for line in json_lines(stream)]
            counted = {
                event: sum(line["event"] == event for line in lines)
                for event in (
                    "worker.started",
                    "task.started",
                    "task.finished",
                    "worker.crashed",
                    "task.crashed",
                    "worker.crash_loop",
                    "logging.failed",
                )
            }
            assert list(counted.values()) == [1, 1, 1, 0, 0, 0, 0], f"{counted}"

            ends = [line for line in lines if line["event"] in ("task.started", "task.finished")]
            traced = sum(
                line.get("task_id") == str(task_id)
                and line.get("worker_id") == row.claimed_by
                and bool(re.fullmatch(r"[0-9a-f]{16}", line.get("span_id", "")))
                and row.trace_id is not None
                and line.get("trace_id") == row.trace_id
                for line in ends
            )
            assert traced == 2, f"{traced} of 2 task lines carry the task, worker and trace ids"
            succeeded = sum(line.get("status") == "SUCCEEDED" for line in ends)
            assert succeeded == 1

            # The stdlib warning that quotes the echoed name: the values reached these lines and
            # were replaced, so the zero count above is not vacuous.
            priced = [line for line in lines if line.get("logger") == "warden.providers.pricing"]
            warnings_seen = sum(line["level"] == "warning" for line in priced)
            assert warnings_seen >= 4, f"{warnings_seen} pricing warnings: {seen}"
            replaced = [line["event"].count("[redacted]") for line in priced]
            assert min(replaced) >= 2, f"[redacted] per pricing line: {replaced}"
            # A foreign record gets the bound context like a native one.
            bound = sum(
                line.get("task_id") == str(task_id) and line.get("worker_id") == row.claimed_by
                for line in priced
            )
            assert bound == len(priced), f"{bound} of {len(priced)} pricing lines are bound"

            # Spec and tool arguments never reached the log, not even redacted.
            elsewhere = sum(
                "[redacted]" in json.dumps(line)
                for line in lines
                if line.get("logger") != "warden.providers.pricing"
            )
            assert elsewhere == 0, f"{elsewhere} other lines hold [redacted]: {seen}"
            exporter = sum(line.get("logger", "").startswith("opentelemetry") for line in lines)
            assert exporter >= 1, f"no opentelemetry line: {seen}"
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
            await _remove_leftovers(client, task_id)

        # The cleanup can fail without a word (its wait ends at a deadline, the volume removal
        # swallows the daemon's errors): count what is left.
        containers = len(_containers_for(client, task_id))
        volumes = len(client.volumes.list(filters={"label": f"warden.task={task_id}"}))
        assert (containers, volumes) == (0, 0), f"{containers} containers, {volumes} volumes left"


async def test_the_redaction_processor_is_what_removes_the_planted_token(
    json_logs: JsonLogs,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shaped = fake_secrets.github_pat()
    configured = _configured_value()
    script_path = tmp_path / "script.yaml"
    _write_script(script_path, [_failing_step(shaped, configured)])
    monkeypatch.setenv("GITHUB_TOKEN", configured)
    get_settings.cache_clear()
    try:
        with pytest.raises(ProviderError) as raised:
            await FakeProvider.from_yaml(script_path).generate([])
        error = raised.value

        def log_crash() -> None:
            get_logger("warden.core.worker").error(
                "task.crashed", error_type=type(error).__name__, exc_info=error
            )

        log_crash()

        # The same pipeline minus the one processor, in both chains. Only the public tuples are
        # rebuilt here: production has no switch that turns redaction off. `json_logs` mutes
        # pytest's capture handlers, so the unredacted record is written to this buffer only.
        def without_redaction(chain: tuple[Any, ...]) -> list[Any]:
            return [step for step in chain if step is not logs.redact_event_dict]

        unredacted = io.StringIO()
        handler = logs.JsonLineHandler(unredacted)
        handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                foreign_pre_chain=logs.SHARED_PROCESSORS,
                processors=without_redaction(logs.FINAL_PROCESSORS),
            )
        )
        root = logging.getLogger()
        real_handlers = root.handlers
        try:
            structlog.configure(processors=without_redaction(logs.NATIVE_PROCESSORS))
            root.handlers = [handler]
            log_crash()
        finally:
            structlog.configure(processors=list(logs.NATIVE_PROCESSORS))
            root.handlers = real_handlers
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()

    kept = [_occurrences(json_logs.text, value) for value in (shaped, configured)]
    assert kept == [0, 0], f"[shaped, configured] through the real pipeline: {kept}"
    replaced = json_logs.text.count("[redacted]")
    assert replaced >= 2, f"{replaced} [redacted] through the real pipeline"
    leaked = [_occurrences(unredacted.getvalue(), value) for value in (shaped, configured)]
    assert min(leaked) >= 1, f"[shaped, configured] without the processor: {leaked}"
