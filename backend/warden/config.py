from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration read from the environment. No secret lives in a tracked file."""

    # Commands run from backend/, but the .env file sits at the repository root.
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 5434 is the default port docker-compose publishes (WARDEN_DB_PORT). See the
    # comment there for why it is not 5432.
    database_url: str = "postgresql+asyncpg://warden:warden@localhost:5434/warden"

    # Which provider every process that can spend money runs with (worker, demo, coding evals).
    # "fake" is the default so that nothing spends unless someone names a real provider here.
    # The prefix is deliberate: a bare `PROVIDER` is already a Makefile variable.
    warden_provider: Literal["fake", "anthropic", "openai_compat"] = "fake"
    # Default model of the real provider; same value as providers/anthropic.py::DEFAULT_MODEL.
    warden_model: str = "claude-opus-5-5"
    # The cheaper model a task's routing strategy may pick (ADR-041). Empty is the provider's own
    # choice: claude-haiku-4-5 for anthropic, none for openai_compat. Used only by tasks that ask
    # for a strategy; every other task runs on WARDEN_MODEL.
    warden_cheap_model: str = ""
    # Who starts a conversation when the provider above is down (ADR-011). Empty is off, and off is
    # the default on purpose: a fallback sends the code to another company, at another price. The
    # model has no default because a model name means nothing to another provider. Ignored with
    # WARDEN_PROVIDER=fake.
    warden_fallback_provider: Literal["", "anthropic", "openai_compat"] = ""
    warden_fallback_model: str = ""
    # Floor of the process logs (telemetry/logs.py). The libraries listed in QUIET_LIBRARIES
    # stay at WARNING whatever this says.
    warden_log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Global spend cap over a rolling 24 hours (see core/spend.py). 0 is a kill switch: claim
    # nothing at all. Read once per process, so changing it means restarting api and worker.
    # ge=0 refuses a negative cap (it would never be reached); allow_inf_nan=False refuses
    # NaN and Infinity, against which `spent >= cap` is always false, i.e. no cap at all.
    warden_daily_spend_cap_usd: Decimal = Field(default=Decimal("2.00"), ge=0, allow_inf_nan=False)
    # Ceiling on what one task's planner and agent calls may spend on the worker (ADR-038); a
    # task's own budget can narrow it and never widen it (core/worker.py::merge_budget). It
    # is checked after each agent call, so the call that crosses it is paid in full, and the
    # reviewer's call is billed on top and never checked against it. The default is the
    # ceiling the published coding_v1 numbers were measured under (evals/coding.py), whose
    # tasks cost US$ 0.20 to US$ 0.45 before review: a lower default would end real coding
    # tasks BUDGET_EXCEEDED. gt=0, not ge=0: at zero every paid call is already over the
    # ceiling, and the kill switch is the daily cap above. allow_inf_nan=False for the same
    # reason as the cap: `spent > NaN` and `spent > Infinity` are always false, i.e. no
    # ceiling at all.
    warden_task_max_usd: Decimal = Field(default=Decimal("1.00"), gt=0, allow_inf_nan=False)

    # Environment variables win over the .env file; Compose passes this one to the worker as an
    # environment variable. SecretStr so that a stray print or log line shows "**********".
    # Empty means the real provider refuses to start (providers/factory.py).
    anthropic_api_key: SecretStr = SecretStr("")

    # The openai_compat provider (ADR-040). The base URL picks the server: OpenAI, or for example
    # http://localhost:11434/v1 for Ollama. Only OpenAI itself requires the key.
    warden_openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: SecretStr = SecretStr("")
    # What the model used on that server costs (WARDEN_MODEL, or WARDEN_FALLBACK_MODEL when the
    # server is the fallback), in US$ per million tokens. No default: any model
    # can be behind the URL, and a guessed price would make the spend cap count the wrong
    # money. 0 declares it free (a local model). NaN and Infinity are refused as in the cap.
    warden_openai_input_usd_per_mtok: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    warden_openai_output_usd_per_mtok: Decimal | None = Field(
        default=None, ge=0, allow_inf_nan=False
    )

    @field_validator(
        "warden_openai_input_usd_per_mtok", "warden_openai_output_usd_per_mtok", mode="before"
    )
    @classmethod
    def _empty_is_not_declared(cls, value: object) -> object:
        # Compose passes an unset variable as an empty string.
        return None if value == "" else value

    # The private key never lives in the repository (see .gitignore's `.keys/` and `*.pem`).
    # Relative paths resolve against the repository root, not the process's cwd, in
    # warden/identity/jwt.py: `make keys` and the app itself run from different working
    # directories, and a cwd-relative default would silently point at two different files.
    jwt_private_key_path: str = ".keys/jwt-private.pem"

    # Read by identity/broker.py. SecretStr rather than str: pydantic's repr/str for this type
    # is always "**********", so a stray `print(settings)`, log line or traceback cannot show
    # the value by accident, the same guarantee Credential (broker.py) gives at the call site.
    # Empty means the broker refuses every GitHub scope (see broker.SecretNotConfigured).
    github_token: SecretStr = SecretStr("")

    # "owner/name" of the repository tools/github.py opens pull requests against. Read by
    # tools/sandboxed.py::build_publish_registry to decide whether github.open_pr exists for
    # the control plane: empty means it is not registered at all, the same "absent, not refusing"
    # shape as an unconfigured `github_token` (ADR-025).
    github_repo: str = ""
    # Overridable for GitHub Enterprise Server, which serves the same Git Data/Pulls API
    # under its own host instead of api.github.com.
    github_api_url: str = "https://api.github.com"


@lru_cache
def get_settings() -> Settings:
    return Settings()
