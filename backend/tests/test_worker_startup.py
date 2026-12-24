"""The worker process entry point refuses to start with a provider it cannot run safely.

Real `python -m warden.core.worker` subprocesses. DATABASE_URL points at a closed loopback port
so a worker that wrongly starts cannot touch anything; no Postgres and no Docker are needed.
"""

import os
import pathlib
import socket
import subprocess
import sys
import threading
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization

from tests import fake_secrets
from tests.logs_support import json_lines
from warden.identity.jwt import KeyPair

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
DEMO_SCRIPT = BACKEND_DIR.parent / "examples" / "demo-script.yaml"


def _closed_port_url() -> str:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"postgresql+asyncpg://warden:warden@127.0.0.1:{port}/warden"


def _write_key(keys: KeyPair, tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / "jwt-private.pem"
    path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return path


def _run_worker(
    keys: KeyPair, tmp_path: pathlib.Path, overrides: dict[str, str], *args: str
) -> tuple[int, str]:
    # The signing key path points at a file that does not exist: the provider checks must run
    # BEFORE load_keys (plan D3), so a refusal message is only possible if they do. If load_keys
    # ever ran first, the output would be its "run make keys" error and these tests would fail.
    env = {
        **os.environ,
        "DATABASE_URL": _closed_port_url(),
        "JWT_PRIVATE_KEY_PATH": str(tmp_path / "does-not-exist.pem"),
        **overrides,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "warden.core.worker", *args],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        out, _ = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        pytest.fail("worker kept running instead of refusing to start")
    return proc.returncode, out


def _assert_refused(code: int, out: str, message: str) -> None:
    """Exit 1, one `worker.config_invalid` holding `message`, and no `worker.started`."""
    __tracebackhide__ = True  # pytest prints a failing frame's arguments: here, the output
    lines = json_lines(out)
    refusals: list[dict[str, Any]] = [
        line for line in lines if line["event"] == "worker.config_invalid"
    ]
    started = sum(line["event"] == "worker.started" for line in lines)
    counts = (code, len(refusals), started)
    assert counts == (1, 1, 0)
    fields_ok = refusals[0]["level"] == "error" and message in refusals[0].get("error", "")
    assert fields_ok, f"the refusal does not say: {message}"


def test_the_worker_refuses_to_start_with_anthropic_and_no_key(
    keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    code, out = _run_worker(
        keys, tmp_path, {"WARDEN_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": ""}
    )
    _assert_refused(code, out, "ANTHROPIC_API_KEY is not set")


def test_the_worker_refuses_an_unpriced_model(keys: KeyPair, tmp_path: pathlib.Path) -> None:
    key = fake_secrets.anthropic_key()
    code, out = _run_worker(
        keys,
        tmp_path,
        {
            "WARDEN_PROVIDER": "anthropic",
            "ANTHROPIC_API_KEY": key,
            "WARDEN_MODEL": "claude-not-priced",
        },
    )
    _assert_refused(code, out, "claude-not-priced")
    leaked = out.count(key)
    assert leaked == 0


def test_the_worker_refuses_a_script_with_a_real_provider(
    keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    code, out = _run_worker(
        keys,
        tmp_path,
        {"WARDEN_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": fake_secrets.anthropic_key()},
        "--script",
        str(DEMO_SCRIPT),
    )
    _assert_refused(
        code,
        out,
        "--script replays a FakeProvider script and needs WARDEN_PROVIDER=fake (got anthropic)",
    )


def test_the_worker_announces_its_provider(keys: KeyPair, tmp_path: pathlib.Path) -> None:
    env = {
        **os.environ,
        "DATABASE_URL": _closed_port_url(),
        "JWT_PRIVATE_KEY_PATH": str(_write_key(keys, tmp_path)),
        "WARDEN_PROVIDER": "fake",
        "WARDEN_DAILY_SPEND_CAP_USD": "3.50",
        "WARDEN_TASK_MAX_USD": "0.40",
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "warden.core.worker"],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    # readline() blocks, and a worker that runs but never logs the line (event renamed, call
    # dropped) would block it forever. The timer kills the process after 30 s, which closes the
    # pipe: readline() then returns "" and the assertion below fails cleanly instead of hanging.
    watchdog = threading.Timer(30, proc.kill)
    watchdog.start()
    try:
        assert proc.stdout is not None
        read: list[str] = []
        while True:
            line = proc.stdout.readline()
            read.append(line)
            if not line or "worker.started" in line:
                break
        announced = "worker.started" in read[-1]
        assert announced, f"never announced; {len(read) - 1} lines read"
        started = json_lines("".join(read))[-1]
        fields_ok = (
            started["event"] == "worker.started"
            and started["level"] == "info"
            and started.get("logger") == "warden.core.worker"
            and started.get("provider") == "fake"
            and started.get("spend_cap_usd") == "3.50"
            and started.get("task_max_usd") == "0.40"
            and bool(started.get("worker_id"))
            and "model" not in started
        )
        assert fields_ok
    finally:
        watchdog.cancel()
        proc.kill()
        proc.communicate()
