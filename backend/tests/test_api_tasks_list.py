"""GET /tasks and GET /tasks/summary: listing, cost, search, filtering, ownership, pagination.

Same fixtures and conventions as tests/test_api.py and tests/test_api_approvals.py: every
request goes through the ASGI app (a real commit), so helpers use `session_factory` directly
and `clean_committed_rows` truncates between tests. Fixtures duplicated rather than imported,
matching the existing split between test_api.py and test_api_approvals.py.
"""

import base64
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden import identity
from warden.api.app import create_app
from warden.identity.jwt import KeyPair
from warden.models import ModelCall, Task, User


@pytest.fixture
async def client(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> AsyncIterator[AsyncClient]:
    app = create_app(session_factory=session_factory, keys=keys)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
async def clean_committed_rows(session: AsyncSession) -> AsyncIterator[None]:
    wipe = text(
        "TRUNCATE audit_log, issued_tokens, task_events, model_calls, tasks, users "
        "RESTART IDENTITY CASCADE"
    )
    await session.execute(wipe)
    await session.commit()
    yield
    await session.execute(wipe)
    await session.commit()


async def _user(session_factory: async_sessionmaker[AsyncSession]) -> User:
    async with session_factory() as session:
        row = User(email=f"{uuid.uuid4()}@warden.test", password_hash="!", role="user")
        session.add(row)
        await session.flush()
        await session.commit()
        return row


async def _user_token(
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    user: User,
    scopes: list[str],
) -> str:
    async with session_factory() as session:
        token = await identity.issue_user_token(session, keys, user, scopes=scopes)
        await session.commit()
        return token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _submit(client: AsyncClient, token: str, spec: str = "x") -> str:
    headers = {**_auth(token), "Idempotency-Key": str(uuid.uuid4())}
    created = await client.post("/tasks", json={"spec": spec}, headers=headers)
    assert created.status_code == 201
    return created.json()["id"]


async def test_list_is_empty_for_a_user_with_no_tasks(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    response = await client.get("/tasks", headers=_auth(token))
    assert response.status_code == 200
    assert response.json() == {"tasks": [], "next_cursor": None}


async def test_list_returns_newest_first(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    first = await _submit(client, token, "first")
    second = await _submit(client, token, "second")

    response = await client.get("/tasks", headers=_auth(token))
    ids = [t["id"] for t in response.json()["tasks"]]
    assert ids == [second, first]


async def test_list_does_not_include_another_users_tasks(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    owner_token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    await _submit(client, owner_token)

    stranger_token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:read"]
    )
    response = await client.get("/tasks", headers=_auth(stranger_token))
    assert response.json()["tasks"] == []


async def test_an_admin_scope_sees_every_users_tasks(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    owner_token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write"]
    )
    task_id = await _submit(client, owner_token)

    admin_token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:read", "admin"]
    )
    response = await client.get("/tasks", headers=_auth(admin_token))
    assert task_id in [t["id"] for t in response.json()["tasks"]]


async def _model_call(
    session_factory: async_sessionmaker[AsyncSession], task_id: str, cost: str
) -> None:
    async with session_factory() as session:
        session.add(
            ModelCall(
                task_id=uuid.UUID(task_id),
                provider="fake",
                model="fake",
                purpose="coder",
                cost_usd=Decimal(cost),
            )
        )
        await session.commit()


async def _set(
    session_factory: async_sessionmaker[AsyncSession], task_id: str, **values: str
) -> None:
    async with session_factory() as session:
        task = await session.get_one(Task, uuid.UUID(task_id))
        for name, value in values.items():
            setattr(task, name, value)
        await session.commit()


async def test_list_rows_carry_cost_and_trace_id_but_no_iterations(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    paid = await _submit(client, token, "paid")
    free = await _submit(client, token, "free")
    await _model_call(session_factory, paid, "0.250000")
    await _model_call(session_factory, paid, "0.000125")
    await _set(session_factory, paid, trace_id="ab" * 16)

    body = (await client.get("/tasks", headers=_auth(token))).json()
    rows = {row["id"]: row for row in body["tasks"]}
    assert Decimal(rows[paid]["cost_usd"]) == Decimal("0.250125")
    assert Decimal(rows[free]["cost_usd"]) == 0
    assert rows[paid]["trace_id"] == "ab" * 16
    assert rows[free]["trace_id"] is None
    assert "iterations" not in rows[paid]


async def test_list_cost_never_includes_another_users_calls(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    mine = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    theirs = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:write"])
    my_task = await _submit(client, mine)
    their_task = await _submit(client, theirs)
    await _model_call(session_factory, my_task, "0.10")
    await _model_call(session_factory, their_task, "9.00")

    rows = (await client.get("/tasks", headers=_auth(mine))).json()["tasks"]
    assert [(r["id"], Decimal(r["cost_usd"])) for r in rows] == [(my_task, Decimal("0.10"))]


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("LOGIN", ["spec"]),  # case-insensitive, on spec
        ("acme/Web", ["repo"]),  # on target_repo
        ("100%", ["percent"]),  # % is literal: "100 tests" does not match
        ("a_b", ["underscore"]),  # _ is literal: "aXb" does not match
        ("c:\\tmp", ["backslash"]),
        ("nothing like this", []),
    ],
)
async def test_search_matches_spec_and_repo_literally(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    q: str,
    expected: list[str],
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    specs = {
        "spec": "Fix the login page",
        "repo": "unrelated",
        "percent": "reach 100% coverage",
        "plain": "run 100 tests on aXb in c:tmp",
        "underscore": "rename a_b",
        "backslash": "clean c:\\tmp",
    }
    ids = {name: await _submit(client, token, spec) for name, spec in specs.items()}
    await _set(session_factory, ids["repo"], target_repo="github.com/acme/web")

    response = await client.get("/tasks", headers=_auth(token), params={"q": q})
    assert response.status_code == 200
    assert [t["id"] for t in response.json()["tasks"]] == [ids[name] for name in expected]


async def test_search_never_reaches_another_users_tasks(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    owner = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:write"])
    await _submit(client, owner, "secret plan")
    stranger = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:read"]
    )
    response = await client.get("/tasks", headers=_auth(stranger), params={"q": "secret"})
    assert response.json()["tasks"] == []


async def test_search_composes_with_status_and_cursor(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    first = await _submit(client, token, "deploy one")
    await _submit(client, token, "something else")
    done = await _submit(client, token, "deploy done")
    last = await _submit(client, token, "deploy two")
    await _set(session_factory, done, status="SUCCEEDED")

    params: dict[str, str | int] = {"q": "deploy", "status": "QUEUED", "limit": 1}
    seen: list[str] = []
    for _ in range(5):
        body = (await client.get("/tasks", headers=_auth(token), params=params)).json()
        seen.extend(t["id"] for t in body["tasks"])
        if body["next_cursor"] is None:
            break
        params["cursor"] = body["next_cursor"]
    assert seen == [last, first]


@pytest.mark.parametrize("q", ["x" * 201, "a\x00b"])
async def test_an_unusable_search_is_422(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    q: str,
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    response = await client.get("/tasks", headers=_auth(token), params={"q": q})
    assert response.status_code == 422


async def test_summary_counts_the_callers_tasks_by_status(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    mine = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    theirs = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:write"])
    await _submit(client, mine)
    await _submit(client, mine)
    failed = await _submit(client, mine)
    await _set(session_factory, failed, status="FAILED")
    await _submit(client, theirs)

    response = await client.get("/tasks/summary", headers=_auth(mine))
    # 200, not 422: "summary" must not be read as a task id (route order).
    assert response.status_code == 200
    assert response.json() == {"total": 3, "by_status": {"QUEUED": 2, "FAILED": 1}}

    admin = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:read", "admin"]
    )
    assert (await client.get("/tasks/summary", headers=_auth(admin))).json()["total"] == 4


async def test_summary_is_empty_without_tasks_and_403_without_scope(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    user = await _user(session_factory)
    reader = await _user_token(session_factory, keys, user, ["tasks:read"])
    writer = await _user_token(session_factory, keys, user, ["tasks:write"])

    response = await client.get("/tasks/summary", headers=_auth(reader))
    assert response.json() == {"total": 0, "by_status": {}}
    assert (await client.get("/tasks/summary", headers=_auth(writer))).status_code == 403


async def test_status_filter_returns_only_matching_tasks(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    queued_id = await _submit(client, token, "queued one")
    other_id = await _submit(client, token, "will be marked done")
    async with session_factory() as session:
        await session.execute(
            text("UPDATE tasks SET status = 'SUCCEEDED' WHERE id = :id"), {"id": other_id}
        )
        await session.commit()

    response = await client.get("/tasks", headers=_auth(token), params={"status": "QUEUED"})
    ids = [t["id"] for t in response.json()["tasks"]]
    assert ids == [queued_id]


async def test_an_invalid_status_filter_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    response = await client.get("/tasks", headers=_auth(token), params={"status": "NOT_A_STATUS"})
    assert response.status_code == 422


async def test_keyset_pagination_walks_every_task_once(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    created = [await _submit(client, token, f"task {n}") for n in range(5)]

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(10):  # bounded loop: a real bug here must not hang the test suite
        params: dict[str, str | int] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = await client.get("/tasks", headers=_auth(token), params=params)
        assert page.status_code == 200
        body = page.json()
        seen.extend(t["id"] for t in body["tasks"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert cursor is None, "pagination never terminated"
    assert seen == list(reversed(created))  # newest first, no dup, no gap


def _forge_cursor(raw: str) -> str:
    """Build a cursor the same way `_encode_cursor` would, but from a raw string this test
    controls, so it can forge one carrying whatever `created_at` text it wants."""
    return base64.urlsafe_b64encode(raw.encode()).decode()


async def test_a_malformed_cursor_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    response = await client.get("/tasks", headers=_auth(token), params={"cursor": "not-base64!!"})
    assert response.status_code == 422


async def test_a_cursor_with_a_timezone_naive_datetime_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    """`created_at` is `DateTime(timezone=True)`: comparing it to a naive datetime in the
    keyset `WHERE` clause is a database-level type error, not a client mistake to 500 on. A
    forged cursor is the only way to get a naive value in here — `_encode_cursor` always
    serialises an aware `created_at` read back from that same column."""
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    cursor = _forge_cursor(f"2024-01-01T00:00:00|{uuid.uuid4()}")
    response = await client.get("/tasks", headers=_auth(token), params={"cursor": cursor})
    assert response.status_code == 422


async def test_missing_scope_on_list_is_403(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:write"])
    response = await client.get("/tasks", headers=_auth(token))
    assert response.status_code == 403


async def test_keyset_pagination_breaks_created_at_ties_by_id(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    """Tasks sharing one `created_at` (same-microsecond submits, a bulk insert) must still
    be walked exactly once: a cursor over `created_at` alone would skip the rest of a tie."""
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["tasks:write", "tasks:read"]
    )
    created = [await _submit(client, token, f"tie {n}") for n in range(3)]
    async with session_factory() as session:
        await session.execute(text("UPDATE tasks SET created_at = '2026-01-01T00:00:00Z'"))
        await session.commit()

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        params: dict[str, str | int] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        body = (await client.get("/tasks", headers=_auth(token), params=params)).json()
        seen.extend(t["id"] for t in body["tasks"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert sorted(seen) == sorted(created)
    assert len(seen) == len(created)
