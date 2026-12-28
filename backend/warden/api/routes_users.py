"""User management, for holders of `users:manage` only (ADR-039, and the rule ADR-030 left
for this day: a role change is an explicit, audited action, never a side effect)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select

from warden.api.auth_schemas import PasswordIn, UserCreate, UserOut, UserPatch
from warden.api.deps import SessionDep, require_scope
from warden.identity import Claims, accounts
from warden.models import User

router = APIRouter(prefix="/users", tags=["users"])

Manager = Annotated[Claims, Depends(require_scope("users:manage"))]


def _actor(claims: Claims) -> str:
    return claims.sub.split(":", 1)[1]


def _out(user: User) -> UserOut:
    return UserOut.model_validate(user, from_attributes=True)


@router.get("", response_model=list[UserOut])
async def list_users(session: SessionDep, claims: Manager) -> list[UserOut]:
    # shortcut: no paging, a control plane has tens of users; page by email past a few hundred.
    rows = await session.scalars(select(User).order_by(User.email))
    return [_out(row) for row in rows]


@router.post("", response_model=UserOut, status_code=201)
async def create_user(body: UserCreate, session: SessionDep, claims: Manager) -> UserOut:
    try:
        user = await accounts.create_user(
            session,
            email=body.email,
            password=body.password.get_secret_value(),
            role=body.role,
            actor=_actor(claims),
        )
    except accounts.EmailTaken as exc:
        raise HTTPException(409, "a user with this email already exists") from exc
    await session.commit()
    return _out(user)


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID, body: UserPatch, session: SessionDep, claims: Manager
) -> UserOut:
    try:
        user = await accounts.update_user(
            session, user_id, role=body.role, disabled=body.disabled, actor=_actor(claims)
        )
    except accounts.LastAdmin as exc:
        raise HTTPException(409, "this is the last active admin") from exc
    if user is None:
        raise HTTPException(404, "user not found")
    await session.commit()
    return _out(user)


@router.post("/{user_id}/password", status_code=204)
async def set_password(
    user_id: uuid.UUID, body: PasswordIn, session: SessionDep, claims: Manager
) -> Response:
    found = await accounts.set_password(
        session, user_id, body.password.get_secret_value(), actor=_actor(claims)
    )
    if not found:
        raise HTTPException(404, "user not found")
    await session.commit()
    return Response(status_code=204)
