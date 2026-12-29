"""providers/resilient.py: the circuit breaker, and when a call may move to the fallback.

The primary is the real Anthropic adapter and the fallback the real OpenAI-compatible one, each
over HTTP on 127.0.0.1. Failures are caused, not simulated: a server that answers 500, a closed
port, a rejected key. What was contacted is counted on the servers.
"""

import pathlib
import socket
from collections.abc import Iterator
from decimal import Decimal

import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from pydantic import SecretStr

from tests import fake_secrets
from tests.anthropic_stub import AnthropicStub, StubReply, error_reply, message_reply
from tests.test_openai_compat import _body
from warden.config import Settings
from warden.providers import pricing
from warden.providers.anthropic import AnthropicProvider
from warden.providers.base import AssistantMessage, Message, ProviderError, UserMessage
from warden.providers.factory import ProviderConfigError, build_provider_factory
from warden.providers.openai_compat import OpenAICompatProvider
from warden.providers.pricing import ModelPrice
from warden.providers.resilient import CircuitBreaker, ResilientProvider

ONE_TURN: list[Message] = [UserMessage(text="go")]


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _local_traffic_skips_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


def _down() -> StubReply:
    return error_reply(500, "api_error", "down")


def _ok(text: str = "primary") -> StubReply:
    return message_reply(text=text)


def _chat(times: int = 1) -> list[StubReply]:
    return [StubReply(200, _body(content="fallback"))] * times


def _pair(
    primary_url: str,
    fallback_url: str,
    *,
    breaker: CircuitBreaker | None = None,
    max_retries: int = 0,
) -> ResilientProvider:
    return ResilientProvider(
        AnthropicProvider(
            AsyncAnthropic(api_key="x", base_url=primary_url, max_retries=max_retries),
            model="claude-opus-5-5",
        ),
        OpenAICompatProvider(
            AsyncOpenAI(api_key="x", base_url=f"{fallback_url}/v1", max_retries=0),
            model="qwen2.5-coder:7b",
        ),
        breaker or CircuitBreaker(),
    )


@pytest.fixture
def closed_port() -> Iterator[str]:
    """An address nothing listens on: bound, so nobody else can take it, and never listening."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


# --- the breaker -----------------------------------------------------------------------------


def test_the_breaker_opens_only_on_consecutive_failures() -> None:
    breaker = CircuitBreaker(threshold=3, clock=_Clock())
    for outcome in (breaker.failed, breaker.failed, breaker.succeeded, breaker.failed):
        outcome()
    breaker.failed()
    assert breaker.allows()
    breaker.failed()
    assert not breaker.allows()


def test_after_the_cooldown_one_caller_probes_and_the_rest_still_wait() -> None:
    clock = _Clock()
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=60, clock=clock)
    breaker.failed()
    clock.now += 59.9
    assert not breaker.allows()
    clock.now += 0.1
    assert breaker.allows()
    assert not breaker.allows()


def test_a_failed_probe_opens_it_again_for_a_full_cooldown() -> None:
    clock = _Clock()
    breaker = CircuitBreaker(threshold=3, cooldown_seconds=60, clock=clock)
    for _ in range(3):
        breaker.failed()
    clock.now += 60
    assert breaker.allows()
    clock.now += 5
    breaker.failed()
    clock.now += 59
    assert not breaker.allows()
    clock.now += 1
    assert breaker.allows()
    breaker.succeeded()
    assert breaker.allows() and breaker.allows()


# --- falling back ----------------------------------------------------------------------------


async def test_the_circuit_opens_skips_the_dead_provider_and_closes_when_it_recovers() -> None:
    clock = _Clock()
    primary = AnthropicStub([_down(), _down(), _down(), _ok(), _ok()])
    fallback = AnthropicStub(_chat(4))
    with primary.serve() as primary_url, fallback.serve() as fallback_url:
        provider = _pair(primary_url, fallback_url, breaker=CircuitBreaker(clock=clock))

        for _ in range(3):
            answer = await provider.generate(ONE_TURN)
            assert (answer.provider, answer.text) == ("openai_compat", "fallback")
            assert answer.fallback is not None and answer.fallback.error is not None
            assert answer.fallback.provider == "anthropic"
            assert answer.fallback.error.status_code == 500
        assert len(primary.requests) == 3

        # Open: the primary is not even asked, and the answer says so.
        skipped = await provider.generate(ONE_TURN)
        assert len(primary.requests) == 3
        assert skipped.fallback is not None and skipped.fallback.error is None
        assert "circuit" in skipped.fallback.reason

        # Half-open: one call goes through, works, and closes it.
        clock.now += 60
        for _ in range(2):
            answer = await provider.generate(ONE_TURN)
            assert (answer.provider, answer.text, answer.fallback) == ("anthropic", "primary", None)
        assert len(primary.requests) == 5
        assert len(fallback.requests) == 4


async def test_a_provider_that_is_not_there_at_all_falls_back(closed_port: str) -> None:
    fallback = AnthropicStub(_chat())
    with fallback.serve() as url:
        answer = await _pair(closed_port, url).generate(ONE_TURN)
    assert answer.text == "fallback"
    assert answer.fallback is not None and answer.fallback.error is not None
    assert answer.fallback.error.error_type == "APIConnectionError"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_a_mistake_on_our_side_never_falls_back(status: int) -> None:
    """A bad key answered by another provider would hide the bad key, at another price."""
    primary = AnthropicStub([error_reply(status, "invalid", "no")] * 4)
    fallback = AnthropicStub(_chat())
    with primary.serve() as primary_url, fallback.serve() as fallback_url:
        provider = _pair(primary_url, fallback_url)
        for _ in range(4):
            with pytest.raises(ProviderError) as caught:
                await provider.generate(ONE_TURN)
            assert caught.value.status_code == status
    # Four in a row and the breaker never opened: the provider did answer.
    assert len(primary.requests) == 4
    assert fallback.requests == []


async def test_when_both_fail_the_error_says_both() -> None:
    primary, fallback = AnthropicStub([_down()]), AnthropicStub([_down()])
    with (
        primary.serve() as primary_url,
        fallback.serve() as fallback_url,
        pytest.raises(ProviderError) as caught,
    ):
        await _pair(primary_url, fallback_url).generate(ONE_TURN)
    assert caught.value.provider == "openai_compat"
    assert caught.value.fallback is not None
    assert caught.value.fallback.provider == "anthropic"


# --- a conversation stays where it started ---------------------------------------------------


def _history(provider: str | None) -> list[Message]:
    return [
        *ONE_TURN,
        AssistantMessage(raw_content={"role": "assistant", "content": "x"}, provider=provider),
        UserMessage(text="more"),
    ]


async def test_a_conversation_of_the_fallback_goes_back_to_it_with_the_primary_healthy() -> None:
    primary, fallback = AnthropicStub([_ok()]), AnthropicStub(_chat())
    with primary.serve() as primary_url, fallback.serve() as fallback_url:
        answer = await _pair(primary_url, fallback_url).generate(_history("openai_compat"))
    assert answer.provider == "openai_compat"
    assert primary.requests == []


@pytest.mark.parametrize("recorded", ["anthropic", None])
async def test_a_conversation_of_the_primary_fails_instead_of_moving(recorded: str | None) -> None:
    """None is a history from before the provider was recorded: only the primary existed."""
    primary, fallback = AnthropicStub([_down()]), AnthropicStub(_chat())
    with (
        primary.serve() as primary_url,
        fallback.serve() as fallback_url,
        pytest.raises(ProviderError) as caught,
    ):
        await _pair(primary_url, fallback_url).generate(_history(recorded))
    assert caught.value.provider == "anthropic"
    assert fallback.requests == []


async def test_a_conversation_of_a_provider_that_is_gone_is_refused_unsent() -> None:
    primary, fallback = AnthropicStub([_ok()]), AnthropicStub(_chat())
    with (
        primary.serve() as primary_url,
        fallback.serve() as fallback_url,
        pytest.raises(ProviderError, match="vanished"),
    ):
        await _pair(primary_url, fallback_url).generate(_history("vanished"))
    assert primary.requests == fallback.requests == []


# --- the SDK's own retries are counted -------------------------------------------------------


async def test_the_retries_the_sdk_made_are_reported() -> None:
    primary = AnthropicStub([_down(), _ok(), _down(), _down(), _down()])
    fallback = AnthropicStub(_chat())
    with primary.serve() as primary_url, fallback.serve() as fallback_url:
        provider = _pair(primary_url, fallback_url, max_retries=2)
        assert (await provider.generate(ONE_TURN)).retries == 1
        answer = await provider.generate(ONE_TURN)
    assert answer.fallback is not None and answer.fallback.error is not None
    assert (answer.retries, answer.fallback.error.retries) == (0, 2)


# --- configuration ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _prices_are_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pricing, "PRICES", dict(pricing.PRICES))


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "warden_provider": "anthropic",
        "warden_model": "claude-opus-5-5",
        "anthropic_api_key": SecretStr(fake_secrets.anthropic_key()),
        "warden_fallback_provider": "openai_compat",
        "warden_fallback_model": "qwen2.5-coder:7b",
        "warden_openai_base_url": "http://localhost:11434/v1",
        "warden_openai_input_usd_per_mtok": Decimal("0"),
        "warden_openai_output_usd_per_mtok": Decimal("0"),
    }
    base.update(values)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg, arg-type]


def test_there_is_no_fallback_unless_asked_for() -> None:
    assert Settings.model_fields["warden_fallback_provider"].default == ""
    provider = build_provider_factory(_settings(warden_fallback_provider=""))()
    assert isinstance(provider, AnthropicProvider)


def test_the_fallback_is_built_with_its_own_model_and_price() -> None:
    factory = build_provider_factory(_settings(warden_openai_input_usd_per_mtok=Decimal("3")))
    provider = factory()
    assert isinstance(provider, ResilientProvider)
    assert provider.name == "anthropic"
    # One instance for every task: the breaker's memory is what makes it a breaker.
    assert factory() is provider
    assert pricing.PRICES["qwen2.5-coder:7b"] == ModelPrice(Decimal(3), Decimal(0), Decimal(3))


def test_the_two_can_be_the_other_way_round() -> None:
    provider = build_provider_factory(
        _settings(
            warden_provider="openai_compat",
            warden_model="qwen2.5-coder:7b",
            warden_fallback_provider="anthropic",
            warden_fallback_model="claude-sonnet-5",
        )
    )()
    assert isinstance(provider, ResilientProvider)
    assert provider.name == "openai_compat"


@pytest.mark.parametrize(
    ("values", "match"),
    [
        ({"warden_fallback_model": ""}, "WARDEN_FALLBACK_MODEL"),
        ({"warden_fallback_provider": "anthropic"}, "WARDEN_FALLBACK_PROVIDER"),
        # Checked at startup like the primary: a fallback that cannot run would otherwise be
        # found out during the outage it exists for.
        ({"warden_openai_input_usd_per_mtok": None}, "WARDEN_OPENAI_INPUT_USD_PER_MTOK"),
        ({"warden_fallback_model": "claude-sonnet-5"}, "WARDEN_FALLBACK_MODEL"),
        ({"warden_openai_base_url": "https://api.openai.com/v1"}, "OPENAI_API_KEY"),
    ],
)
def test_a_fallback_that_cannot_run_is_refused_at_startup(
    values: dict[str, object], match: str
) -> None:
    with pytest.raises(ProviderConfigError, match=match):
        build_provider_factory(_settings(**values))


def test_the_fake_provider_never_falls_back_to_one_that_spends(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "script.yaml"
    script.write_text("script:\n  - text: done\n", encoding="utf-8")
    provider = build_provider_factory(_settings(warden_provider="fake"), fake_script=script)()
    assert provider.name == "fake"
    assert not isinstance(provider, ResilientProvider)
