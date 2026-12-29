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

# The variables only the worker holds (D11, and ADR-038 for the per-task ceiling).
WORKER_VARIABLES = (
    "WARDEN_PROVIDER",
    "WARDEN_MODEL",
    "WARDEN_CHEAP_MODEL",
    "WARDEN_FALLBACK_PROVIDER",
    "WARDEN_FALLBACK_MODEL",
    "WARDEN_TASK_MAX_USD",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "WARDEN_OPENAI_BASE_URL",
    "WARDEN_OPENAI_INPUT_USD_PER_MTOK",
    "WARDEN_OPENAI_OUTPUT_USD_PER_MTOK",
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
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "WARDEN_PROVIDER"):
        assert name not in env, f"{name} must not reach the api"


def test_compose_defaults_match_the_settings_defaults(
    services: dict[str, dict[str, object]],
) -> None:
    env = _environment(services, "worker") | _environment(services, "api")
    defaults: dict[str, str] = {}
    for name in (
        "WARDEN_PROVIDER",
        "WARDEN_MODEL",
        "WARDEN_DAILY_SPEND_CAP_USD",
        "WARDEN_TASK_MAX_USD",
        "WARDEN_LOG_LEVEL",
    ):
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
    assert Decimal(defaults["WARDEN_TASK_MAX_USD"]) == fields["warden_task_max_usd"].default
    assert defaults["WARDEN_LOG_LEVEL"] == fields["warden_log_level"].default


def test_api_and_worker_read_the_same_cap(services: dict[str, dict[str, object]]) -> None:
    # One string, from the shared anchor: a literal override on the worker would let the api
    # answer 429 at one number while the worker claims up to another.
    name = "WARDEN_DAILY_SPEND_CAP_USD"
    assert _environment(services, "worker")[name] == _environment(services, "api")[name]


def test_the_github_api_url_default_matches_the_settings_default(
    services: dict[str, dict[str, object]],
) -> None:
    value = _environment(services, "worker")["GITHUB_API_URL"]
    match = re.fullmatch(r"\$\{GITHUB_API_URL:-([^}]+)\}", value)
    assert match, f"GITHUB_API_URL needs a non-empty default, got {value!r}"
    assert match.group(1) == Settings.model_fields["github_api_url"].default


def test_the_openai_base_url_default_matches_the_settings_default(
    services: dict[str, dict[str, object]],
) -> None:
    value = _environment(services, "worker")["WARDEN_OPENAI_BASE_URL"]
    default = Settings.model_fields["warden_openai_base_url"].default
    assert value == f"${{WARDEN_OPENAI_BASE_URL:-{default}}}"


def test_worker_and_api_do_not_buffer_stdout(services: dict[str, dict[str, object]]) -> None:
    # print() to a pipe is block-buffered. Without this, the worker's startup and spend-cap
    # lines (what `docker compose logs worker` is supposed to show) arrive late or never.
    for name in ("worker", "api"):
        assert _environment(services, name).get("PYTHONUNBUFFERED") == "1"


def test_env_files_never_enter_a_build_context() -> None:
    lines = [
        line.strip() for line in (REPO / ".dockerignore").read_text(encoding="utf-8").splitlines()
    ]
    # `.env` alone matches only at the context root, and `COPY backend/ ./` would bake a
    # backend/.env into the image. `**/` also matches zero directories (Docker docs).
    for pattern in ("**/.env", "**/.env.*", "!**/.env.example"):
        assert pattern in lines, f"{pattern} missing from .dockerignore"
    # The last matching line wins, so the exception must come after the exclusions.
    assert lines.index("!**/.env.example") > lines.index("**/.env.*")


def test_the_worker_has_no_restart_policy(services: dict[str, dict[str, object]]) -> None:
    # A provider error no longer ends the worker (ADR-035), but the worker still dies when it
    # cannot record a failure (database down, or a bug in the terminal path), leaving the task
    # RUNNING. A restart policy would reclaim it after the lease and repeat the paid call, an
    # unbounded loop the spend cap cannot see.
    assert "restart" not in services["worker"]
    # `deploy.restart_policy` is the other spelling of the same thing: not asserted to be honoured
    # by `docker compose up`, only forbidden so a future change cannot slip it in.
    deploy = services["worker"].get("deploy")
    assert not (isinstance(deploy, dict) and "restart_policy" in deploy)
