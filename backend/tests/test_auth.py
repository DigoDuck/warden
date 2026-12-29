"""Login, logout, /me and user management through ASGI with a real test database.

Failures are caused, not simulated (CLAUDE.md): the lockout test really sends the wrong
password five times, revocation is proved by a real request with the old token, and the
last-admin guard is raced with two concurrent requests.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden.api import create_admin
from warden.api.app import create_app
from warden.identity import accounts, passwords
from warden.identity.jwt import KeyPair
from warden.identity.roles import ROLE_SCOPES
from warden.models import AuditLog, User
from warden.policy.engine import (
    DEFAULT_POLICY_FILE,
    Effect,
    PolicyContext,
    UserRef,
    load_policy,
)

PASSWORD = "correct horse battery"
WRONG = "not the password!"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production cost is ~0.2 s per hash; this file hashes dozens of times. The parameters
    travel inside each stored hash, so verification follows whatever the hash was made with."""
    monkeypatch.setattr(passwords, "_N", 2**10)
    passwords._dummy_hash.cache_clear()


@pytest.fixture
async def client(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> AsyncIterator[AsyncClient]:
    app = create_app(session_factory=session_factory, keys=keys)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
async def clean(session: AsyncSession) -> AsyncIterator[None]:
    wipe = text("TRUNCATE audit_log, issued_tokens, tasks, users RESTART IDENTITY CASCADE")
    await session.execute(wipe)
    await session.commit()
    yield
    await session.execute(wipe)
    await session.commit()


async def _make(sf: async_sessionmaker[AsyncSession], role: str, password: str = PASSWORD) -> User:
    async with sf() as s:
        user = await accounts.create_user(
            s, email=f"{uuid.uuid4()}@warden.test", password=password, role=role, actor="test"
        )
        await s.commit()
        return user


async def _login(client: AsyncClient, user: User, password: str = PASSWORD) -> dict[str, str]:
    response = await client.post("/auth/login", json={"email": user.email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


async def _row(sf: async_sessionmaker[AsyncSession], user: User) -> User:
    async with sf() as s:
        row = await s.get(User, user.id)
        assert row is not None
        return row


# --- password hashing ------------------------------------------------------------------------


def test_a_hash_verifies_its_own_password_and_nothing_else() -> None:
    stored = passwords.hash_password(PASSWORD)
    assert stored.startswith("scrypt$") and PASSWORD not in stored
    assert passwords.verify_password(PASSWORD, stored)
    assert not passwords.verify_password(WRONG, stored)
    # Salted: the same password never produces the same stored value twice.
    assert passwords.hash_password(PASSWORD) != stored


@pytest.mark.parametrize("stored", ["!", "", "x", "scrypt$1$2", "scrypt$a$b$c$d$e", "demo"])
def test_a_stored_value_that_is_not_a_hash_never_verifies(stored: str) -> None:
    # "!" is what token-only accounts carry (api/user_token.py): no password can match it.
    assert not passwords.verify_password(PASSWORD, stored)
    assert not passwords.verify_password(stored, stored)


# --- login -----------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["user", "worker", "admin"])
async def test_login_issues_a_token_carrying_the_scopes_of_the_role(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], role: str
) -> None:
    user = await _make(session_factory, role)

    response = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert response.status_code == 200
    body = response.json()
    assert body["user"] == {
        "id": str(user.id),
        "email": user.email,
        "role": role,
        "scopes": sorted(ROLE_SCOPES[role]),
    }
    lifetime = datetime.fromisoformat(body["expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=7, minutes=59) < lifetime <= timedelta(hours=8)

    me = await client.get("/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200
    assert me.json() == body["user"]


def test_the_role_map_keeps_each_role_a_superset_of_the_one_below() -> None:
    assert ROLE_SCOPES["user"] < ROLE_SCOPES["worker"] < ROLE_SCOPES["admin"]
    assert "users:manage" not in ROLE_SCOPES["worker"]
    assert "approvals:decide" not in ROLE_SCOPES["user"]


async def test_wrong_password_unknown_email_and_token_only_account_answer_the_same(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await _make(session_factory, "worker")
    async with session_factory() as s:
        token_only = User(email="token-only@warden.test", password_hash="!", role="worker")
        s.add(token_only)
        await s.commit()

    verified: list[str] = []
    real = passwords.verify_password

    def spy(password: str, stored: str) -> bool:
        verified.append(stored)
        return real(password, stored)

    monkeypatch.setattr(passwords, "verify_password", spy)

    answers = [
        await client.post("/auth/login", json={"email": email, "password": WRONG})
        for email in (user.email, "nobody@warden.test", "token-only@warden.test")
    ]
    assert [a.status_code for a in answers] == [401, 401, 401]
    assert len({a.text for a in answers}) == 1
    # The unknown and the token-only account cost one real scrypt each, like the known one:
    # the response time does not say which emails have a password.
    assert len(verified) == 3
    assert all(stored.startswith("scrypt$") for stored in verified)


async def test_five_wrong_passwords_lock_the_account_even_for_the_right_one(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    user = await _make(session_factory, "worker")
    for _ in range(accounts.MAX_FAILED_LOGINS):
        wrong = await client.post("/auth/login", json={"email": user.email, "password": WRONG})
        assert wrong.status_code == 401

    locked = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert locked.status_code == 401
    assert locked.text == wrong.text  # a lock is not announced: it would confirm the account
    row = await _row(session_factory, user)
    assert row.locked_until is not None and row.locked_until > datetime.now(UTC)
    # Attempts made while locked are refused without being counted, so they cannot extend it.
    assert row.failed_logins == accounts.MAX_FAILED_LOGINS

    async with session_factory() as s:
        await s.execute(
            text("UPDATE users SET locked_until = now() - interval '1 second' WHERE id = :id"),
            {"id": user.id},
        )
        await s.commit()
    await _login(client, user)
    row = await _row(session_factory, user)
    assert (row.failed_logins, row.locked_until) == (0, None)


async def test_concurrent_wrong_passwords_are_all_counted(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Ten guesses at once must not be ten free guesses: the row lock serialises them, so the
    sixth onward finds the account already locked."""
    user = await _make(session_factory, "worker")
    answers = await asyncio.gather(
        *(
            client.post("/auth/login", json={"email": user.email, "password": WRONG})
            for _ in range(10)
        )
    )
    assert {a.status_code for a in answers} == {401}
    row = await _row(session_factory, user)
    assert row.failed_logins == accounts.MAX_FAILED_LOGINS
    assert row.locked_until is not None


def test_the_lock_grows_and_is_capped() -> None:
    seconds = [accounts.lock_seconds(n) for n in range(4, 12)]
    assert seconds[0] == 0
    assert seconds[1:4] == [60, 120, 240]
    assert max(seconds) == accounts.MAX_LOCK_SECONDS == 900


@pytest.mark.parametrize(
    "body",
    [
        {"email": "a@b.c"},
        {"password": "x"},
        {"email": "a@b.c", "password": "x" * 129},
        {"email": "not-an-email", "password": "x"},
        {"email": "a@b.c", "password": "x", "extra": 1},
    ],
)
async def test_login_validates_its_body_and_never_echoes_it(
    client: AsyncClient, body: dict[str, object]
) -> None:
    response = await client.post("/auth/login", json=body)
    assert response.status_code == 422
    assert "x" * 129 not in response.text


# --- logout ----------------------------------------------------------------------------------


async def test_logout_revokes_the_token_it_was_called_with(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    user = await _make(session_factory, "worker")
    first, second = await _login(client, user), await _login(client, user)

    assert (await client.post("/auth/logout", headers=first)).status_code == 204
    assert (await client.get("/me", headers=first)).status_code == 401
    # Another session of the same user is not touched.
    assert (await client.get("/me", headers=second)).status_code == 200
    assert (await client.post("/auth/logout")).status_code == 401


# --- 403 names the scope ---------------------------------------------------------------------


async def test_a_403_names_the_scope_that_is_missing(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    headers = await _login(client, await _make(session_factory, "worker"))
    response = await client.get("/users", headers=headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "missing scope: users:manage"}


# --- user management -------------------------------------------------------------------------


async def test_admin_creates_a_user_who_can_then_log_in(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await _make(session_factory, "admin")
    headers = await _login(client, admin)

    created = await client.post(
        "/users",
        json={"email": "new@warden.test", "password": "a long new password", "role": "worker"},
        headers=headers,
    )
    assert created.status_code == 201
    assert created.json()["role"] == "worker"
    assert "password" not in created.text

    login = await client.post(
        "/auth/login", json={"email": "new@warden.test", "password": "a long new password"}
    )
    assert login.status_code == 200

    listed = await client.get("/users", headers=headers)
    assert {u["email"] for u in listed.json()} == {admin.email, "new@warden.test"}

    async with session_factory() as s:
        rows = (await s.scalars(select(AuditLog).where(AuditLog.action == "user.created"))).all()
    assert [(r.actor_id, r.details["role"]) for r in rows if r.actor_id != "test"] == [
        (str(admin.id), "worker")
    ]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"email": "dup@warden.test", "password": "a long new password", "role": "user"}, 409),
        ({"email": "x@warden.test", "password": "short", "role": "user"}, 422),
        ({"email": "x@warden.test", "password": "a long new password", "role": "root"}, 422),
        ({"email": "no-at-sign", "password": "a long new password", "role": "user"}, 422),
    ],
)
async def test_creating_a_user_is_validated(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    body: dict[str, str],
    status: int,
) -> None:
    headers = await _login(client, await _make(session_factory, "admin"))
    async with session_factory() as s:
        s.add(User(email="dup@warden.test", password_hash="!", role="user"))
        await s.commit()
    assert (await client.post("/users", json=body, headers=headers)).status_code == status


async def test_changing_a_role_revokes_live_tokens_and_the_next_login_has_the_new_scopes(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await _login(client, await _make(session_factory, "admin"))
    user = await _make(session_factory, "worker")
    old = await _login(client, user)
    assert (await client.get("/approvals", headers=old)).status_code == 200

    changed = await client.patch(f"/users/{user.id}", json={"role": "user"}, headers=admin)
    assert changed.status_code == 200 and changed.json()["role"] == "user"

    # The old token carried approvals:decide. It must stop working, not linger for 8 hours.
    assert (await client.get("/me", headers=old)).status_code == 401
    new = await _login(client, user)
    assert (await client.get("/approvals", headers=new)).status_code == 403

    async with session_factory() as s:
        row = await s.scalar(select(AuditLog).where(AuditLog.action == "user.role_changed"))
    assert row is not None and row.details == {"from": "worker", "to": "user"}


async def test_disabling_a_user_ends_their_sessions_and_refuses_login(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await _login(client, await _make(session_factory, "admin"))
    user = await _make(session_factory, "worker")
    live = await _login(client, user)

    off = await client.patch(f"/users/{user.id}", json={"disabled": True}, headers=admin)
    assert off.status_code == 200 and off.json()["disabled_at"] is not None
    assert (await client.get("/me", headers=live)).status_code == 401
    refused = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert refused.status_code == 401

    on = await client.patch(f"/users/{user.id}", json={"disabled": False}, headers=admin)
    assert on.json()["disabled_at"] is None
    await _login(client, user)


async def test_resetting_a_password_replaces_it_unlocks_and_ends_sessions(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await _login(client, await _make(session_factory, "admin"))
    user = await _make(session_factory, "worker")
    live = await _login(client, user)
    for _ in range(accounts.MAX_FAILED_LOGINS):
        await client.post("/auth/login", json={"email": user.email, "password": WRONG})

    reset = await client.post(
        f"/users/{user.id}/password", json={"password": "a brand new password"}, headers=admin
    )
    assert reset.status_code == 204
    assert (await client.get("/me", headers=live)).status_code == 401
    old = await client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert old.status_code == 401
    await _login(client, user, "a brand new password")

    # The password is in no audit row, under any key.
    async with session_factory() as s:
        details = (await s.scalars(select(AuditLog.details))).all()
    assert "a brand new password" not in str(details)


async def test_the_last_active_admin_cannot_be_demoted_or_disabled(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await _make(session_factory, "admin")
    headers = await _login(client, admin)
    for body in ({"role": "worker"}, {"disabled": True}):
        response = await client.patch(f"/users/{admin.id}", json=body, headers=headers)
        assert response.status_code == 409
    assert (await client.get("/me", headers=headers)).status_code == 200


async def test_two_admins_demoting_each_other_at_once_leave_one_admin(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Checked in Python alone, both requests would see two admins and both would pass."""
    a, b = await _make(session_factory, "admin"), await _make(session_factory, "admin")
    a_headers, b_headers = await _login(client, a), await _login(client, b)

    answers = await asyncio.gather(
        client.patch(f"/users/{b.id}", json={"role": "user"}, headers=a_headers),
        client.patch(f"/users/{a.id}", json={"role": "user"}, headers=b_headers),
    )
    assert sorted(r.status_code for r in answers) == [200, 409]
    async with session_factory() as s:
        admins = (await s.scalars(select(User).where(User.role == "admin"))).all()
    assert len(admins) == 1


async def test_user_routes_are_404_for_an_unknown_id_and_empty_patches_are_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    headers = await _login(client, await _make(session_factory, "admin"))
    missing = uuid.uuid4()
    assert (
        await client.patch(f"/users/{missing}", json={"role": "user"}, headers=headers)
    ).status_code == 404
    assert (
        await client.post(
            f"/users/{missing}/password", json={"password": "a long new password"}, headers=headers
        )
    ).status_code == 404
    assert (await client.patch(f"/users/{missing}", json={}, headers=headers)).status_code == 422


# --- the database and the policy -------------------------------------------------------------


async def test_the_database_refuses_a_role_outside_the_three(session: AsyncSession) -> None:
    session.add(User(email="root@warden.test", password_hash="!", role="root"))
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()  # the `clean` fixture reuses this session for its TRUNCATE


@pytest.mark.parametrize(
    ("role", "effect"), [("admin", "allow"), ("worker", "allow"), ("user", "deny")]
)
def test_an_admin_may_have_code_changed_like_a_worker(role: str, effect: str) -> None:
    decision = load_policy(DEFAULT_POLICY_FILE).evaluate(
        PolicyContext(tool="write_file", path="src/app.py", user=UserRef(role=role))
    )
    assert decision.effect == Effect(effect)


# --- the first admin -------------------------------------------------------------------------


async def test_create_admin_makes_an_admin_once(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await create_admin.create(session_factory, "first@warden.test", "a first admin password")
    login = await client.post(
        "/auth/login", json={"email": "first@warden.test", "password": "a first admin password"}
    )
    assert login.json()["user"]["role"] == "admin"

    with pytest.raises(accounts.EmailTaken):
        await create_admin.create(session_factory, "first@warden.test", "another long password")
    with pytest.raises(ValueError, match="at least"):
        await create_admin.create(session_factory, "second@warden.test", "short")
