"""The real agent loop over the OpenAI-compatible provider: a denied read, an allowed read and
`finish`, with the conversation, the events and the cost checked on the wire and in the database.
"""

import json
import pathlib
from decimal import Decimal

import httpx2
import pytest
from openai import AsyncOpenAI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.fake_tools import FakeWorkspace
from tests.test_loop import _a_task
from tests.test_openai_compat import _body, _call
from warden.core.events import read_events
from warden.core.loop import run_task
from warden.identity.jwt import KeyPair
from warden.models import ModelCall
from warden.policy.engine import DEFAULT_POLICY_FILE, load_policy
from warden.providers import pricing
from warden.providers.openai_compat import OpenAICompatProvider
from warden.providers.pricing import ModelPrice


async def test_a_task_runs_end_to_end(
    session: AsyncSession,
    keys: KeyPair,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        pricing.PRICES, "qwen2.5-coder:7b", ModelPrice(Decimal(1), Decimal(10), Decimal(1))
    )
    replies = [
        _body(tool_calls=[_call(arguments='{"path": ".env"}')], finish_reason="tool_calls"),
        _body(tool_calls=[_call(arguments='{"path": "src/app.py"}', id="call_2")]),
        _body(tool_calls=[_call("finish", '{"summary": "read it"}', id="call_3")]),
    ]
    requests: list[dict[str, object]] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, json=replies[len(requests) - 1])

    client = AsyncOpenAI(
        api_key="x",
        base_url="http://localhost:11434/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply)),
    )
    task = await _a_task(session)

    result = await run_task(
        session,
        task,
        OpenAICompatProvider(client, model="qwen2.5-coder:7b"),
        FakeWorkspace({"src/app.py": "print('hello')\n"}).registry(),
        load_policy(DEFAULT_POLICY_FILE),
        workspace=tmp_path,
        keys=keys,
    )

    assert (result.status, result.summary) == ("SUCCEEDED", "read it")
    effects = [
        event.payload["effect"]
        for event in await read_events(session, task.id)
        if event.type == "policy.decided"
    ]
    assert effects == ["deny", "allow"]

    # Each call is answered by its own `tool` message, right after the turn that made it.
    messages = requests[-1]["messages"]
    assert isinstance(messages, list)
    tail = messages[-4:]
    assert [m["role"] for m in tail] == ["assistant", "tool", "assistant", "tool"]
    assert (tail[0]["tool_calls"][0]["id"], tail[2]["tool_calls"][0]["id"]) == ("call_1", "call_2")
    assert (tail[1]["tool_call_id"], tail[3]["tool_call_id"]) == ("call_1", "call_2")
    assert tail[1]["content"].startswith("[tool error] ")
    assert "hello" in tail[3]["content"]

    rows = (await session.scalars(select(ModelCall).where(ModelCall.task_id == task.id))).all()
    assert len(rows) == 3
    assert {(row.provider, row.model) for row in rows} == {("openai_compat", "qwen2.5-coder:7b")}
    # 100 tokens in at US$ 1 and 20 out at US$ 10, per million.
    assert {row.cost_usd for row in rows} == {Decimal("0.000300")}
