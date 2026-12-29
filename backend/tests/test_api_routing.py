"""POST /tasks with a strategy and an experiment, and how the two attempts of an escalation find
each other through the API."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.test_api import (
    _auth,
    _user,
    _user_token,
    clean_committed_rows,  # noqa: F401  (fixture)
    client,  # noqa: F401  (fixture)
)
from warden.core import queue
from warden.identity.jwt import KeyPair
from warden.models import Task

pytestmark = pytest.mark.usefixtures("clean_committed_rows")


@pytest.fixture
async def headers(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> dict[str, str]:
    owner = await _user(session_factory)
    token = await _user_token(session_factory, keys, owner, ["tasks:read", "tasks:write"])
    return _auth(token)


async def _post(
    api: AsyncClient, headers: dict[str, str], **body: object
) -> tuple[int, dict[str, Any]]:
    response = await api.post(
        "/tasks",
        json={"spec": "Delete a widget", **body},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    return response.status_code, response.json()


@pytest.mark.parametrize(
    "strategy", ["frontier_always", "capability_based", "cheap_first_escalate"]
)
async def test_a_submission_may_name_a_strategy_and_an_experiment(
    client: AsyncClient,  # noqa: F811
    headers: dict[str, str],
    strategy: str,
) -> None:
    status, body = await _post(
        client, headers, routing_strategy=strategy, experiment_id="routing-2026.12_a"
    )
    assert status == 201
    assert (body["routing_strategy"], body["experiment_id"]) == (strategy, "routing-2026.12_a")
    assert (body["escalated_from"], body["escalated_to"]) == (None, None)


async def test_both_are_optional(client: AsyncClient, headers: dict[str, str]) -> None:  # noqa: F811
    status, body = await _post(client, headers)
    assert status == 201
    assert (body["routing_strategy"], body["experiment_id"]) == (None, None)


@pytest.mark.parametrize(
    "bad",
    [
        {"routing_strategy": "cheapest_ever"},
        {"experiment_id": ""},
        {"experiment_id": "x" * 65},
        {"experiment_id": "two words"},
        # Only the control plane links two tasks.
        {"escalated_from": str(uuid.uuid4())},
    ],
)
async def test_a_bad_value_is_refused(
    client: AsyncClient,  # noqa: F811
    headers: dict[str, str],
    bad: dict[str, str],
) -> None:
    assert (await _post(client, headers, **bad))[0] == 422


async def test_the_two_attempts_point_at_each_other(
    client: AsyncClient,  # noqa: F811
    headers: dict[str, str],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, first = await _post(client, headers, routing_strategy="cheap_first_escalate")
    async with session_factory() as session:
        parent = await session.get(Task, uuid.UUID(first["id"]))
        assert parent is not None
        child = await queue.enqueue(
            session,
            user_id=parent.user_id,
            spec=parent.spec,
            idempotency_key=str(uuid.uuid4()),
            routing_strategy=parent.routing_strategy,
            escalated_from=parent.id,
        )
        await session.commit()
        second = str(child.id)

    parent_out = (await client.get(f"/tasks/{first['id']}", headers=headers)).json()
    child_out = (await client.get(f"/tasks/{second}", headers=headers)).json()
    assert (parent_out["escalated_from"], parent_out["escalated_to"]) == (None, second)
    assert (child_out["escalated_from"], child_out["escalated_to"]) == (first["id"], None)

    listed = (await client.get("/tasks", headers=headers)).json()["tasks"]
    assert {t["id"]: t["escalated_from"] for t in listed} == {
        second: first["id"],
        first["id"]: None,
    }
