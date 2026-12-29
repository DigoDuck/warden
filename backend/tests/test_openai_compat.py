"""providers/openai_compat.py: the chat-completions mapping and what a bad response turns into.

The bodies below follow the documented wire format. The real `openai` SDK builds the request,
parses the response and maps the status codes; only the transport is replaced, so nothing here
can reach a network.
"""

import json
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic import SecretStr

from tests import fake_secrets
from warden.config import Settings
from warden.identity.broker import redact
from warden.providers import pricing
from warden.providers.base import (
    AssistantMessage,
    Completion,
    ProviderError,
    ToolResult,
    ToolResultsMessage,
    ToolSchema,
    Usage,
    UserMessage,
)
from warden.providers.factory import ProviderConfigError, build_provider_factory
from warden.providers.openai_compat import (
    OPENAI_MAX_RETRIES,
    OpenAICompatProvider,
    to_chat_messages,
    to_chat_tools,
)
from warden.providers.pricing import ModelPrice, cost_usd

LOCAL = "http://localhost:11434/v1"
OPENAI = "https://api.openai.com/v1"
ONE_TURN = [UserMessage(text="go")]


def _call(
    name: str = "read_file", arguments: Any = '{"path": "a.py"}', id: str = "call_1"
) -> dict[str, Any]:
    return {"id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _body(
    *,
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = "stop",
    usage: dict[str, Any] | None = None,
    **message: Any,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content, **message}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "qwen2.5-coder:7b",
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


class _Wire:
    """One scripted reply for every request, and the requests that arrived."""

    def __init__(self, body: Any, *, status: int = 200, content_type: str = "application/json"):
        self.requests: list[dict[str, Any]] = []
        self._body, self._status, self._type = body, status, content_type

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        raw = self._body if isinstance(self._body, str) else json.dumps(self._body)
        return httpx2.Response(
            self._status,
            content=raw.encode(),
            headers={"content-type": self._type, "retry-after-ms": "1"},
        )

    def provider(self, base_url: str = LOCAL, *, max_retries: int = 0) -> OpenAICompatProvider:
        client = AsyncOpenAI(
            api_key="x",
            base_url=base_url,
            max_retries=max_retries,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle)),
        )
        return OpenAICompatProvider(client, model="qwen2.5-coder:7b")


async def _complete(body: dict[str, Any]) -> Completion:
    return await _Wire(body).provider().generate(ONE_TURN)


# --- request ---------------------------------------------------------------------------------


def test_a_conversation_is_rendered_in_the_chat_format() -> None:
    raw = {"role": "assistant", "tool_calls": [_call(), _call(id="call_2")]}
    rendered = to_chat_messages(
        [
            UserMessage(text="spec"),
            UserMessage(text="plan"),
            AssistantMessage(raw_content=raw),
            ToolResultsMessage(
                results=[
                    ToolResult(tool_call_id="call_1", content="ok"),
                    ToolResult(tool_call_id="call_2", content="no such file", is_error=True),
                ]
            ),
        ],
        system="rules",
    )
    assert rendered == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "spec"},
        {"role": "user", "content": "plan"},
        raw,
        # One message per result: this API has no way to put two in one.
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        # And no error flag, so the failure has to be in the text.
        {"role": "tool", "tool_call_id": "call_2", "content": "[tool error] no such file"},
    ]


def test_tools_are_wrapped_as_functions() -> None:
    schema = {"type": "object", "properties": {"path": {"type": "string"}}}
    assert to_chat_tools([ToolSchema(name="read_file", description="d", input_schema=schema)]) == [
        {
            "type": "function",
            "function": {"name": "read_file", "description": "d", "parameters": schema},
        }
    ]


@pytest.mark.parametrize(
    ("base_url", "sent", "absent"),
    [
        (OPENAI, "max_completion_tokens", "max_tokens"),
        (LOCAL, "max_tokens", "max_completion_tokens"),
    ],
)
async def test_the_output_limit_uses_the_name_each_server_honours(
    base_url: str, sent: str, absent: str
) -> None:
    wire = _Wire(_body(content="hi"))
    await wire.provider(base_url).generate(ONE_TURN, max_tokens=123)
    assert wire.requests[0][sent] == 123
    assert absent not in wire.requests[0]
    assert "tools" not in wire.requests[0]


# --- response --------------------------------------------------------------------------------


async def test_a_text_answer_is_mapped() -> None:
    completion = await _complete(_body(content="hello"))
    assert completion.provider == "openai_compat"
    assert completion.model == completion.requested_model == "qwen2.5-coder:7b"
    assert (completion.stop_reason, completion.text) == ("end_turn", "hello")
    assert completion.tool_calls == []


@pytest.mark.parametrize("finish_reason", ["tool_calls", "stop"])
async def test_tool_calls_are_read_whatever_the_server_calls_the_stop(finish_reason: str) -> None:
    """Some compatible servers answer `stop` on a turn that does call tools."""
    completion = await _complete(_body(tool_calls=[_call()], finish_reason=finish_reason))
    assert completion.stop_reason == "tool_use"
    assert [(c.id, c.name, c.arguments) for c in completion.tool_calls] == [
        ("call_1", "read_file", {"path": "a.py"})
    ]


@pytest.mark.parametrize("arguments", ["{not json", '["a"]', "", "null"])
async def test_arguments_that_are_not_an_object_become_empty(arguments: str) -> None:
    """The tool's own schema then refuses the call and tells the model which field is missing."""
    completion = await _complete(_body(tool_calls=[_call(arguments=arguments)]))
    assert completion.tool_calls[0].arguments == {}


async def test_a_turn_cut_by_the_limit_never_runs_its_tool_calls() -> None:
    completion = await _complete(
        _body(tool_calls=[_call(arguments='{"path": "a')], finish_reason="length")
    )
    assert completion.stop_reason == "max_tokens"
    assert completion.tool_calls == []


@pytest.mark.parametrize(
    ("body", "explanation"),
    [
        (_body(refusal="I can't help with that."), "I can't help with that."),
        (_body(finish_reason="content_filter"), None),
    ],
)
async def test_a_refusal_is_a_refusal(body: dict[str, Any], explanation: str | None) -> None:
    completion = await _complete(body)
    assert completion.stop_reason == "refusal"
    assert completion.refusal is not None
    assert completion.refusal.explanation == explanation


async def test_cached_tokens_are_not_counted_twice() -> None:
    """This API includes them in prompt_tokens; `Usage` keeps the two apart."""
    completion = await _complete(
        _body(
            content="x",
            usage={
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 60},
            },
        )
    )
    assert completion.usage.input_tokens == 40
    assert completion.usage.cache_read_input_tokens == 60
    assert completion.usage.output_tokens == 20


async def test_the_raw_turn_survives_json_and_goes_back_as_it_came() -> None:
    completion = await _complete(_body(content="thinking", tool_calls=[_call()], reasoning="why"))
    stored = json.loads(json.dumps(completion.raw_content))
    # `reasoning` is not in the SDK's types: a server's own fields must survive too (ADR-016).
    assert stored["reasoning"] == "why"
    wire = _Wire(_body(content="done"))
    await wire.provider().generate([*ONE_TURN, AssistantMessage(raw_content=stored)])
    assert wire.requests[0]["messages"][1] == stored


# --- failures --------------------------------------------------------------------------------


def _without_usage(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "usage"}


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ({"error": {"message": "upstream down", "code": 502}}, "no choices"),
        ({**_body(), "choices": []}, "no choices"),
        (_body(finish_reason=None), "finish_reason"),
        (_body(finish_reason="something_new"), "something_new"),
        (_body(finish_reason="tool_calls"), "tool_calls"),
        (_body(tool_calls=[_call(id="")]), "without an id"),
        # No usage means the call cannot be priced, and an unpriced call hides from the cap.
        (_without_usage(_body(content="x")), "usage"),
    ],
)
async def test_an_unusable_response_is_a_provider_error(body: dict[str, Any], match: str) -> None:
    with pytest.raises(ProviderError, match=match) as caught:
        await _complete(body)
    assert caught.value.provider == "openai_compat"


async def test_an_unusable_response_still_carries_what_it_cost() -> None:
    with pytest.raises(ProviderError) as caught:
        await _complete(_body(finish_reason="something_new"))
    assert caught.value.usage is not None
    assert caught.value.usage.input_tokens == 100


async def test_a_page_that_is_not_the_api_is_a_provider_error() -> None:
    """A base URL without /v1 often answers 200 with a web page."""
    wire = _Wire("<html>hello</html>", content_type="text/html")
    with pytest.raises(ProviderError, match="base URL"):
        await wire.provider().generate(ONE_TURN)


async def test_an_http_error_keeps_its_status_after_the_sdk_retries() -> None:
    wire = _Wire({"error": {"message": "slow down"}}, status=429)
    with pytest.raises(ProviderError) as caught:
        await wire.provider(max_retries=OPENAI_MAX_RETRIES).generate(ONE_TURN)
    assert (caught.value.status_code, caught.value.error_type) == (429, "RateLimitError")
    assert len(wire.requests) == 1 + OPENAI_MAX_RETRIES


# --- configuration and price -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _prices_are_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "PRICES", dict(pricing.PRICES))


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "warden_provider": "openai_compat",
        "warden_model": "qwen2.5-coder:7b",
        "warden_openai_base_url": LOCAL,
        "warden_openai_input_usd_per_mtok": Decimal("0"),
        "warden_openai_output_usd_per_mtok": Decimal("0"),
        "openai_api_key": SecretStr(""),
    }
    base.update(values)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg, arg-type]


def _build(**values: object) -> OpenAICompatProvider:
    provider = build_provider_factory(_settings(**values))()
    assert isinstance(provider, OpenAICompatProvider)
    return provider


def test_a_local_server_needs_no_key_and_may_be_declared_free() -> None:
    provider = _build()
    assert str(provider._client.base_url).startswith(LOCAL)
    assert provider._client.max_retries == OPENAI_MAX_RETRIES == 2
    assert pricing.PRICES["qwen2.5-coder:7b"].output_per_mtok == 0


@pytest.mark.parametrize(
    "missing", ["warden_openai_input_usd_per_mtok", "warden_openai_output_usd_per_mtok"]
)
def test_a_model_without_a_declared_price_is_refused(missing: str) -> None:
    with pytest.raises(ProviderConfigError, match=missing.upper()):
        _build(**{missing: None})


@pytest.mark.parametrize("key", ["", "  "])
def test_openai_itself_needs_a_key(key: str) -> None:
    with pytest.raises(ProviderConfigError, match="OPENAI_API_KEY is not set"):
        _build(warden_openai_base_url=OPENAI, openai_api_key=SecretStr(key))


@pytest.mark.parametrize("model", ["claude-opus-5-5", "fake-model"])
def test_a_model_that_already_has_a_price_is_refused(model: str) -> None:
    """Above all the default WARDEN_MODEL, left in place when only the provider was changed."""
    before = dict(pricing.PRICES)
    with pytest.raises(ProviderConfigError, match="WARDEN_MODEL"):
        _build(warden_model=model)
    assert before == pricing.PRICES


def test_the_provider_can_be_built_twice_in_one_process() -> None:
    _build()
    _build()


def test_a_declared_price_cannot_change_within_a_process() -> None:
    _build()
    with pytest.raises(ProviderConfigError, match="WARDEN_MODEL"):
        _build(warden_openai_input_usd_per_mtok=Decimal("1"))


def test_the_declared_price_is_what_a_call_costs_cached_or_not() -> None:
    _build(
        warden_openai_input_usd_per_mtok=Decimal("2"),
        warden_openai_output_usd_per_mtok=Decimal("8"),
    )
    assert pricing.PRICES["qwen2.5-coder:7b"] == ModelPrice(Decimal(2), Decimal(8), Decimal(2))
    usage = Usage(input_tokens=500_000, cache_read_input_tokens=500_000, output_tokens=1_000_000)
    assert cost_usd("qwen2.5-coder:7b", usage) == Decimal("10.000000")


@pytest.mark.parametrize("raw", ["-1", "NaN", "Infinity"])
def test_a_price_that_would_break_the_cap_is_refused(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("WARDEN_OPENAI_INPUT_USD_PER_MTOK", raw)
    with pytest.raises(ValueError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_an_empty_price_from_compose_means_not_declared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WARDEN_OPENAI_INPUT_USD_PER_MTOK", "")
    assert Settings(_env_file=None).warden_openai_input_usd_per_mtok is None  # type: ignore[call-arg]


def test_the_key_is_redacted_by_value() -> None:
    secret = "plain-looking-" + fake_secrets.openai_style_key()[3:20]
    settings = _settings(openai_api_key=SecretStr(secret))
    assert secret not in redact(f"key is {secret}", settings=settings)
    assert secret not in repr(settings)
