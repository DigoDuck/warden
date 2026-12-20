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

import pytest
from cryptography.hazmat.primitives import serialization

from tests import fake_secrets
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


def test_the_worker_refuses_to_start_with_anthropic_and_no_key(
    keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    code, out = _run_worker(
        keys, tmp_path, {"WARDEN_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": ""}
    )
    assert code != 0
    assert "ANTHROPIC_API_KEY is not set" in out
    assert "waiting for tasks" not in out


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
    assert code != 0
    assert "claude-not-priced" in out
    assert key not in out
    assert "waiting for tasks" not in out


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
    assert code != 0
    assert (
        "--script replays a FakeProvider script and needs WARDEN_PROVIDER=fake (got anthropic)"
        in out
    )


def test_the_worker_announces_its_provider(keys: KeyPair, tmp_path: pathlib.Path) -> None:
    env = {
        **os.environ,
        "DATABASE_URL": _closed_port_url(),
        "JWT_PRIVATE_KEY_PATH": str(_write_key(keys, tmp_path)),
        "WARDEN_PROVIDER": "fake",
        "WARDEN_DAILY_SPEND_CAP_USD": "3.50",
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
    # readline() blocks, and a worker that runs but never prints the line (text renamed, print
    # dropped) would block it forever. The timer kills the process after 30 s, which closes the
    # pipe: readline() then returns "" and the assertion below fails cleanly instead of hanging.
    watchdog = threading.Timer(30, proc.kill)
    watchdog.start()
    try:
        assert proc.stdout is not None
        line = ""
        while True:
            line = proc.stdout.readline()
            if not line or "waiting for tasks" in line:
                break
        assert "waiting for tasks" in line, f"never announced; last line: {line!r}"
        assert "provider=fake" in line
        assert "spend cap US$ 3.50" in line
    finally:
        watchdog.cancel()
        proc.kill()
        proc.communicate()
