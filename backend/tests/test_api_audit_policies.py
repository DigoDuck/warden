"""GET /audit, GET /policies and POST /policies/simulate through ASGI with a real test database.

The policy under test is the shipped `policies/default.yaml`, not a fixture: what the Policies
screen shows and simulates is that file, so a rule renamed there must fail here.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden import audit, identity
from warden.api.app import create_app
from warden.identity.jwt import KeyPair
from warden.models import AuditLog, User
from warden.policy.engine import DEFAULT_POLICY_FILE, load_policy

POLICY = load_policy(DEFAULT_POLICY_FILE)


@pytest.fixture
async def client(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> AsyncIterator[AsyncClient]:
    app = create_app(session_factory=session_factory, keys=keys, policy=POLICY)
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


async def _headers(
    sf: async_sessionmaker[AsyncSession], keys: KeyPair, scopes: list[str]
) -> dict[str, str]:
    async with sf() as s:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="!", role="user")
        s.add(user)
        await s.flush()
        token = await identity.issue_user_token(s, keys, user, scopes=scopes)
        await s.commit()
    return {"Authorization": f"Bearer {token}"}


async def _seed(sf: async_sessionmaker[AsyncSession], n: int) -> list[int]:
    """n rows by actor `seed`, alternating two actions and two targets. Returns their ids."""
    async with sf() as s:
        ids = []
        for i in range(n):
            row = await audit.append(
                s,
                actor_type="system",
                actor_id="seed",
                action=f"seed.{'even' if i % 2 == 0 else 'odd'}",
                target_type="task",
                target_id=f"t{i % 2}",
                details={"i": i},
            )
            ids.append(row.id)
        await s.commit()
        return ids


# --- GET /audit ------------------------------------------------------------------------------


async def test_audit_lists_newest_first_with_every_column(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    headers = await _headers(session_factory, keys, ["audit:read"])
    ids = await _seed(session_factory, 3)

    response = await client.get("/audit", params={"actor_id": "seed"}, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert [e["id"] for e in body["entries"]] == ids[::-1]
    assert body["next_before_id"] is None
    newest = body["entries"][0]
    assert set(newest) == {
        "id",
        "ts",
        "actor_type",
        "actor_id",
        "action",
        "target_type",
        "target_id",
        "details",
        "prev_hash",
        "hash",
    }
    assert newest["details"] == {"i": 2}
    # The chain is visible in the listing itself: each row names the hash of the one before.
    assert newest["prev_hash"] == body["entries"][1]["hash"]


@pytest.mark.parametrize(
    ("params", "expected_indexes"),
    [
        ({"action": "seed.odd"}, [3, 1]),
        ({"actor_type": "system", "actor_id": "seed", "target_id": "t0"}, [4, 2, 0]),
        ({"target_type": "task", "target_id": "t1"}, [3, 1]),
        ({"actor_id": "nobody"}, []),
    ],
)
async def test_audit_filters_are_exact_and_combine_with_and(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    params: dict[str, str],
    expected_indexes: list[int],
) -> None:
    headers = await _headers(session_factory, keys, ["audit:read"])
    ids = await _seed(session_factory, 5)

    response = await client.get("/audit", params=params, headers=headers)
    assert [e["id"] for e in response.json()["entries"]] == [ids[i] for i in expected_indexes]


async def test_audit_since_and_until_bound_the_timestamp(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    headers = await _headers(session_factory, keys, ["audit:read"])
    await _seed(session_factory, 2)
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    after = await client.get("/audit", params={"since": future}, headers=headers)
    assert after.json()["entries"] == []
    before = await client.get("/audit", params={"until": past}, headers=headers)
    assert before.json()["entries"] == []
    window = await client.get(
        "/audit", params={"since": past, "until": future, "actor_id": "seed"}, headers=headers
    )
    assert len(window.json()["entries"]) == 2


async def test_audit_pages_by_id_without_gaps_or_repeats(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    headers = await _headers(session_factory, keys, ["audit:read"])
    ids = await _seed(session_factory, 5)

    seen: list[int] = []
    before_id = None
    for _ in range(10):
        params = {"actor_id": "seed", "limit": "2"}
        if before_id is not None:
            params["before_id"] = str(before_id)
        body = (await client.get("/audit", params=params, headers=headers)).json()
        seen += [e["id"] for e in body["entries"]]
        before_id = body["next_before_id"]
        if before_id is None:
            break
    assert seen == ids[::-1]


@pytest.mark.parametrize(
    "params", [{"limit": "0"}, {"limit": "501"}, {"since": "yesterday"}, {"before_id": "x"}]
)
async def test_audit_rejects_malformed_query(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    params: dict[str, str],
) -> None:
    headers = await _headers(session_factory, keys, ["audit:read"])
    assert (await client.get("/audit", params=params, headers=headers)).status_code == 422


# --- scopes ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "granted"),
    [
        ("GET", "/audit", ["tasks:read", "policies:read"]),
        ("GET", "/policies", ["tasks:read", "audit:read"]),
        ("POST", "/policies/simulate", ["tasks:read", "audit:read"]),
    ],
)
async def test_each_route_demands_its_own_scope(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    method: str,
    path: str,
    granted: list[str],
) -> None:
    headers = await _headers(session_factory, keys, granted)
    body = {"tool": "read_file", "user_role": "worker"} if method == "POST" else None
    assert (await client.request(method, path, json=body, headers=headers)).status_code == 403
    assert (await client.request(method, path, json=body)).status_code == 401


# --- GET /policies ---------------------------------------------------------------------------


async def test_policies_returns_the_loaded_rules_and_hash(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    headers = await _headers(session_factory, keys, ["policies:read"])

    response = await client.get("/policies", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["default"] == "deny"
    assert body["policy_hash"] == POLICY.policy_hash
    assert [r["id"] for r in body["rules"]] == [r.id for r in POLICY.rules]
    secrets = next(r for r in body["rules"] if r["id"] == "never-read-secrets")
    assert secrets["effect"] == "deny"
    assert "**/.env" in secrets["when"]["path"]
    assert "user.role" in body["known_fields"]


async def test_policies_is_503_when_the_app_was_given_no_policy(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    app = create_app(session_factory=session_factory, keys=keys)
    headers = await _headers(session_factory, keys, ["policies:read"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.get("/policies", headers=headers)).status_code == 503


# --- POST /policies/simulate -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "effect", "matched", "scopes"),
    [
        # A secret anywhere in the tree is denied even though read-source would not match it.
        (
            {"tool": "read_file", "path": "config/.env", "user_role": "worker"},
            "deny",
            ["never-read-secrets"],
            [],
        ),
        (
            {"tool": "read_file", "path": "src/app.py", "user_role": "worker"},
            "allow",
            ["read-source"],
            ["repo:read"],
        ),
        (
            {"tool": "write_file", "path": "src/app.py", "user_role": "worker"},
            "allow",
            ["write-source"],
            ["repo:write"],
        ),
        # Same call, another role: write-source no longer matches and the default applies.
        ({"tool": "write_file", "path": "src/app.py", "user_role": "user"}, "deny", [], []),
        (
            {"tool": "run_command", "args": {"cmd": "pytest -q"}, "user_role": "worker"},
            "allow",
            ["run-project-commands"],
            ["tests:run"],
        ),
        (
            {"tool": "run_command", "args": {"cmd": "curl x"}, "user_role": "worker"},
            "deny",
            ["no-network-commands"],
            [],
        ),
        ({"tool": "run_command", "args": {"cmd": "ls -la"}, "user_role": "worker"}, "deny", [], []),
        (
            {"tool": "github.open_pr", "user_role": "worker"},
            "require_approval",
            ["open-pr-needs-human"],
            ["github:pr:open"],
        ),
        ({"tool": "no_such_tool", "user_role": "worker"}, "deny", [], []),
    ],
)
async def test_simulate_answers_what_the_engine_answers(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    body: dict[str, object],
    effect: str,
    matched: list[str],
    scopes: list[str],
) -> None:
    headers = await _headers(session_factory, keys, ["policies:read"])

    response = await client.post("/policies/simulate", json=body, headers=headers)
    assert response.status_code == 200
    decision = response.json()
    assert decision["effect"] == effect
    assert decision["matched_rules"] == matched
    assert decision["scopes"] == scopes
    assert decision["policy_hash"] == POLICY.policy_hash
    assert decision["reason"]


async def test_simulate_decides_nothing_real_and_leaves_no_audit_row(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    headers = await _headers(session_factory, keys, ["policies:read"])
    async with session_factory() as s:
        before = await s.scalar(select(func.count()).select_from(AuditLog))

    await client.post(
        "/policies/simulate", json={"tool": "read_file", "user_role": "worker"}, headers=headers
    )
    async with session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(AuditLog)) == before


@pytest.mark.parametrize(
    "body",
    [
        {"user_role": "worker"},
        {"tool": "read_file"},
        {"tool": "read_file", "user_role": "worker", "extra": 1},
        {"tool": "read_file", "user_role": "worker", "path": "x" * 5000},
        {"tool": "read_file", "user_role": "worker", "args": {"cmd": "x" * 5000}},
        {"tool": "read_file", "user_role": "worker", "args": {f"k{i}": "v" for i in range(40)}},
    ],
)
async def test_simulate_validates_its_body(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    body: dict[str, object],
) -> None:
    headers = await _headers(session_factory, keys, ["policies:read"])
    response = await client.post("/policies/simulate", json=body, headers=headers)
    assert response.status_code == 422
