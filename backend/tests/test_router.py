"""providers/router.py: what the heuristic sees in a spec, and which model each strategy picks.

No model is asked anything here, on purpose: the route is decided by rules a person can read, and
the reason it gives is part of what is tested.
"""

from decimal import Decimal

import pytest
from pydantic import SecretStr

from tests import fake_secrets
from tests.anthropic_stub import AnthropicStub, message_reply
from warden.config import Settings
from warden.policy.engine import DEFAULT_POLICY_FILE
from warden.providers.anthropic import DEFAULT_CHEAP_MODEL, DEFAULT_MODEL, AnthropicProvider
from warden.providers.base import UserMessage
from warden.providers.factory import ProviderConfigError, model_tiers
from warden.providers.router import ModelTiers, RoutedProvider, choose_route, profile_spec

ISSUES = DEFAULT_POLICY_FILE.parents[1] / "examples" / "target-repo" / "issues"
TIERS = ModelTiers(strong="strong", cheap="cheap")


# --- the heuristic ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "kind", "complexity"),
    [
        ("Delete a widget", "code", "simple"),
        ("Explain the widget service", "read", "simple"),
        ("Resuma o que este repositório faz", "read", "simple"),
        ("# Summarise the tests\n\nOne paragraph.", "read", "simple"),
        # Only what the task opens with counts: this one changes code.
        ("Add an endpoint and explain it in the README", "code", "simple"),
        ("Check the password before saving", "security", "simple"),
        ("Valide a senha antes de salvar", "security", "simple"),
        ("Fix the SQL injection in search", "security", "simple"),
        # Not every word that starts like one is about security.
        ("Show the author of each widget", "code", "simple"),
        ("Fix the race condition in the store", "code", "complex"),
        ("Corrija a concorrência na fila", "code", "complex"),
        ("Migrate the store to SQLite", "code", "complex"),
        ("Touch src/a.py, src/b.py and tests/test_c.py", "code", "complex"),
        ("x " * 1500, "code", "complex"),
    ],
)
def test_the_profile_of_a_spec(spec: str, kind: str, complexity: str) -> None:
    profile = profile_spec(spec)
    assert (profile.kind, profile.complexity) == (kind, complexity)
    assert profile.because


def test_the_dataset_the_experiment_runs_on_is_split_by_the_heuristic() -> None:
    """If every issue fell on the same side, comparing strategies on them would compare nothing."""
    complex_ones = {
        path.name
        for path in ISSUES.glob("[0-9]*.md")
        if profile_spec(path.read_text(encoding="utf-8")).complexity == "complex"
    }
    assert complex_ones == {"07-widget-store-reset.md"}


# --- the strategies --------------------------------------------------------------------------


def test_frontier_always_ignores_the_task() -> None:
    for spec in ("Explain the service", "Fix the race condition"):
        route = choose_route("frontier_always", spec, TIERS)
        assert (route.model, route.escalates) == ("strong", False)


@pytest.mark.parametrize(
    ("spec", "model"),
    [
        ("Explain the widget service", "cheap"),
        ("Delete a widget", "cheap"),
        ("Fix the race condition in the store", "strong"),
        # Simple or not: a cheap mistake here is not cheap.
        ("Check the password before saving", "strong"),
    ],
)
def test_capability_based_reads_the_task_and_never_escalates(spec: str, model: str) -> None:
    route = choose_route("capability_based", spec, TIERS)
    assert (route.model, route.escalates) == (model, False)
    assert profile_spec(spec).because in route.reason


def test_cheap_first_starts_cheap_whatever_the_task_and_escalates_once() -> None:
    first = choose_route("cheap_first_escalate", "Fix the race condition", TIERS)
    assert (first.model, first.escalates) == ("cheap", True)
    second = choose_route("cheap_first_escalate", "Fix the race condition", TIERS, escalation=True)
    assert (second.model, second.escalates) == ("strong", False)


@pytest.mark.parametrize("strategy", ["capability_based", "cheap_first_escalate"])
def test_with_no_cheaper_model_every_strategy_is_the_strong_one(strategy: str) -> None:
    """Escalating from a model to itself would only pay for the same attempt twice."""
    route = choose_route(strategy, "Delete a widget", ModelTiers(strong="strong"))  # type: ignore[arg-type]
    assert (route.model, route.escalates) == ("strong", False)
    assert "no cheaper model" in route.reason


# --- the model reaches the call --------------------------------------------------------------


async def test_a_routed_provider_asks_for_the_routed_model() -> None:
    stub = AnthropicStub([message_reply(text="ok"), message_reply(text="ok")])
    provider = AnthropicProvider(stub.client(), model="claude-opus-5-5")
    await RoutedProvider(provider, "claude-haiku-5-5").generate([UserMessage(text="hi")])
    await provider.generate([UserMessage(text="hi")])
    assert [r["model"] for r in stub.requests] == ["claude-haiku-5-5", "claude-opus-5-5"]


async def test_effort_is_sent_only_to_a_model_that_accepts_it() -> None:
    """Claude Haiku 4.5 answers 400 to `output_config.effort`. It is not the default, but it has a
    price, so startup accepts it as WARDEN_CHEAP_MODEL."""
    models = ["claude-haiku-4-5", "claude-haiku-5-5", "claude-opus-5-5"]
    stub = AnthropicStub([message_reply(text="ok") for _ in models])
    provider = AnthropicProvider(stub.client(), model="claude-opus-5-5")
    for model in models:
        await provider.generate([UserMessage(text="hi")], model=model)
    high = {"effort": "high"}
    assert [r.get("output_config") for r in stub.requests] == [None, high, high]


# --- which two models ------------------------------------------------------------------------


def _settings(**values: object) -> Settings:
    base: dict[str, object] = {
        "warden_provider": "anthropic",
        "warden_model": DEFAULT_MODEL,
        "warden_cheap_model": "",
        "anthropic_api_key": SecretStr(fake_secrets.anthropic_key()),
        "warden_task_max_usd": Decimal("1.00"),
    }
    base.update(values)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg, arg-type]


def test_the_tiers_of_the_anthropic_provider() -> None:
    assert model_tiers(_settings()) == ModelTiers(DEFAULT_MODEL, DEFAULT_CHEAP_MODEL)
    assert DEFAULT_CHEAP_MODEL == "claude-haiku-5-5"
    chosen = model_tiers(_settings(warden_cheap_model="claude-sonnet-5"))
    assert chosen.cheap == "claude-sonnet-5"


def test_a_strong_model_that_is_the_cheap_one_leaves_no_cheaper_model() -> None:
    assert model_tiers(_settings(warden_model="claude-haiku-5-5")).cheap is None


def test_an_unpriced_cheap_model_is_refused_at_startup() -> None:
    with pytest.raises(ProviderConfigError, match="WARDEN_CHEAP_MODEL='nope' has no price"):
        model_tiers(_settings(warden_cheap_model="nope"))


def test_only_one_price_can_be_declared_so_a_compatible_server_has_one_tier() -> None:
    compatible = {"warden_provider": "openai_compat", "warden_model": "qwen"}
    assert model_tiers(_settings(**compatible)) == ModelTiers("qwen", None)
    with pytest.raises(ProviderConfigError, match="WARDEN_CHEAP_MODEL"):
        model_tiers(_settings(**compatible, warden_cheap_model="qwen-small"))


def test_the_fake_provider_has_both_tiers_so_every_strategy_can_be_rehearsed_for_free() -> None:
    tiers = model_tiers(_settings(warden_provider="fake"))
    assert tiers.cheap is not None and tiers.strong is not None
