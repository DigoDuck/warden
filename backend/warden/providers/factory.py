"""Builds the model provider a process runs with. The one place that decides whether a process
can spend money, and the one place that refuses to start when it cannot do so safely."""

import pathlib
from collections.abc import Callable

from warden.config import Settings
from warden.providers.base import ModelProvider
from warden.providers.fake import FakeProvider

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
    # Skeleton: ignores everything, so the tests written next fail on assertions.
    return lambda: FakeProvider([], source="skeleton")
