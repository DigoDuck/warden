"""Spans of the API (ADR-042): what a request leaves in the trace backend, and what it never does."""

import uuid
from collections.abc import Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.test_api import (
    _auth,
    _user,
    _user_token,
    clean_committed_rows,  # noqa: F401  (fixture)
    client,  # noqa: F401  (fixture)
)
from tests.tracing_support import capture_spans
from warden.api.app import create_app
from warden.identity.jwt import KeyPair

pytestmark = pytest.mark.usefixtures("clean_committed_rows")


@pytest.fixture
def exporter() -> Iterator[InMemorySpanExporter]:
    with capture_spans() as memory:
        yield memory


def _attributes(span: ReadableSpan) -> dict[str, object]:
    return dict(span.attributes or {})


async def test_a_request_that_changes_something_is_one_span_named_by_its_route(
    client: AsyncClient,  # noqa: F811
    exporter: InMemorySpanExporter,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
) -> None:
    owner = await _user(session_factory)
    headers = _auth(await _user_token(session_factory, keys, owner, ["tasks:write"]))
    task_id = uuid.uuid4()
    await client.post(
        "/tasks", json={"spec": "s3cret spec"}, headers={**headers, "Idempotency-Key": "k"}
    )
    await client.post(f"/tasks/{task_id}/cancel?why=s3cret", headers=headers)

    created, cancelled = exporter.get_finished_spans()
    assert created.name == cancelled.name == "http.request"
    assert _attributes(created) == {
        "http.request.method": "POST",
        "http.route": "/tasks",
        "http.response.status_code": 201,
    }
    # The template, never the address: no id, no query string, no body.
    assert _attributes(cancelled)["http.route"] == "/tasks/{task_id}/cancel"
    assert _attributes(cancelled)["http.response.status_code"] == 404
    assert "s3cret" not in str([_attributes(s) for s in (created, cancelled)])


async def test_reads_leave_no_span(
    client: AsyncClient,  # noqa: F811
    exporter: InMemorySpanExporter,
) -> None:
    """The screen polls them every few seconds: they would push the tasks' traces out."""
    await client.get("/healthz")
    await client.get("/tasks")
    assert exporter.get_finished_spans() == ()


async def test_an_unknown_address_is_not_copied_to_the_span(
    client: AsyncClient,  # noqa: F811
    exporter: InMemorySpanExporter,
) -> None:
    await client.post("/no/such/s3cret")
    (span,) = exporter.get_finished_spans()
    assert _attributes(span) == {"http.request.method": "POST", "http.response.status_code": 404}


async def test_a_crash_is_an_error_span_with_the_class_and_not_the_message(
    exporter: InMemorySpanExporter,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
) -> None:
    app = create_app(session_factory=session_factory, keys=keys)

    @app.post("/boom")
    async def boom() -> None:
        raise RuntimeError("s3cret")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        assert (await http.post("/boom")).status_code == 500
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code is StatusCode.ERROR
    assert _attributes(span)["error.type"] == "RuntimeError"
    assert "s3cret" not in str((span.events, _attributes(span), span.status.description))
