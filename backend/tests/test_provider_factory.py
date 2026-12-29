"""providers/factory.py and the provider-related Settings: what runs, and when it refuses to.

No Postgres and no Docker. Every Settings is built with explicit values and `_env_file=None`
(never a bare `Settings()`): a bare one reads the developer's real `.env`, which is exactly the
file these tests must not depend on.
"""

import os
import pathlib
from decimal import Decimal

import pytest
from pydantic import SecretStr, ValidationError

from tests import fake_secrets
from warden.config import Settings, get_settings
from warden.providers import anthropic as anthropic_module
from warden.providers.anthropic import ANTHROPIC_MAX_RETRIES, AnthropicProvider
from warden.providers.base import UserMessage
from warden.providers.factory import ProviderConfigError, build_provider_factory

ONE_TURN = [UserMessage(text="go")]

TWO_STEP_SCRIPT = """\
script:
  - tool_call: { name: read_file, args: { path: "a.txt" } }
  - text: "done"
"""


def _settings(**values: object) -> Settings:
    """Settings(...) with every field the factory reads explicit and no `.env` involved.

    Takes `object` and forwards it: this repo runs mypy without the pydantic plugin, so a typed
    wrapper would only move the same problem (see tests/test_broker.py::_settings_with).
    """
    base: dict[str, object] = {
        "warden_provider": "fake",
        "warden_model": "claude-opus-5-5",
        "warden_daily_spend_cap_usd": Decimal("2.00"),
        "anthropic_api_key": SecretStr(""),
    }
    base.update(values)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg, arg-type]


def _from_environment() -> Settings:
    """Settings read from os.environ only (monkeypatched by the test), never from a `.env`.

    `_env_file` is a pydantic-settings init option the type checker cannot see without the
    plugin, hence the ignore.
    """
    return Settings(_env_file=None)  # type: ignore[call-arg]


class _RecordingClient:
    """Stands in for anthropic.AsyncAnthropic: records constructions, never opens a socket."""

    instances: list["_RecordingClient"] = []

    def __init__(self, *, api_key: str, max_retries: int | None = None) -> None:
        self.api_key = api_key
        self.max_retries = max_retries
        type(self).instances.append(self)


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingClient]:
    _RecordingClient.instances = []
    monkeypatch.setattr("anthropic.AsyncAnthropic", _RecordingClient)
    return _RecordingClient


@pytest.fixture
def script(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / "script.yaml"
    path.write_text(TWO_STEP_SCRIPT, encoding="utf-8")
    return path


def test_the_defaults_spend_nothing_and_match_the_adapter() -> None:
    fields = Settings.model_fields
    assert fields["warden_provider"].default == "fake"
    assert fields["warden_daily_spend_cap_usd"].default == Decimal("2.00")
    assert fields["warden_model"].default == anthropic_module.DEFAULT_MODEL


def test_settings_read_the_warden_variables_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WARDEN_PROVIDER", "anthropic")
    monkeypatch.setenv("WARDEN_MODEL", "claude-sonnet-5")
    monkeypatch.setenv("WARDEN_DAILY_SPEND_CAP_USD", "3.50")

    settings = _from_environment()

    assert settings.warden_provider == "anthropic"
    assert settings.warden_model == "claude-sonnet-5"
    assert settings.warden_daily_spend_cap_usd == Decimal("3.50")
    assert isinstance(settings.warden_daily_spend_cap_usd, Decimal)


def test_an_unknown_provider_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WARDEN_PROVIDER", "openai")
    with pytest.raises(ValidationError):
        _from_environment()


@pytest.mark.parametrize("raw", ["-0.01", "NaN", "Infinity"])
def test_a_negative_or_non_finite_cap_is_refused(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("WARDEN_DAILY_SPEND_CAP_USD", raw)
    with pytest.raises(ValidationError):
        _from_environment()


def test_a_zero_cap_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero is the kill switch: claim nothing at all."""
    monkeypatch.setenv("WARDEN_DAILY_SPEND_CAP_USD", "0")
    assert _from_environment().warden_daily_spend_cap_usd == Decimal("0")


def test_the_key_never_appears_in_the_settings_repr() -> None:
    key = fake_secrets.anthropic_key()
    settings = _settings(anthropic_api_key=SecretStr(key))
    assert key not in repr(settings)
    assert key not in str(settings)


async def test_fake_builds_a_fresh_provider_from_the_script_for_every_task(
    script: pathlib.Path,
) -> None:
    factory = build_provider_factory(_settings(), fake_script=script)

    first, second = factory(), factory()

    assert first is not second
    assert first.name == "fake" and second.name == "fake"
    # Each one starts at the script's first step: the cursors are independent.
    for provider in (first, second):
        step = await provider.generate(ONE_TURN)
        assert [call.name for call in step.tool_calls] == ["read_file"]


@pytest.mark.parametrize("missing", [None, "no-such-script.yaml"])
def test_fake_without_a_usable_script_fails_at_build_time(
    tmp_path: pathlib.Path, missing: str | None
) -> None:
    fake_script = None if missing is None else tmp_path / missing
    # Raised by build_provider_factory itself, not later when the factory is called.
    with pytest.raises(ProviderConfigError):
        build_provider_factory(_settings(), fake_script=fake_script)


@pytest.mark.parametrize("key", ["", "   "])
def test_anthropic_without_a_key_fails_before_any_client_exists(
    recorder: type[_RecordingClient], key: str
) -> None:
    # A whitespace-only key is no key: it would build a client whose first call is a paid 401.
    settings = _settings(warden_provider="anthropic", anthropic_api_key=SecretStr(key))
    with pytest.raises(ProviderConfigError, match="ANTHROPIC_API_KEY is not set"):
        build_provider_factory(settings)
    assert recorder.instances == []


def test_anthropic_with_an_unpriced_model_fails_before_any_client_exists(
    recorder: type[_RecordingClient],
) -> None:
    settings = _settings(
        warden_provider="anthropic",
        warden_model="claude-not-priced",
        anthropic_api_key=SecretStr(fake_secrets.anthropic_key()),
    )
    with pytest.raises(ProviderConfigError, match="claude-not-priced"):
        build_provider_factory(settings)
    assert recorder.instances == []


def test_anthropic_with_a_zero_priced_model_fails_before_any_client_exists(
    recorder: type[_RecordingClient],
) -> None:
    """fake-model is priced at zero: under a real provider its rows would never move the cap."""
    settings = _settings(
        warden_provider="anthropic",
        warden_model="fake-model",
        anthropic_api_key=SecretStr(fake_secrets.anthropic_key()),
    )
    with pytest.raises(ProviderConfigError, match="fake-model") as excinfo:
        build_provider_factory(settings)
    # The message names the offending model once, and must not list it as a valid choice.
    assert str(excinfo.value).count("fake-model") == 1
    assert recorder.instances == []


def test_anthropic_builds_one_provider_with_the_configured_model_and_key(
    recorder: type[_RecordingClient],
) -> None:
    key = fake_secrets.anthropic_key()
    settings = _settings(
        warden_provider="anthropic",
        warden_model="claude-sonnet-5",
        anthropic_api_key=SecretStr(key),
    )

    factory = build_provider_factory(settings)

    first, second = factory(), factory()
    assert first is second
    assert len(recorder.instances) == 1
    assert recorder.instances[0].api_key == key
    assert isinstance(first, AnthropicProvider)
    assert first._model == "claude-sonnet-5"


def test_the_suite_never_sees_a_real_provider() -> None:
    """Pins the conftest hook: the owner's .env must not turn `make test` into a paid run.

    The os.environ asserts are what fail without the hook on any machine (the Settings defaults
    alone are already fake); subprocess workers inherit exactly these variables.
    """
    assert os.environ.get("WARDEN_PROVIDER") == "fake"
    assert os.environ.get("ANTHROPIC_API_KEY") == ""
    assert os.environ.get("OPENAI_API_KEY") == ""
    assert os.environ.get("WARDEN_FALLBACK_PROVIDER") == ""
    assert os.environ.get("WARDEN_DAILY_SPEND_CAP_USD") == "1000000"
    assert os.environ.get("WARDEN_TASK_MAX_USD") == "1.00"
    settings = get_settings()
    assert settings.warden_provider == "fake"
    assert settings.anthropic_api_key.get_secret_value() == ""


def test_the_factory_pins_the_sdk_retries() -> None:
    """Decision 2 of ADR-035 ("the SDK already retried") must not rest on an SDK default."""
    settings = _settings(
        warden_provider="anthropic", anthropic_api_key=SecretStr(fake_secrets.anthropic_key())
    )

    provider = build_provider_factory(settings)()

    assert isinstance(provider, AnthropicProvider)
    assert provider._client.max_retries == ANTHROPIC_MAX_RETRIES == 2


def test_a_provider_built_without_a_client_pins_the_sdk_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one construction path that does not go through the factory (ADR-035 decision 2)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake_secrets.anthropic_key())

    assert AnthropicProvider()._client.max_retries == ANTHROPIC_MAX_RETRIES
