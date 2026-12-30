"""The app factory (briefing §14).

`session_factory` and `keys` are injected rather than built here so tests can pass an
ephemeral `KeyPair` and the test database's session factory (see tests/test_api.py), the
same way tests/test_identity.py never calls `identity.load_keys()`. Production wires the
real ones in `warden.api.main`, which is what `make api` runs.
"""

from decimal import Decimal

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden.api.routes_approvals import router as approvals_router
from warden.api.routes_audit import router as audit_router
from warden.api.routes_auth import router as auth_router
from warden.api.routes_evals import router as evals_router
from warden.api.routes_metrics import router as metrics_router
from warden.api.routes_policies import router as policies_router
from warden.api.routes_tasks import router as tasks_router
from warden.api.routes_users import router as users_router
from warden.api.tracing import RequestSpans
from warden.identity import KeyPair
from warden.policy.engine import Policy


def create_app(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    daily_spend_cap_usd: Decimal | None = None,
    policy: Policy | None = None,
) -> FastAPI:
    app = FastAPI(title="Warden API")
    app.add_middleware(RequestSpans)
    app.state.session_factory = session_factory
    app.state.keys = keys
    # None means "no cap": tests that build the app directly. Production always passes the
    # Settings value (api/main.py), which cannot be None.
    app.state.daily_spend_cap_usd = daily_spend_cap_usd
    # None: the /policies routes answer 503. Production always loads the file (api/main.py).
    app.state.policy = policy

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 body echoes each offending `input` back. That reflects request
        # content into responses (a 20k-char spec today, a password once /auth/login exists),
        # and an input JSON cannot encode, like the `Infinity` Python's parser accepts, turns
        # the 422 into a 500. Where and why is enough for a client to fix its request.
        detail = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": detail})

    app.include_router(tasks_router)
    app.include_router(audit_router)
    app.include_router(approvals_router)
    app.include_router(metrics_router)
    app.include_router(evals_router)
    app.include_router(policies_router)
    app.include_router(auth_router)
    app.include_router(users_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
