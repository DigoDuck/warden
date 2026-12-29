"""Builds the model provider a process runs with. The one place that decides whether a process
can spend money, and the one place that refuses to start when it cannot do so safely."""

import pathlib
from collections.abc import Callable
from typing import Literal, assert_never

from warden.config import Settings
from warden.providers.base import ModelProvider
from warden.providers.fake import FakeProvider
from warden.providers.pricing import PRICES, ModelPrice, declare_price
from warden.providers.router import ModelTiers

_NO_KEY = (
    "ANTHROPIC_API_KEY is not set. Put it in the .env file at the repository root, or use the "
    "fake provider (WARDEN_PROVIDER=fake, `make demo-fake`, `make evals-coding PROVIDER=fake`), "
    "which needs no key and costs nothing."
)


class ProviderConfigError(RuntimeError):
    """The configured provider cannot run. Raised at startup, before any task is claimed;
    entry points turn it into SystemExit."""


def build_provider_factory(
    settings: Settings,
    *,
    fake_script: pathlib.Path | None = None,
    resume_aware: bool = False,
) -> Callable[[], ModelProvider]:
    if settings.warden_provider == "fake":
        # Checked now, not at the first task: a worker with a bad script would otherwise
        # start, claim a task and only then fail it.
        if fake_script is None or not fake_script.is_file():
            raise ProviderConfigError(f"the fake provider needs a script; got {fake_script}")
        script = fake_script
        # A fresh provider per task: FakeProvider is stateful (a cursor into its script),
        # and a resumed task must not inherit another task's position (ADR-010).
        # A configured fallback is ignored: a run asked to cost nothing must not find a way to.
        return lambda: FakeProvider.from_yaml(script, resume_aware=resume_aware)

    provider = _build(settings.warden_provider, settings, settings.warden_model, "WARDEN_MODEL")
    if settings.warden_fallback_provider:
        from warden.providers.resilient import CircuitBreaker, ResilientProvider

        if settings.warden_fallback_provider == settings.warden_provider:
            raise ProviderConfigError(
                f"WARDEN_FALLBACK_PROVIDER={settings.warden_fallback_provider!r} is the provider "
                "it would stand in for"
            )
        if not settings.warden_fallback_model:
            raise ProviderConfigError(
                "WARDEN_FALLBACK_PROVIDER needs WARDEN_FALLBACK_MODEL: a model name means "
                "nothing to another provider, so there is no default"
            )
        provider = ResilientProvider(
            provider,
            # Everything about it is checked now too. A fallback that cannot run would otherwise
            # be found out during the outage it exists for.
            _build(
                settings.warden_fallback_provider,
                settings,
                settings.warden_fallback_model,
                "WARDEN_FALLBACK_MODEL",
            ),
            CircuitBreaker(),
        )
    # One instance for every task. The adapters are stateless and one client means one pool; the
    # circuit breaker is the opposite, it only works if every task shares what it remembers.
    return lambda: provider


def model_tiers(settings: Settings) -> ModelTiers:
    """The models the routing strategies choose between. Refuses at startup what would otherwise
    fail the first task that asks for a strategy."""
    match settings.warden_provider:
        case "fake":
            # The same scripted model twice: a strategy, its record and its escalation can all be
            # rehearsed without spending.
            return ModelTiers("fake-model", "fake-model")
        case "openai_compat":
            if settings.warden_cheap_model:
                raise ProviderConfigError(
                    "WARDEN_CHEAP_MODEL does not work with WARDEN_PROVIDER=openai_compat: only one "
                    "price can be declared, and the spend cap needs one for each model"
                )
            return ModelTiers(settings.warden_model)
        case "anthropic":
            from warden.providers.anthropic import DEFAULT_CHEAP_MODEL

            cheap = settings.warden_cheap_model or DEFAULT_CHEAP_MODEL
            _require_price(cheap, "WARDEN_CHEAP_MODEL")
            strong = settings.warden_model
            return ModelTiers(strong, cheap if cheap != strong else None)
        case _:
            assert_never(settings.warden_provider)


def _require_price(model: str, variable: str) -> None:
    """The price is checked BEFORE the first call: cost_usd() raising after the call means a paid
    call with no model_calls row, invisible to the spend cap. A zero price (fake-model) counts as
    unpriced here too: its rows would cost 0 and never move the cap. `known` leaves those out so
    the message never offers them."""
    billable = {
        name
        for name, price in PRICES.items()
        if price.input_per_mtok > 0 or price.output_per_mtok > 0
    }
    if model not in billable:
        known = ", ".join(sorted(billable))
        raise ProviderConfigError(f"{variable}={model!r} has no price; known: {known}")


def _build(
    kind: Literal["anthropic", "openai_compat"], settings: Settings, model: str, variable: str
) -> ModelProvider:
    """A provider that can spend, with everything that can be checked without spending checked
    here, at startup, so a misconfigured paid worker exits non-zero before it claims anything.
    `variable` is the setting `model` came from, for the messages."""
    match kind:
        case "anthropic":
            return _build_anthropic(settings, model, variable)
        case "openai_compat":
            return _build_openai_compat(settings, model, variable)
        case _:
            assert_never(kind)


def _build_anthropic(settings: Settings, model: str, variable: str) -> ModelProvider:
    key = settings.anthropic_api_key.get_secret_value()
    # strip(): a whitespace-only key is no key, and would only fail at the first
    # (paid) call with a 401.
    if not key.strip():
        raise ProviderConfigError(_NO_KEY)
    _require_price(model, variable)
    from anthropic import AsyncAnthropic

    from warden.providers.anthropic import ANTHROPIC_MAX_RETRIES, AnthropicProvider

    # max_retries is explicit, not the SDK default: ADR-035 decision 2 ("the SDK already
    # retried, so the control plane never does") rests on this number, and a version
    # bump must not be able to change it silently.
    client = AsyncAnthropic(api_key=key, max_retries=ANTHROPIC_MAX_RETRIES)
    return AnthropicProvider(client, model=model)


def _build_openai_compat(settings: Settings, model: str, variable: str) -> ModelProvider:
    from openai import AsyncOpenAI

    from warden.providers.openai_compat import (
        OPENAI_BASE_URL,
        OPENAI_MAX_RETRIES,
        OpenAICompatProvider,
    )

    key = settings.openai_api_key.get_secret_value().strip()
    base_url = settings.warden_openai_base_url.rstrip("/")
    if not key and base_url == OPENAI_BASE_URL:
        raise ProviderConfigError(
            "OPENAI_API_KEY is not set. Put it in the .env file at the repository root, "
            "or point WARDEN_OPENAI_BASE_URL at a server that needs no key."
        )
    input_price = settings.warden_openai_input_usd_per_mtok
    output_price = settings.warden_openai_output_usd_per_mtok
    if input_price is None or output_price is None:
        raise ProviderConfigError(
            f"no price for {variable}={model!r}: set "
            "WARDEN_OPENAI_INPUT_USD_PER_MTOK and WARDEN_OPENAI_OUTPUT_USD_PER_MTOK "
            "(0 for a local model), or the spend cap cannot count its calls"
        )
    try:
        # Cached input at the full input price: the discount varies by server, and
        # counting too much is the safe side of a spend cap.
        declare_price(model, ModelPrice(input_price, output_price, input_price))
    except ValueError as exc:
        # Most likely the default model, left there when only the provider was changed.
        raise ProviderConfigError(
            f"{variable}={model!r} already has another price; name a "
            "model that the server at WARDEN_OPENAI_BASE_URL has"
        ) from exc
    # The SDK refuses to be built without a key; servers that need none ignore it.
    client = AsyncOpenAI(
        api_key=key or "not-needed", base_url=base_url, max_retries=OPENAI_MAX_RETRIES
    )
    return OpenAICompatProvider(client, model=model)
