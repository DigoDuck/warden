"""Which model a task starts on (ADR-041).

The choice is made by rules, never by a model: the control plane decides, and a decision nobody
can re-derive could not be audited or compared in an experiment. It is made once, when the task
first runs, and recorded in its first event. A resume reads it back from there, because a
conversation started by one model must not be continued by another (ADR-011), whatever the
configuration or these rules say by then.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, assert_never

from pydantic import BaseModel

from warden.providers.base import Completion, Message, ModelProvider, ToolSchema

RoutingStrategy = Literal["frontier_always", "capability_based", "cheap_first_escalate"]

# Above this a spec is a description of several things. Calibrated on the ten issues of
# `coding_v1`, whose easy and medium ones stay under 1 600 characters: a rule of thumb.
_LONG_SPEC_CHARS = 2000
_MANY_FILES = 3

# English and Portuguese, because specs are written in both here.
_ASKS_ONLY_TO_READ = re.compile(
    r"^[#\s]*(explain|summari[sz]e|describe|what|how|explique|resum[aeo]|descreva|o que|como)\b",
    re.IGNORECASE,
)
_SECURITY = re.compile(
    r"\b(auth|authenti\w+|authori[sz]\w+|autentica\w*|autoriza\w*|passwords?|senhas?|tokens?|"
    r"secrets?|segredos?|credentials?|credencia\w+|permissions?|permiss\w+|encrypt\w*|"
    r"criptogra\w+|injection|inje[cç][aã]o|csrf|xss|jwt|vulnerab\w+)\b",
    re.IGNORECASE,
)
_HARD = re.compile(
    r"\b(concurren\w+|concorr\w+|race conditions?|deadlocks?|threads?|locks?|locking|atomic\w*|"
    r"migrat\w+|migra[cç]\w+|migrar|transac\w+|transa[cç]\w+|refactor\w*|refator\w*|"
    r"architectur\w+|arquitetura|performance|desempenho)\b",
    re.IGNORECASE,
)
_FILE = re.compile(r"\b[\w-]+(?:/[\w.-]+)+\.\w+\b")


@dataclass(frozen=True)
class TaskProfile:
    kind: Literal["read", "code", "security"]
    complexity: Literal["simple", "complex"]
    # Shown to a person next to the choice it led to.
    because: str


@dataclass(frozen=True)
class ModelTiers:
    """The two models a strategy chooses between, both of the configured provider. `strong=None`
    is that provider's own default; `cheap=None` means there is none."""

    strong: str | None = None
    cheap: str | None = None


class Route(BaseModel):
    """A decision, in the shape it is recorded in."""

    strategy: RoutingStrategy
    # None is the provider's default model.
    model: str | None
    reason: str
    # Whether a failed verification hands the task to the strong model.
    escalates: bool = False


def profile_spec(spec: str) -> TaskProfile:
    """Read a spec the way a person skimming it would. Wrong sometimes, and cheap to be wrong:
    security and doubt both go to the strong model, and nothing about safety rests on this."""
    if found := _SECURITY.search(spec):
        return TaskProfile("security", "simple", f"it touches security ({found[0].lower()})")
    if _ASKS_ONLY_TO_READ.match(spec):
        return TaskProfile("read", "simple", "it asks to read, not to change")
    if found := _HARD.search(spec):
        return TaskProfile("code", "complex", f"a complex change ({found[0].lower()})")
    if len(spec) > _LONG_SPEC_CHARS:
        return TaskProfile("code", "complex", f"a complex change ({len(spec)} characters of spec)")
    if (files := len(set(_FILE.findall(spec)))) >= _MANY_FILES:
        return TaskProfile("code", "complex", f"a complex change (names {files} files)")
    return TaskProfile("code", "simple", "a simple change")


def choose_route(
    strategy: RoutingStrategy, spec: str, tiers: ModelTiers, *, escalation: bool = False
) -> Route:
    """`escalation` is the second attempt of `cheap_first_escalate`: the strong model, and the end
    of the line, or a task nobody can pass would queue itself for ever."""

    def strong(reason: str) -> Route:
        return Route(strategy=strategy, model=tiers.strong, reason=reason)

    if escalation:
        return strong("the cheaper model's attempt did not pass verification")
    if strategy == "frontier_always":
        return strong("the strategy always uses the strongest model")
    if tiers.cheap is None:
        return strong("no cheaper model is configured")
    match strategy:
        case "capability_based":
            profile = profile_spec(spec)
            if profile.kind == "security" or profile.complexity == "complex":
                return strong(profile.because)
            return Route(strategy=strategy, model=tiers.cheap, reason=profile.because)
        case "cheap_first_escalate":
            return Route(
                strategy=strategy,
                model=tiers.cheap,
                reason="the cheaper model goes first",
                escalates=True,
            )
        case _:
            assert_never(strategy)


class RoutedProvider:
    """A provider with the routed model as its default, for the agent and the planner. The reviewer
    is given the provider itself: it is always the strong model, so that a comparison between
    strategies measures who did the work and not who judged it."""

    def __init__(self, provider: ModelProvider, model: str) -> None:
        self.name = provider.name
        self._provider = provider
        self._model = model

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        return await self._provider.generate(
            messages, tools=tools, system=system, model=model or self._model, max_tokens=max_tokens
        )
