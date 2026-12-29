"""A fallback for the configured provider, and the circuit breaker that decides when to stop
asking the first one (ADR-011).

The rule everything here serves: **a conversation never changes provider.** An assistant turn is
opaque and only means something to the provider that wrote it (ADR-016), so a call may move to the
fallback only while its history has no assistant turn: the agent's first call, the planner's and
the reviewer's. No state says so. Each assistant turn carries the provider that wrote it, in memory
and in the event log, so a resumed task finds its way back without this module remembering it.

There is no retry here. The SDK of each provider already retried (ADR-035), and another loop
around it would multiply the attempts: three times three calls, each of which may be billed.
"""

import logging
import time
from collections.abc import Callable, Sequence

from warden.providers.base import (
    AssistantMessage,
    Completion,
    Fallback,
    Message,
    ModelProvider,
    ProviderError,
    ToolSchema,
)

_log = logging.getLogger(__name__)


class CircuitBreaker:
    """Remembers that a provider is down, so that each new task does not find it out again at the
    price of three attempts and their timeouts.

    Closed: calls go through. Open, after `threshold` consecutive failures: none do. Half-open,
    once `cooldown_seconds` have passed: exactly one does, and its outcome closes the circuit or
    opens it for another full cooldown. One per process; every task of a worker shares it.
    """

    def __init__(
        self,
        *,
        threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = threshold
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._failures = 0
        # None is closed. Otherwise when the current cooldown began.
        self._opened_at: float | None = None

    def allows(self) -> bool:
        if self._opened_at is None:
            return True
        if self._clock() - self._opened_at < self._cooldown:
            return False
        # This caller is the probe. Restarting the cooldown now is what keeps everyone else out
        # until it reports, and what lets another probe through if it never does.
        self._opened_at = self._clock()
        return True

    def succeeded(self) -> None:
        if self._opened_at is not None:
            _log.warning("provider circuit closed: the provider answered")
        self._failures = 0
        self._opened_at = None

    def failed(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._opened_at = self._clock()
            _log.warning(
                "provider circuit open for %.0f s after %d failures in a row",
                self._cooldown,
                self._failures,
            )


def _origin(messages: Sequence[Message]) -> AssistantMessage | None:
    return next((m for m in messages if isinstance(m, AssistantMessage)), None)


class ResilientProvider:
    """The configured provider, with another one to start a conversation on when it is down."""

    def __init__(
        self, primary: ModelProvider, fallback: ModelProvider, breaker: CircuitBreaker
    ) -> None:
        self.name = primary.name
        self._primary = primary
        self._fallback = fallback
        # Only the primary has one: skipping the fallback would leave nobody to ask.
        self._breaker = breaker

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        async def primary() -> Completion:
            try:
                completion = await self._primary.generate(
                    messages, tools=tools, system=system, model=model, max_tokens=max_tokens
                )
            except ProviderError as exc:
                # A rejected request is still an answer: the provider is up, and the mistake is
                # in the key, the model or the request.
                if exc.transient:
                    self._breaker.failed()
                else:
                    self._breaker.succeeded()
                raise
            self._breaker.succeeded()
            return completion

        async def fallback() -> Completion:
            # Without `model`: that name belongs to the primary.
            return await self._fallback.generate(
                messages, tools=tools, system=system, max_tokens=max_tokens
            )

        origin = _origin(messages)
        if origin is not None:
            # A turn recorded before providers were (None) can only be the primary's. The breaker
            # is not consulted: with nowhere else to go, an open circuit would only turn a
            # possible answer into a certain failure.
            if origin.provider in (None, self._primary.name):
                return await primary()
            if origin.provider == self._fallback.name:
                return await fallback()
            raise ProviderError(
                provider=self.name,
                model=model or "",
                error_type="ConversationProviderUnavailable",
                detail=f"this conversation was started with the provider {origin.provider!r}, "
                "which is not configured any more, and it cannot move to another one",
            )

        if self._breaker.allows():
            started = time.monotonic()
            try:
                return await primary()
            except ProviderError as exc:
                # Only an outage moves the call. Answering a bad key or a bad request from
                # somewhere else would hide the mistake, at another price.
                if not exc.transient:
                    raise
                skipped = Fallback(
                    provider=self._primary.name,
                    reason=str(exc),
                    error=exc,
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
        else:
            skipped = Fallback(
                provider=self._primary.name, reason="its circuit is open after repeated failures"
            )
        _log.warning("provider %s is down, asking %s", self._primary.name, self._fallback.name)
        try:
            completion = await fallback()
        except ProviderError as exc:
            exc.fallback = skipped
            raise
        return completion.model_copy(update={"fallback": skipped})
