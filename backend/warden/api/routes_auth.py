"""POST /auth/login, POST /auth/logout, GET /me (ADR-039).

Thin on purpose: the rules (lockout, constant cost, what a role may do) live in
`identity`, and this module turns their answers into status codes.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response

from warden import identity
from warden.api.auth_schemas import LoginIn, LoginOut, MeOut
from warden.api.deps import KeysDep, SessionDep, require_scope
from warden.identity import Claims, accounts
from warden.identity.roles import ROLE_SCOPES
from warden.models import User

router = APIRouter(tags=["auth"])

AnyUser = Annotated[Claims, Depends(require_scope(None))]


@router.post("/auth/login", response_model=LoginOut)
async def login(body: LoginIn, session: SessionDep, keys: KeysDep) -> LoginOut:
    user = await accounts.authenticate(session, body.email, body.password.get_secret_value())
    if user is None:
        # The failure has to be committed: its counter is what the next attempt reads.
        await session.commit()
        # One answer for a wrong password, an unknown email, a disabled account and a locked
        # one. Saying which would confirm that an address has an account here.
        raise HTTPException(401, "invalid credentials, or too many attempts: wait and try again")

    scopes = sorted(ROLE_SCOPES[user.role])
    token = await identity.issue_user_token(
        session, keys, user, scopes=scopes, ttl_seconds=accounts.SESSION_TTL_SECONDS
    )
    await session.commit()
    # Read back from the token we just signed instead of recomputing now + ttl: the client
    # is told the expiry the token really carries.
    expires_at = jwt.decode(token, options={"verify_signature": False})["exp"]
    return LoginOut(
        token=token,
        expires_at=datetime.fromtimestamp(expires_at, tz=UTC),
        user=MeOut(id=user.id, email=user.email, role=user.role, scopes=scopes),
    )


@router.post("/auth/logout", status_code=204)
async def logout(session: SessionDep, claims: AnyUser) -> Response:
    """Revoke the token this request came with. Other sessions of the same user stay."""
    await identity.revoke(session, claims.jti)
    await session.commit()
    return Response(status_code=204)


@router.get("/me", response_model=MeOut)
async def me(session: SessionDep, claims: AnyUser) -> MeOut:
    user = await session.get(User, uuid.UUID(claims.sub.split(":", 1)[1]))
    if user is None:
        raise HTTPException(401, "token subject is not a user")
    # Scopes come from the token, not from the role map: they are what this session can
    # actually do, which is what the UI needs to decide what to show.
    return MeOut(id=user.id, email=user.email, role=user.role, scopes=sorted(claims.scopes))
