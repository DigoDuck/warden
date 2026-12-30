"""GET /evals/experiments: what the Evals screen reads (ADR-042)."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.test_api import (
    _auth,
    _user,
    _user_token,
    clean_committed_rows,  # noqa: F401  (fixture)
    client,  # noqa: F401  (fixture)
)
from warden.identity.jwt import KeyPair
from warden.models import EvalResult, EvalRun

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
async def _clean(
    session_factory: async_sessionmaker[AsyncSession],
    clean_committed_rows: None,  # noqa: F811
) -> AsyncIterator[None]:
    yield
    async with session_factory() as s:
        await s.execute(text("TRUNCATE eval_runs CASCADE"))
        await s.commit()


@pytest.fixture
async def headers(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> dict[str, str]:
    owner = await _user(session_factory)
    return _auth(await _user_token(session_factory, keys, owner, ["tasks:read"]))


async def _run(
    sf: async_sessionmaker[AsyncSession],
    experiment: str,
    results: dict[str, dict[str, Any]],
    **values: Any,
) -> None:
    fields: dict[str, Any] = {
        "dataset": "coding_v1",
        "strategy": "frontier_always",
        "effort": "high",
        "provider": "anthropic",
        "strong_model": "claude-opus-5-5",
        "cheap_model": "claude-haiku-5-5",
        "git_sha": "abc1234",
        "started_at": NOW,
        "finished_at": NOW + timedelta(minutes=5),
    }
    async with sf() as s:
        s.add(run := EvalRun(experiment_id=experiment, **{**fields, **values}))
        await s.flush()
        for item, result in results.items():
            done: dict[str, Any] = {
                "state": "done",
                "status": "SUCCEEDED",
                "success": True,
                "hidden_passed": True,
                "gating_green": True,
                "verdict_passed": True,
                "cost_usd": Decimal("0.20"),
                "review_cost_usd": Decimal("0.05"),
                "latency_s": 10.0,
            }
            s.add(EvalResult(run_id=run.id, item=item, **{**done, **result}))
        await s.commit()


LOST: dict[str, Any] = {
    "success": False,
    "status": "FAILED",
    "hidden_passed": False,
    "failure_category": "tests_fail",
}


@pytest.mark.parametrize("path", ["/evals/experiments", "/evals/experiments/x"])
async def test_it_needs_a_token_that_reads_tasks(
    client: AsyncClient,  # noqa: F811
    session_factory: async_sessionmaker[AsyncSession],
    keys: KeyPair,
    path: str,
) -> None:
    assert (await client.get(path)).status_code == 401
    owner = await _user(session_factory)
    other = _auth(await _user_token(session_factory, keys, owner, ["approvals:read"]))
    assert (await client.get(path, headers=other)).status_code == 403


async def test_the_list_is_newest_first_and_says_what_is_not_a_measurement(
    client: AsyncClient,  # noqa: F811
    session_factory: async_sessionmaker[AsyncSession],
    headers: dict[str, str],
) -> None:
    sf = session_factory
    earlier = NOW - timedelta(days=1)
    await _run(sf, "rehearsal", {"a": {"cost_usd": Decimal(0)}}, provider="fake")
    await _run(
        sf,
        "routing-1",
        {"a": {}, "b": {"self_review_cost_usd": Decimal("0.03")}},
        started_at=earlier,
    )
    await _run(sf, "routing-1", {"a": {}}, effort="medium", started_at=earlier, finished_at=None)

    body = (await client.get("/evals/experiments", headers=headers)).json()

    assert [e["experiment_id"] for e in body] == ["rehearsal", "routing-1"]
    assert [(e["rehearsal"], e["finished"], e["arms"]) for e in body] == [
        (True, True, 1),
        (False, False, 2),
    ]
    # Everything it spent, what the experiment asked for on the side included.
    assert Decimal(body[1]["cost_total"]) == Decimal("0.63")


async def test_an_experiment_compares_its_arms(
    client: AsyncClient,  # noqa: F811
    session_factory: async_sessionmaker[AsyncSession],
    headers: dict[str, str],
) -> None:
    sf = session_factory
    skipped = {"state": "skipped", "status": "", "success": False, "cost_usd": Decimal(0)}
    await _run(sf, "routing-1", {"a": LOST, "b": {}}, effort="medium")
    await _run(
        sf, "routing-1", {"a": {}, "b": {"escalated": True}}, strategy="cheap_first_escalate"
    )
    await _run(sf, "routing-1", {"a": {}, "b": {}, "c": skipped})

    body = (await client.get("/evals/experiments/routing-1", headers=headers)).json()

    assert (body["compared"], body["left_out"]) == (["a", "b"], ["c"])
    assert (body["rehearsal"], body["finished"]) == (False, True)
    assert body["strong_model"] == "claude-opus-5-5"
    # The project's own effort first, in the order the strategies are declared in.
    assert [(a["strategy"], a["effort"], a["runs"]) for a in body["arms"]] == [
        ("frontier_always", "high", 1),
        ("cheap_first_escalate", "high", 1),
        ("frontier_always", "medium", 1),
    ]
    strong, cheap, medium = body["arms"]
    assert (strong["successes"], strong["scored"]) == (2, 2)
    assert Decimal(strong["cost_per_success"]) == Decimal("0.20")
    assert Decimal(medium["cost_per_success"]) == Decimal("0.40")
    assert (cheap["escalation_rate"], strong["review_share"]) == (0.5, 0.25)
    assert body["reviewers"] == []

    assert [i["item"] for i in body["items"]] == ["a", "b", "c"]
    lost = body["items"][0]["results"][2]
    assert (lost["strategy"], lost["effort"]) == ("frontier_always", "medium")
    assert (lost["success"], lost["failure_category"]) == (False, "tests_fail")


async def test_two_rounds_of_an_arm_are_one_arm_measured_twice(
    client: AsyncClient,  # noqa: F811
    session_factory: async_sessionmaker[AsyncSession],
    headers: dict[str, str],
) -> None:
    await _run(session_factory, "twice", {"a": {}}, git_sha="abc1234")
    later = NOW + timedelta(hours=1)
    await _run(session_factory, "twice", {"a": LOST}, git_sha="def5678", started_at=later)
    body = (await client.get("/evals/experiments/twice", headers=headers)).json()
    (arm,) = body["arms"]
    assert (arm["runs"], arm["scored"], arm["successes"]) == (2, 2, 1)
    assert body["git_shas"] == ["abc1234", "def5678"]
    assert len(body["items"][0]["results"]) == 2


async def test_an_unknown_experiment_is_404(
    client: AsyncClient,  # noqa: F811
    headers: dict[str, str],
) -> None:
    assert (await client.get("/evals/experiments/nope", headers=headers)).status_code == 404
