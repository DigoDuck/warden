"""The real `anthropic` SDK over a scripted HTTP transport.

Test infrastructure for ADR-035. The SDK's own request building, retry loop and status-to-exception
mapping all run; only the network is replaced, either by an in-memory `httpx2.MockTransport` or by
a tiny HTTP server on 127.0.0.1. Nothing here can reach anything else, and the key is the fake one
from `tests/fake_secrets.py`, never read from the environment.
"""

import json
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic

from tests import fake_secrets
from tests.conftest import TEST_DB
from warden.config import get_settings
from warden.db import with_database

# An echoed name with no price, on purpose (D7): it exercises the billed-model fallback.
STUB_MODEL = "claude-opus-5-5-20261231"


def stub_worker_env(base_url: str) -> dict[str, str]:
    """The environment of a worker process that runs the Anthropic provider against the stub at
    `base_url`. The caller adds the key path and the GitHub token, and whatever else is its own.

    This is the one place that builds the environment of a test worker that is meant to make
    calls, to the stub, which is why it is not copied per test: that environment cannot be had
    without the safety pin, a proof that the SDK honours ANTHROPIC_BASE_URL, having passed first.
    The refusal tests in test_worker_startup.py also select the Anthropic provider, but cannot
    reach a request: their database is on a closed port and their key is empty or fake.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ANTHROPIC_BASE_URL", base_url)
        if not str(AsyncAnthropic(api_key="x").base_url).startswith(base_url):
            pytest.fail("the SDK ignored ANTHROPIC_BASE_URL: refusing to start a worker")
    return {
        **os.environ,
        "DATABASE_URL": with_database(get_settings().database_url, TEST_DB),
        "WARDEN_PROVIDER": "anthropic",
        "ANTHROPIC_API_KEY": fake_secrets.anthropic_key(),
        "WARDEN_MODEL": "claude-opus-5-5",
        "ANTHROPIC_BASE_URL": base_url,
        "NO_PROXY": "127.0.0.1,localhost",
        "GITHUB_REPO": "",
    }


@dataclass
class StubReply:
    status: int
    body: dict[str, Any]
    headers: dict[str, str] = field(default_factory=dict)


def message_reply(
    *,
    tool: str | None = None,
    arguments: dict[str, Any] | None = None,
    text: str = "",
    stop_reason: str | None = None,
    model: str = STUB_MODEL,
    input_tokens: int = 100,
    output_tokens: int = 50,
) -> StubReply:
    """A 200 Messages API body: a tool_use block when `tool` is given, else a text block."""
    content: list[dict[str, Any]]
    if tool is not None:
        content = [{"type": "tool_use", "id": "toolu_stub", "name": tool, "input": arguments or {}}]
    else:
        content = [{"type": "text", "text": text}]
    body = {
        "id": "msg_stub",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": stop_reason or ("tool_use" if tool is not None else "end_turn"),
        "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }
    return StubReply(200, body)


def error_reply(status: int, error_type: str, message: str) -> StubReply:
    # retry-after-ms makes the SDK's real retries take a millisecond instead of a second.
    return StubReply(
        status,
        {"type": "error", "error": {"type": error_type, "message": message}},
        {"retry-after-ms": "1"},
    )


class AnthropicStub:
    """A FIFO of scripted replies. When it runs dry it answers a 500 and still records the
    request, so an unexpected extra call shows up in `requests` instead of hanging."""

    def __init__(self, replies: Sequence[StubReply]) -> None:
        self._replies = list(replies)
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []

    def _next(self, body: bytes) -> StubReply:
        with self._lock:
            try:
                parsed = json.loads(body) if body else {}
            except ValueError:
                parsed = {"unparseable": True}
            self.requests.append(parsed)
            if self._replies:
                return self._replies.pop(0)
        return error_reply(500, "api_error", "stub exhausted")

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        reply = self._next(request.content)
        return httpx2.Response(
            reply.status,
            content=json.dumps(reply.body).encode(),
            headers={"content-type": "application/json", **reply.headers},
        )

    def client(self, *, max_retries: int = 0) -> AsyncAnthropic:
        return AsyncAnthropic(
            api_key=fake_secrets.anthropic_key(),
            base_url="http://anthropic.stub",
            max_retries=max_retries,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler)),
        )

    @contextmanager
    def serve(self) -> Iterator[str]:
        """The same FIFO over HTTP on 127.0.0.1, for a process that builds its own client."""
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                reply = stub._next(self.rfile.read(length))
                payload = json.dumps(reply.body).encode()
                self.send_response(reply.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
