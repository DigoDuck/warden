"""GET /tasks/{id}/cost through ASGI with a real test database: the numbers on rows written by
hand (the expected value is arithmetic done here), visibility and scope."""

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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
async def clean(session: AsyncSession) -> AsyncIterator[None]:
    wipe = text(
        "TRUNCATE audit_log, issued_tokens, task_events, model_calls, tasks, users "
        "RESTART IDENTITY CASCADE"
    )
    await session.execute(wipe)
    await session.commit()
    yield
    await session.execute(wipe)
    await session.commit()


async def _user(sf: async_sessionmaker[AsyncSession]) -> User:
    async with sf() as s:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="!", role="user")
        s.add(user)
        await s.commit()
        return user


async def _headers(
    sf: async_sessionmaker[AsyncSession], keys: KeyPair, user: User, scopes: list[str]
) -> dict[str, str]:
    async with sf() as s:
        token = await identity.issue_user_token(s, keys, user, scopes=scopes)
        await s.commit()
    return {"Authorization": f"Bearer {token}"}


async def _task(sf: async_sessionmaker[AsyncSession], user: User) -> Task:
    async with sf() as s:
        task = Task(user_id=user.id, spec="spec", idempotency_key=str(uuid.uuid4()))
        s.add(task)
        await s.commit()
        return task


def _call(
    task: Task, purpose: str, model: str, tin: int, tout: int, cost: str, latency: int | None
) -> ModelCall:
    return ModelCall(
        task_id=task.id,
        provider="fake",
        model=model,
        purpose=purpose,
        tokens_in=tin,
        tokens_out=tout,
        cost_usd=Decimal(cost),
        latency_ms=latency,
    )


async def test_totals_and_breakdowns_match_the_recorded_calls(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    user = await _user(session_factory)
    task = await _task(session_factory, user)
    other = await _task(session_factory, user)
    async with session_factory() as s:
        s.add_all(
            [
                _call(task, "agent", "model-a", 100, 10, "0.010000", 500),
                _call(task, "agent", "model-b", 200, 20, "0.020000", 700),
                _call(task, "reviewer", "model-a", 50, 5, "0.005000", None),
                # Another task's call must not leak into this one.
                _call(other, "agent", "model-a", 9999, 999, "9.000000", 1),
            ]
        )
        await s.commit()
    headers = await _headers(session_factory, keys, user, ["tasks:read"])

    response = await client.get(f"/tasks/{task.id}/cost", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert (body["calls"], body["tokens_in"], body["tokens_out"]) == (3, 350, 35)
    assert Decimal(body["cost_usd"]) == Decimal("0.035")

    def rows(key: str) -> list[tuple[str, int, int, int, Decimal, int | None]]:
        return [
            (
                g["name"],
                g["calls"],
                g["tokens_in"],
                g["tokens_out"],
                Decimal(g["cost_usd"]),
                g["latency_ms"],
            )
            for g in body[key]
        ]

    assert rows("by_purpose") == [
        ("agent", 2, 300, 30, Decimal("0.03"), 1200),
        # No latency recorded is null, never zero.
        ("reviewer", 1, 50, 5, Decimal("0.005"), None),
    ]
    assert rows("by_model") == [
        ("model-a", 2, 150, 15, Decimal("0.015"), 500),
        ("model-b", 1, 200, 20, Decimal("0.02"), 700),
    ]


async def test_a_task_with_no_model_call_is_all_zero(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    user = await _user(session_factory)
    task = await _task(session_factory, user)
    headers = await _headers(session_factory, keys, user, ["tasks:read"])

    body = (await client.get(f"/tasks/{task.id}/cost", headers=headers)).json()

    assert (body["calls"], body["tokens_in"], body["tokens_out"]) == (0, 0, 0)
    assert Decimal(body["cost_usd"]) == 0
    assert body["by_purpose"] == [] and body["by_model"] == []


async def test_another_users_task_is_not_found(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    owner, stranger = await _user(session_factory), await _user(session_factory)
    task = await _task(session_factory, owner)
    headers = await _headers(session_factory, keys, stranger, ["tasks:read"])

    assert (await client.get(f"/tasks/{task.id}/cost", headers=headers)).status_code == 404
    assert (await client.get(f"/tasks/{uuid.uuid4()}/cost", headers=headers)).status_code == 404


async def test_the_read_scope_is_required(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    user = await _user(session_factory)
    task = await _task(session_factory, user)
    headers = await _headers(session_factory, keys, user, ["tasks:write"])

    assert (await client.get(f"/tasks/{task.id}/cost", headers=headers)).status_code == 403
