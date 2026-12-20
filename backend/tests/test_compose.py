"""The Compose file passes provider settings and secrets to the worker by interpolation only.

No database and no Docker: the file is parsed as YAML. `yaml.safe_load` resolves the `<<` merge
keys, so `api` and `worker` show the environment they would really get.
"""

import pathlib
import re
from decimal import Decimal

import pytest
import yaml

from warden.config import Settings

REPO = pathlib.Path(__file__).resolve().parents[2]

# The six variables only the worker holds (D11).
WORKER_VARIABLES = (
    "WARDEN_PROVIDER",
    "WARDEN_MODEL",
    "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN",
    "GITHUB_REPO",
    "GITHUB_API_URL",
)


@pytest.fixture(scope="module")
def services() -> dict[str, dict[str, object]]:
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    return compose["services"]


def _environment(services: dict[str, dict[str, object]], name: str) -> dict[str, str]:
    env = services[name]["environment"]
    assert isinstance(env, dict)
    return {key: str(value) for key, value in env.items()}


def test_the_worker_gets_provider_settings_and_secrets_only_by_interpolation(
    services: dict[str, dict[str, object]],
) -> None:
    env = _environment(services, "worker")
    for name in WORKER_VARIABLES:
        # Only `${NAME}` or `${NAME:-default}` for its own name: a literal value (a pasted key)
        # can never be committed here.
        assert name in env, f"{name} is not passed to the worker"
        assert re.fullmatch(rf"\$\{{{name}(:-[^}}]*)?\}}", env[name]), (
            f"{name} must be an interpolation of itself, got {env[name]!r}"
        )


def test_the_api_gets_the_cap_but_no_secret(services: dict[str, dict[str, object]]) -> None:
    env = _environment(services, "api")
    assert "WARDEN_DAILY_SPEND_CAP_USD" in env
    for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "WARDEN_PROVIDER"):
        assert name not in env, f"{name} must not reach the api"


def test_compose_defaults_match_the_settings_defaults(
    services: dict[str, dict[str, object]],
) -> None:
    env = _environment(services, "worker") | _environment(services, "api")
    defaults: dict[str, str] = {}
    for name in ("WARDEN_PROVIDER", "WARDEN_MODEL", "WARDEN_DAILY_SPEND_CAP_USD"):
        # Compose turns an unset `${VAR:-}` into an empty string, which pydantic reads as an
        # invalid value, so each default must be spelled out and equal to the Settings one.
        assert name in env, f"{name} is not passed by Compose"
        match = re.fullmatch(rf"\$\{{{name}:-([^}}]+)\}}", env[name])
        assert match, f"{name} needs a non-empty default, got {env[name]!r}"
        defaults[name] = match.group(1)

    fields = Settings.model_fields
    assert defaults["WARDEN_PROVIDER"] == fields["warden_provider"].default
    assert defaults["WARDEN_MODEL"] == fields["warden_model"].default
    assert (
        Decimal(defaults["WARDEN_DAILY_SPEND_CAP_USD"])
        == fields["warden_daily_spend_cap_usd"].default
    )


def test_env_files_never_enter_a_build_context() -> None:
    lines = (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in [line.strip() for line in lines]
