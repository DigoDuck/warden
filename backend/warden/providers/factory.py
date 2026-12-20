"""Builds the model provider a process runs with. The one place that decides whether a process
can spend money, and the one place that refuses to start when it cannot do so safely."""

import pathlib
from collections.abc import Callable
from typing import assert_never

from warden.config import Settings
from warden.providers.base import ModelProvider
from warden.providers.fake import FakeProvider
from warden.providers.pricing import PRICES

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
    match settings.warden_provider:
        case "fake":
            # Checked now, not at the first task: a worker with a bad script would otherwise
            # start, claim a task and only then fail it.
            if fake_script is None or not fake_script.is_file():
                raise ProviderConfigError(f"the fake provider needs a script; got {fake_script}")
            script = fake_script
            # A fresh provider per task: FakeProvider is stateful (a cursor into its script),
            # and a resumed task must not inherit another task's position (ADR-010).
            return lambda: FakeProvider.from_yaml(script, resume_aware=resume_aware)
        case "anthropic":
            # Everything that can be checked without spending is checked here, at startup, so a
            # misconfigured paid worker exits non-zero before it claims anything.
            key = settings.anthropic_api_key.get_secret_value()
            if not key:
                raise ProviderConfigError(_NO_KEY)
            # The price is checked BEFORE the first call: cost_usd() raising after the call
            # means a paid call with no model_calls row, invisible to the spend cap.
            if settings.warden_model not in PRICES:
                known = ", ".join(sorted(PRICES))
                raise ProviderConfigError(
                    f"WARDEN_MODEL={settings.warden_model!r} has no price; known: {known}"
                )
            from anthropic import AsyncAnthropic

            from warden.providers.anthropic import AnthropicProvider

            # One instance for every task: it is stateless, and one client means one pool.
            provider = AnthropicProvider(AsyncAnthropic(api_key=key), model=settings.warden_model)
            return lambda: provider
        case _:
            assert_never(settings.warden_provider)
