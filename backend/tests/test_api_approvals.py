"""The HTTP surface for approvals (ADR-022): GET /approvals, POST .../approve, .../reject.

Same ASGI-through-httpx shape as test_api.py: a request through the app opens its own
session (`warden.api.deps.get_session`), so a user, task or approval has to be genuinely
committed through `session_factory` before the app's own session can see it. No loop, no
Docker here: `core/approvals.py`'s own guarantees (the guarded UPDATE, the note requirement)
are covered in test_approvals.py, and the loop's side of pausing in test_loop.py. This file
is only the route: scopes, status mapping, and the shape of what comes back.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden import identity
from warden.api.app import create_app
from warden.api.routes_approvals import MAX_DIFF_PREVIEW_CHARS
from warden.core import queue
from warden.core.loop import PER_CALL_TOKEN_TTL_SECONDS
from warden.identity.jwt import KeyPair
from warden.models import Approval, Evidence, ModelCall, Task, User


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
        "TRUNCATE audit_log, issued_tokens, task_events, approvals, model_calls, evidence, "
        "tasks, users "
        "RESTART IDENTITY CASCADE"
    )
    await session.execute(wipe)
    await session.commit()
    yield
    await session.execute(wipe)
    await session.commit()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


async def _waiting_task_with_pending_approval(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, uuid.UUID]:
    """A task parked WAITING_APPROVAL with one pending approval, committed for real."""
    async with session_factory() as session:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="!", role="user")
        session.add(user)
        await session.flush()
        await queue.enqueue(
            session, user_id=user.id, spec="open a pull request", idempotency_key=str(uuid.uuid4())
        )
        await session.commit()
        claimed = await queue.claim(session, "worker-a")
        assert claimed is not None
        claimed.status = "WAITING_APPROVAL"
        claimed.claimed_by = None
        claimed.claimed_until = None
        approval = Approval(
            task_id=claimed.id,
            tool_call_id="call-a",
            tool="github.open_pr",
            args_safe={"title": "x", "github_token": "[redacted]"},
            matched_rules=["needs-human"],
            reason="opening a pull request is visible outside the control plane",
            scopes=["github:pr:open"],
            status="pending",
        )
        session.add(approval)
        await session.flush()
        await session.commit()
        return claimed.id, approval.id


# --- scopes -----------------------------------------------------------------------------


async def test_listing_with_no_token_is_401(client: AsyncClient) -> None:
    response = await client.get("/approvals")
    assert response.status_code == 401


async def test_listing_without_the_read_scope_is_403(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(session_factory, keys, await _user(session_factory), ["tasks:read"])
    response = await client.get("/approvals", headers=_auth(token))
    assert response.status_code == 403


async def test_deciding_without_the_decide_scope_is_403(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:read"]
    )
    response = await client.post(
        f"/approvals/{approval_id}/approve", json={"note": None}, headers=_auth(token)
    )
    assert response.status_code == 403


# --- GET /approvals?status=pending -------------------------------------------------------


async def test_listing_returns_the_pending_approval_with_its_fields(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:read"]
    )

    response = await client.get("/approvals", headers=_auth(token))

    assert response.status_code == 200
    rows = response.json()
    assert [row["id"] for row in rows] == [str(approval_id)]
    row = rows[0]
    assert row["task_id"] == str(task_id)
    assert row["tool"] == "github.open_pr"
    assert row["args_safe"]["github_token"] == "[redacted]"
    assert row["matched_rules"] == ["needs-human"]
    assert row["reason"] == "opening a pull request is visible outside the control plane"
    assert "requested_at" in row


async def test_listing_never_includes_an_already_decided_approval(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    async with session_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row is not None
        row.status = "approved"
        await session.commit()

    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:read"]
    )
    response = await client.get("/approvals", headers=_auth(token))

    assert response.status_code == 200
    assert response.json() == []


# --- POST /approvals/{id}/approve and /reject ---------------------------------------------


async def test_approving_resumes_the_task_to_queued(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )

    response = await client.post(
        f"/approvals/{approval_id}/approve", json={"note": None}, headers=_auth(token)
    )

    assert response.status_code == 200
    assert response.json()["status"] == "approved"
    async with session_factory() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status == "QUEUED"


async def test_rejecting_without_a_note_is_422(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )

    response = await client.post(
        f"/approvals/{approval_id}/reject", json={"note": None}, headers=_auth(token)
    )

    assert response.status_code == 422


async def test_rejecting_with_a_note_is_accepted(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )

    response = await client.post(
        f"/approvals/{approval_id}/reject",
        json={"note": "too risky right now"},
        headers=_auth(token),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    async with session_factory() as session:
        task = await session.get(Task, task_id)
        assert task is not None and task.status == "QUEUED"


async def test_deciding_an_unknown_approval_is_404(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )
    response = await client.post(
        f"/approvals/{uuid.uuid4()}/approve", json={"note": None}, headers=_auth(token)
    )
    assert response.status_code == 404


async def test_deciding_an_already_decided_approval_is_409(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )
    first = await client.post(
        f"/approvals/{approval_id}/approve", json={"note": None}, headers=_auth(token)
    )
    assert first.status_code == 200

    second = await client.post(
        f"/approvals/{approval_id}/approve", json={"note": None}, headers=_auth(token)
    )
    assert second.status_code == 409


async def test_a_note_past_the_bound_is_422_and_decides_nothing(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    """The note is copied verbatim into the task event, the audit entry and, on a reject,
    the tool_result the model reads next turn: an unbounded field at this trust boundary
    would let one request put an arbitrarily large blob in all three."""
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:decide"]
    )

    response = await client.post(
        f"/approvals/{approval_id}/reject", json={"note": "x" * 2_001}, headers=_auth(token)
    )

    assert response.status_code == 422
    async with session_factory() as session:
        approval = await session.get(Approval, approval_id)
        assert approval is not None and approval.status == "pending"


# --- what the reviewer decides on ---------------------------------------------------------


async def _list(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    query: str = "",
) -> Response:
    token = await _user_token(
        session_factory, keys, await _user(session_factory), ["approvals:read"]
    )
    return await client.get(f"/approvals{query}", headers=_auth(token))


async def _add(session_factory: async_sessionmaker[AsyncSession], *rows: object) -> None:
    async with session_factory() as session:
        session.add_all(rows)
        await session.commit()


def _model_call(task_id: uuid.UUID, cost: str) -> ModelCall:
    return ModelCall(
        task_id=task_id, provider="fake", model="m", purpose="coder", cost_usd=Decimal(cost)
    )


async def _make_publication(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID, approval_id: uuid.UUID
) -> None:
    async with session_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row is not None
        row.tool_call_id = f"publish-{task_id}"
        await session.commit()


def _diff_evidence(task_id: uuid.UUID, patch: str, *, status: str = "ok") -> Evidence:
    payload = {
        "kind": "diff",
        "status": status,
        "files_changed": 1,
        "additions": 2,
        "deletions": 1,
        "patch": patch,
        "patch_truncated": False,
    }
    return Evidence(task_id=task_id, kind="diff", payload=payload)


async def test_each_approval_carries_the_cost_of_its_own_task(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    first, _ = await _waiting_task_with_pending_approval(session_factory)
    second, _ = await _waiting_task_with_pending_approval(session_factory)
    await _add(
        session_factory,
        _model_call(first, "0.100000"),
        _model_call(first, "0.020000"),
        _model_call(second, "1.500000"),
    )

    rows = (await _list(client, session_factory, keys)).json()

    costs = {row["task_id"]: Decimal(row["task_cost_usd"]) for row in rows}
    assert costs == {str(first): Decimal("0.12"), str(second): Decimal("1.5")}


async def test_a_task_with_no_model_call_costs_zero(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    await _waiting_task_with_pending_approval(session_factory)

    (row,) = (await _list(client, session_factory, keys)).json()

    assert Decimal(row["task_cost_usd"]) == 0


async def test_releases_the_decisions_scopes_for_the_per_call_token_lifetime(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    await _waiting_task_with_pending_approval(session_factory)

    (row,) = (await _list(client, session_factory, keys)).json()

    assert row["released_scopes"] == ["github:pr:open"]
    assert row["token_ttl_seconds"] == PER_CALL_TOKEN_TTL_SECONDS


async def test_a_rule_that_names_no_scope_releases_the_tool_scope_the_loop_mints(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    async with session_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row is not None
        row.scopes = []
        await session.commit()

    (body,) = (await _list(client, session_factory, keys)).json()

    assert body["released_scopes"] == ["tool:github.open_pr"]


async def test_a_publication_carries_the_verified_diff(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    await _make_publication(session_factory, task_id, approval_id)
    await _add(session_factory, _diff_evidence(task_id, "+new\n-old\n"))

    (row,) = (await _list(client, session_factory, keys)).json()

    assert row["is_publication"] is True
    assert row["diff"] == {
        "patch": "+new\n-old\n",
        "truncated": False,
        "files_changed": 1,
        "additions": 2,
        "deletions": 1,
    }


async def test_a_long_diff_is_cut_and_says_so(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    await _make_publication(session_factory, task_id, approval_id)
    await _add(session_factory, _diff_evidence(task_id, "+" * (MAX_DIFF_PREVIEW_CHARS + 1)))

    (row,) = (await _list(client, session_factory, keys)).json()

    assert len(row["diff"]["patch"]) == MAX_DIFF_PREVIEW_CHARS
    assert row["diff"]["truncated"] is True


async def test_a_call_that_is_not_the_publication_has_no_diff(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    """The diff evidence says what the control plane would publish. It says nothing about any
    other call, so showing it next to one would be a claim nobody checked."""
    task_id, _ = await _waiting_task_with_pending_approval(session_factory)
    await _add(session_factory, _diff_evidence(task_id, "+new\n"))

    (row,) = (await _list(client, session_factory, keys)).json()

    assert row["is_publication"] is False
    assert row["diff"] is None


async def test_a_failed_diff_check_is_no_diff(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    task_id, approval_id = await _waiting_task_with_pending_approval(session_factory)
    await _make_publication(session_factory, task_id, approval_id)
    await _add(session_factory, _diff_evidence(task_id, "", status="error"))

    (row,) = (await _list(client, session_factory, keys)).json()

    assert row["diff"] is None


# --- history ------------------------------------------------------------------------------


async def _decided(
    session_factory: async_sessionmaker[AsyncSession], status: str, minutes_ago: int, user: User
) -> uuid.UUID:
    _, approval_id = await _waiting_task_with_pending_approval(session_factory)
    async with session_factory() as session:
        row = await session.get(Approval, approval_id)
        assert row is not None
        row.status = status
        row.decided_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        row.decided_by = user.id
        row.note = f"note {minutes_ago}"
        await session.commit()
    return approval_id


async def test_history_says_who_decided_when_and_why_newest_first(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    reviewer = await _user(session_factory)
    # Requested in this order, decided in the opposite one: the order is by decision.
    newest = await _decided(session_factory, "approved", 1, reviewer)
    oldest = await _decided(session_factory, "approved", 60, reviewer)
    await _decided(session_factory, "rejected", 5, reviewer)

    rows = (await _list(client, session_factory, keys, "?status=approved")).json()

    assert [row["id"] for row in rows] == [str(newest), str(oldest)]
    assert rows[0]["decided_by_email"] == reviewer.email
    assert rows[0]["decided_at"] is not None
    assert rows[0]["note"] == "note 1"
    assert rows[0]["diff"] is None


async def test_history_is_bounded_by_limit(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    reviewer = await _user(session_factory)
    await _decided(session_factory, "rejected", 60, reviewer)
    newest = await _decided(session_factory, "rejected", 1, reviewer)

    rows = (await _list(client, session_factory, keys, "?status=rejected&limit=1")).json()

    assert [row["id"] for row in rows] == [str(newest)]


async def test_the_pending_queue_is_not_cut_by_limit(
    client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> None:
    """The sidebar counts this list: a bounded queue would under-report what is waiting."""
    await _waiting_task_with_pending_approval(session_factory)
    await _waiting_task_with_pending_approval(session_factory)

    rows = (await _list(client, session_factory, keys, "?limit=1")).json()

    assert len(rows) == 2


@pytest.mark.parametrize("query", ["?status=expired", "?status=nope", "?limit=0", "?limit=201"])
async def test_an_unknown_status_or_limit_out_of_range_is_422(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    query: str,
) -> None:
    assert (await _list(client, session_factory, keys, query)).status_code == 422
