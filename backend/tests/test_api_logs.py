"""What the API process writes: a real uvicorn, started the way Compose starts it.

No Postgres and no Docker: the health check needs neither, and the database URL points at a
loopback port nobody listens on.
"""

import contextlib
import http.client
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request

import pytest
from cryptography.hazmat.primitives import serialization

from tests import fake_secrets
from tests.logs_support import event_counts, json_lines
from warden.identity.jwt import KeyPair

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]
# urllib, not httpx: httpx logs each request URL, and pytest would print it (with the planted
# query string) on a failure. No proxy: the server is on loopback.
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _status(url: str) -> int | None:
    __tracebackhide__ = True  # the URL may carry the planted value
    # HTTPException is not an OSError, and a traceback through here would show `url`.
    with (
        contextlib.suppress(OSError, http.client.HTTPException),
        _HTTP.open(url, timeout=5) as response,
    ):
        return int(response.status)
    return None


def test_the_api_process_logs_json_and_redacts_the_query_string(
    keys: KeyPair, tmp_path: pathlib.Path
) -> None:
    key_path = tmp_path / "jwt-private.pem"
    key_path.write_bytes(
        keys.private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    port = _free_port()
    env = {
        **os.environ,
        "DATABASE_URL": f"postgresql+asyncpg://warden:warden@127.0.0.1:{_free_port()}/warden",
        "JWT_PRIVATE_KEY_PATH": str(key_path),
        "WARDEN_PROVIDER": "fake",
        "ANTHROPIC_API_KEY": "",
        "GITHUB_TOKEN": "",
        "WARDEN_LOG_LEVEL": "INFO",
    }
    health = f"http://127.0.0.1:{port}/healthz"
    out_path, err_path = tmp_path / "api.out", tmp_path / "api.err"
    # Files, never pipes: nobody would drain them while the server runs.
    with out_path.open("wb") as out_file, err_path.open("wb") as err_file:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "warden.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=out_file,
            stderr=err_file,
        )
        try:
            deadline = time.monotonic() + 30
            status = None
            while status != 200 and proc.poll() is None and time.monotonic() < deadline:
                status = _status(health)
                if status != 200:
                    time.sleep(0.1)
            if status != 200:
                pytest.fail(f"the API never answered /healthz (exit code {proc.poll()})")
            probe_status = _status(f"{health}?probe={fake_secrets.github_pat()}")
            proc.terminate()
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)

    assert probe_status == 200
    out = out_path.read_text(encoding="utf-8", errors="replace")
    err = err_path.read_text(encoding="utf-8", errors="replace")
    leaks = (out + err).count(fake_secrets.github_pat())
    assert leaks == 0, f"{leaks} planted value(s): {event_counts(out + err)}"
    lines = [*json_lines(out), *json_lines(err)]
    access = [
        line
        for line in lines
        if line.get("logger") == "uvicorn.access" and "probe=[redacted]" in line["event"]
    ]
    started = [
        line
        for line in lines
        if line.get("logger") == "uvicorn.error" and "Application startup complete" in line["event"]
    ]
    counted = (len(access), len(started))
    assert counted == (1, 1), event_counts(out + err)
