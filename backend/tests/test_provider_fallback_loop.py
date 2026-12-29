"""What a fallback leaves on record, through the real loop: rows, events, the verdict's author,
and the rule that a conversation never changes provider, across a pause and a resume too.

Both providers are the real adapters over HTTP servers that really fail (see
test_resilient_provider.py).
"""

import pathlib
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.anthropic_stub import AnthropicStub, StubReply, message_reply
from tests.fake_tools import FakeWorkspace
from tests.test_openai_compat import _body, _call
from tests.test_provider_failures import (
    _calls,
    _Checks,
    _claimed_task,
    _clean,  # noqa: F401  (autouse fixture: the loop commits for real)
    _finish,
    _overloaded,
    _verdict,
)
from tests.test_resilient_provider import _local_traffic_skips_the_proxy, _pair  # noqa: F401
from warden import identity
from warden.api.app import create_app
from warden.core import approvals, queue
from warden.core.events import read_events
from warden.core.loop import RunResult, run_task
from warden.core.replay import rebuild
from warden.identity.jwt import KeyPair
from warden.models import Approval, Task, User
from warden.policy.engine import Effect, Policy, Rule
from warden.providers import pricing
from warden.providers.base import ModelProvider
from warden.providers.pricing import ModelPrice
from warden.verify.reviewer import ProviderReviewer


@pytest.fixture(autouse=True)
def _priced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "qwen2.5-coder:7b", ModelPrice(Decimal(1), Decimal(10), Decimal(1))
    )


def _chat_call(name: str, arguments: str, id: str = "call_1") -> StubReply:
    return StubReply(200, _body(tool_calls=[_call(name, arguments, id)]))


@pytest.fixture
def servers() -> Iterator[tuple[AnthropicStub, AnthropicStub, ModelProvider]]:
    primary, fallback = AnthropicStub([]), AnthropicStub([])
    with primary.serve() as primary_url, fallback.serve() as fallback_url:
        yield primary, fallback, _pair(primary_url, fallback_url)


async def _run(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    task: Task,
    provider: ModelProvider,
    *,
    policy_effect: Effect = Effect.ALLOW,
    verify: bool = False,
) -> RunResult:
    history = await read_events(session, task.id)
    return await run_task(
        session,
        task,
        provider,
        FakeWorkspace({"src/app.py": "print(1)\n"}).registry(),
        Policy(
            [Rule(id="r", effect=policy_effect, when={"tool": "*"})],
            default=Effect.DENY,
            policy_hash="test",
        ),
        keys=keys,
        workspace=tmp_path,
        holder=task.claimed_by,
        resume=rebuild(history) if history else None,
        verifier=_Checks() if verify else None,
        reviewer=ProviderReviewer(provider) if verify else None,
    )


async def test_a_fallback_leaves_both_attempts_on_record(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
) -> None:
    primary, fallback, provider = servers
    primary._replies = [_overloaded()]
    fallback._replies = [
        _chat_call("read_file", '{"path": "src/app.py"}'),
        _chat_call("finish", '{"summary": "done"}', "call_2"),
    ]
    task = await _claimed_task(session)

    result = await _run(session, keys, tmp_path, task, provider)

    assert result.status == "SUCCEEDED"
    assert [
        (r.provider, r.fallback_from, r.error is None) for r in await _calls(session, task)
    ] == [
        ("anthropic", None, False),
        ("openai_compat", "anthropic", True),
        # The second turn did not switch: it stayed.
        ("openai_compat", None, True),
    ]
    # Asked once and never again, although it would answer the second time.
    assert len(primary.requests) == 1

    called = [e.payload for e in await read_events(session, task.id) if e.type == "model.called"]
    assert [p["provider"] for p in called] == ["openai_compat", "openai_compat"]
    assert called[0]["fallback_from"] == "anthropic"
    assert called[0]["fallback_reason"].startswith("OverloadedError 529")
    assert "fallback_from" not in called[1]


async def test_a_resumed_conversation_goes_back_to_the_provider_that_started_it(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
) -> None:
    primary, fallback, provider = servers
    primary._replies = [_overloaded(), _finish()]
    fallback._replies = [_chat_call("read_file", '{"path": "src/app.py"}')]
    task = await _claimed_task(session)
    parked = await _run(
        session, keys, tmp_path, task, provider, policy_effect=Effect.REQUIRE_APPROVAL
    )
    assert parked.status == "WAITING_APPROVAL"

    approval = await session.scalar(select(Approval).where(Approval.task_id == task.id))
    assert approval is not None
    await approvals.decide_approval(
        session, approval.id, approve=True, user_id=task.user_id, note=None
    )
    await session.commit()
    resumed = await queue.claim(session, "worker-b")
    assert resumed is not None and resumed.id == task.id
    await session.commit()

    # The primary is healthy again and first in line. The history is still not its own.
    fallback._replies = [_chat_call("finish", '{"summary": "done"}', "call_2")]
    result = await _run(
        session, keys, tmp_path, resumed, provider, policy_effect=Effect.REQUIRE_APPROVAL
    )

    assert (result.status, result.summary) == ("SUCCEEDED", "done")
    assert len(primary.requests) == 1
    assert len(fallback.requests) == 2


async def test_an_outage_in_the_middle_of_a_task_fails_it(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
) -> None:
    primary, fallback, provider = servers
    primary._replies = [
        message_reply(tool="read_file", arguments={"path": "src/app.py"}),
        _overloaded(),
    ]
    task = await _claimed_task(session)

    result = await _run(session, keys, tmp_path, task, provider)

    assert result.status == "FAILED"
    assert result.reason is not None and "OverloadedError 529" in result.reason
    assert fallback.requests == []


async def test_when_both_fail_the_task_names_both_and_both_have_a_row(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
) -> None:
    primary, fallback, provider = servers
    primary._replies, fallback._replies = [_overloaded()], [_overloaded()]
    task = await _claimed_task(session)

    result = await _run(session, keys, tmp_path, task, provider)

    assert result.status == "FAILED" and result.reason is not None
    assert "anthropic" in result.reason and "OverloadedError 529" in result.reason
    rows = await _calls(session, task)
    assert [(r.provider, r.fallback_from) for r in rows] == [
        ("anthropic", None),
        ("openai_compat", "anthropic"),
    ]


@pytest.fixture
async def api(
    session_factory: async_sessionmaker[AsyncSession], keys: KeyPair
) -> AsyncIterator[AsyncClient]:
    app = create_app(session_factory=session_factory, keys=keys)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_the_reviewer_may_fall_back_and_the_verdict_says_who_gave_it(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
    api: AsyncClient,
) -> None:
    primary, fallback, provider = servers
    # The coder's whole conversation is the primary's; only the review meets the outage.
    primary._replies = [_finish(), _overloaded()]
    fallback._replies = [_chat_call("submit_verdict", '{"passed": true, "findings": []}')]
    task = await _claimed_task(session)

    result = await _run(session, keys, tmp_path, task, provider, verify=True)

    assert result.status == "SUCCEEDED"
    verdict = next(
        e.payload for e in await read_events(session, task.id) if e.type == "verify.verdict"
    )
    assert (verdict["provider"], verdict["model"]) == ("openai_compat", "qwen2.5-coder:7b")
    assert verdict["fallback_from"] == "anthropic"

    owner = await session.get(User, task.user_id)
    assert owner is not None
    token = await identity.issue_user_token(session, keys, owner, scopes=["tasks:read"])
    await session.commit()
    body = (await api.get(f"/tasks/{task.id}", headers={"Authorization": f"Bearer {token}"})).json()
    assert body["verdict"]["model"] == "qwen2.5-coder:7b"
    assert body["verdict"]["fallback_from"] == "anthropic"


async def test_without_a_fallback_the_verdict_names_its_model_and_nothing_else(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    servers: tuple[AnthropicStub, AnthropicStub, ModelProvider],
) -> None:
    primary, _, provider = servers
    primary._replies = [_finish(), _verdict()]
    task = await _claimed_task(session)
    await _run(session, keys, tmp_path, task, provider, verify=True)
    verdict = next(
        e.payload for e in await read_events(session, task.id) if e.type == "verify.verdict"
    )
    assert verdict["provider"] == "anthropic"
    assert "fallback_from" not in verdict
