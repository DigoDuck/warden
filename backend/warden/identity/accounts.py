"""Password login and user management (ADR-039).

Every function here flushes and never commits: the caller owns the transaction, and that
includes committing a *failed* login, whose counter is the whole point.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from warden import audit
from warden.identity import passwords
from warden.identity.jwt import revoke_all_for_user
from warden.identity.roles import ROLE_SCOPES
from warden.models import User

MAX_FAILED_LOGINS = 5
MAX_LOCK_SECONDS = 900
# One working day (decided with ADR-039). No refresh token: expired means log in again.
SESSION_TTL_SECONDS = 8 * 3600
MIN_PASSWORD_CHARS = 12
# The ceiling is for scrypt's sake, not the user's: an unbounded password is unbounded work.
MAX_PASSWORD_CHARS = 128


class EmailTaken(Exception):
    """A user with this email already exists."""


class LastAdmin(Exception):
    """The change would leave no active admin, and nobody could manage users again."""


def lock_seconds(failed_logins: int) -> int:
    """How long the account stays locked after this many consecutive failures.

    A growing delay with a ceiling, not a permanent lock: whoever knows an email can lock
    its owner out by failing on purpose, and 15 minutes bounds what that costs the owner.
    """
    over = failed_logins - MAX_FAILED_LOGINS
    if over < 0:
        return 0
    return min(MAX_LOCK_SECONDS, 60 * 2 ** min(over, 10))


def check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_CHARS:
        raise ValueError(f"password must have at least {MIN_PASSWORD_CHARS} characters")
    if len(password) > MAX_PASSWORD_CHARS:
        raise ValueError(f"password must have at most {MAX_PASSWORD_CHARS} characters")


async def authenticate(session: AsyncSession, email: str, password: str) -> User | None:
    """The user, or None for every way a login can fail. The caller commits either way.

    FOR UPDATE on the row serialises attempts on one account: without it, ten guesses sent
    at once would all read "0 failures" and all be verified, which is ten guesses for the
    price of none. It also means the lock is held across the scrypt call (~0.2 s), on
    purpose: guesses against one account run one at a time.
    """
    user = await session.scalar(
        select(User)
        .where(User.email == email)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = datetime.now(UTC)
    usable = (
        user is not None
        and user.disabled_at is None
        and (user.locked_until is None or user.locked_until <= now)
        and passwords.is_hash(user.password_hash)
    )
    # An unknown, disabled, locked or token-only account still pays for one real scrypt, so
    # the response time says nothing about which of those it was. In a thread: scrypt is
    # CPU-bound and would otherwise stall every other request and SSE stream for its duration.
    stored = user.password_hash if user is not None and usable else passwords._dummy_hash()
    matches = await asyncio.to_thread(passwords.verify_password, password, stored)
    if user is None or not usable:
        # Not counted: an attempt against a locked account must not extend the lock, or
        # anyone could keep an account locked forever at one request per window.
        return None

    if not matches:
        user.failed_logins += 1
        seconds = lock_seconds(user.failed_logins)
        if seconds:
            user.locked_until = now + timedelta(seconds=seconds)
            # Only the lock is audited, not each failure: the log is append-only and this
            # route is open to anyone, so one row per wrong password would let a stranger
            # grow it without limit. Individual failures live in the counter and the logs.
            await audit.append(
                session,
                actor_type="system",
                actor_id="identity",
                action="auth.locked",
                target_type="user",
                target_id=str(user.id),
                details={"failed_logins": user.failed_logins, "seconds": seconds},
            )
        await session.flush()
        return None

    user.failed_logins = 0
    user.locked_until = None
    await session.flush()
    return user


async def _audit(
    session: AsyncSession, actor: str, action: str, user: User, details: dict[str, object]
) -> None:
    await audit.append(
        session,
        actor_type="user",
        actor_id=actor,
        action=action,
        target_type="user",
        target_id=str(user.id),
        details=details,
    )


async def create_user(
    session: AsyncSession, *, email: str, password: str, role: str, actor: str
) -> User:
    if role not in ROLE_SCOPES:
        raise ValueError(f"role must be one of {sorted(ROLE_SCOPES)}")
    check_password(password)
    password_hash = await asyncio.to_thread(passwords.hash_password, password)
    user = User(email=email, password_hash=password_hash, role=role)
    try:
        # A savepoint: the unique index decides, and losing that race must not poison the
        # caller's transaction along with the insert.
        async with session.begin_nested():
            session.add(user)
    except IntegrityError as exc:
        raise EmailTaken(email) from exc
    await _audit(session, actor, "user.created", user, {"email": email, "role": role})
    return user


async def update_user(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    role: str | None = None,
    disabled: bool | None = None,
    actor: str,
) -> User | None:
    """Change a role and/or disable or enable. None when the user does not exist.

    Any change revokes the user's live tokens: a token carries the scopes of the role it was
    issued under, and would otherwise keep them for the rest of its eight hours.
    """
    # Every active admin is locked first, in id order. Two requests that each demote the
    # other admin then queue here instead of both counting "two admins" and both passing;
    # the second one re-reads after the first commits and finds itself the last one.
    active_admins = (
        await session.scalars(
            select(User)
            .where(User.role == "admin", User.disabled_at.is_(None))
            .order_by(User.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    user = await session.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        return None

    new_role = user.role if role is None else role
    now_disabled = user.disabled_at is not None
    new_disabled = now_disabled if disabled is None else disabled
    if [admin.id for admin in active_admins] == [user.id] and (new_role != "admin" or new_disabled):
        raise LastAdmin

    changed = False
    if new_role != user.role:
        await _audit(session, actor, "user.role_changed", user, {"from": user.role, "to": new_role})
        user.role = new_role
        changed = True
    if new_disabled != now_disabled:
        user.disabled_at = datetime.now(UTC) if new_disabled else None
        await _audit(session, actor, "user.disabled" if new_disabled else "user.enabled", user, {})
        changed = True
    if changed:
        await session.flush()
        await revoke_all_for_user(session, user.id)
    return user


async def set_password(
    session: AsyncSession, user_id: uuid.UUID, password: str, *, actor: str
) -> bool:
    """Replace the password, clear any lock and end every session. False when not found."""
    check_password(password)
    user = await session.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        return False
    user.password_hash = await asyncio.to_thread(passwords.hash_password, password)
    user.failed_logins = 0
    user.locked_until = None
    await session.flush()
    await _audit(session, actor, "user.password_reset", user, {})
    await revoke_all_for_user(session, user.id)
    return True
