"""One span per request that changes something (ADR-042).

Reads are left out on purpose. The screen polls several of them every few seconds, and the trace
store is bounded (Jaeger keeps 5000 in Compose), so tracing them would push out the traces of the
tasks, which are what the screen links to.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from warden import telemetry

_READS = frozenset({"GET", "HEAD", "OPTIONS"})


class RequestSpans:
    """Plain ASGI and not `BaseHTTPMiddleware`, which runs the response in another task and would
    leave the span of the caller behind."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in _READS:
            await self._app(scope, receive, send)
            return

        with telemetry.span("http.request", {"http.request.method": scope["method"]}) as span:

            async def note_status(message: Message) -> None:
                if message["type"] == "http.response.start":
                    span.set({"http.response.status_code": message["status"]})
                await send(message)

            try:
                await self._app(scope, receive, note_status)
            finally:
                # The template the router matched (`/tasks/{task_id}`), never the address: that
                # one carries ids and a query string somebody typed. Absent when nothing matched.
                span.set({"http.route": getattr(scope.get("route"), "path", None)})
