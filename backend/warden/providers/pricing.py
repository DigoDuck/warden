"""Cost of a model call, in dollars.

Decimal all the way through, matching `model_calls.cost_usd` being `Numeric(12, 6)` in the
schema. These numbers get summed per task and per experiment and published in
docs/metrics.md, so accumulated floating point error there would be a published lie.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal

from warden.providers.base import Usage

_log = logging.getLogger(__name__)

_PER_MTOK = Decimal(1_000_000)

# Cache tokens are not billed at the input rate. These multipliers are the documented
# approximations, not contract: the authoritative source is
# https://www.anthropic.com/pricing. Revisit when a published metrics table depends on
# cache-heavy runs.
CACHE_WRITE_MULTIPLIER = Decimal("1.25")
CACHE_READ_MULTIPLIER = Decimal("0.1")

# Over this many prompt tokens, a model that has a second price charges it for the whole call, the
# output and the cached part included. One number because one model here does it.
LONG_PROMPT_TOKENS = 100_000

# Quantum of the `Numeric(12, 6)` column. Rounding here rather than at insert time keeps
# what the tests assert and what the database stores identical.
_CENTS = Decimal("0.000001")


@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    # The posted cache-read price, when it is not CACHE_READ_MULTIPLIER x input. Claude Opus
    # 5.5 reads cache at $0.20 per 1M, 5% of input: the flat 10% would publish double.
    cache_read_per_mtok: Decimal | None = None
    # The prices that replace these when the prompt is over LONG_PROMPT_TOKENS.
    long_prompt: "ModelPrice | None" = None


# Only the models this project actually routes between: one frontier and the cheaper ones,
# which is what the routing strategies in briefing section 18 need. Listing the whole
# catalogue would be writing rows nobody reads.
PRICES: dict[str, ModelPrice] = {
    "claude-opus-5-5": ModelPrice(Decimal("4.00"), Decimal("20.00"), Decimal("0.20")),
    # Kept: rows already in `model_calls` were priced with it, and a re-run of an old
    # experiment must still cost what it cost.
    "claude-opus-5": ModelPrice(Decimal("5.00"), Decimal("25.00")),
    "claude-sonnet-5": ModelPrice(Decimal("2.00"), Decimal("10.00")),
    "claude-haiku-4-5": ModelPrice(Decimal("1.00"), Decimal("5.00")),
    "claude-haiku-5-5": ModelPrice(
        Decimal("0.10"),
        Decimal("0.50"),
        long_prompt=ModelPrice(Decimal("0.50"), Decimal("2.50")),
    ),
    # The FakeProvider's model. Priced explicitly at zero rather than special-cased inside
    # cost_usd, so a scripted run goes down the same arithmetic as a real one and an
    # unpriced model still raises.
    "fake-model": ModelPrice(Decimal("0"), Decimal("0")),
}


def declare_price(model: str, price: ModelPrice) -> None:
    """Price a model that is not in the table, for this process (ADR-040). Never replaces a
    row: the table's prices are the ones published numbers were computed with."""
    if model in PRICES and PRICES[model] != price:
        raise ValueError(f"model {model!r} already has a price")
    PRICES[model] = price


class UnknownModelError(LookupError):
    """Raised instead of returning zero for a model that has no price.

    A silent zero would flow straight into the published cost table. Failing loudly at the
    first call is cheaper than discovering the numbers were wrong after publishing them.
    """


def billed_model(response_model: str, requested_model: str | None) -> str:
    """The name whose price a call is billed at (ADR-035). The response's own model when it is
    priced; else the requested model when that is priced, with a WARNING; else UnknownModelError."""
    if response_model in PRICES:
        return response_model
    # Owner decision 3: by the time we price a call it has already been paid for, and raising
    # here would lose its `model_calls` row (and so the 24 h spend cap's view of it). The
    # requested model is the only price we KNOW applies to this request: the API echoed a
    # different name (a dated snapshot, an alias), but the caller chose what to ask for. A
    # guess such as "the most expensive row" would invent a number. The row keeps the
    # response's own name (what answered); only the price comes from the requested model.
    # The warning makes the fix visible: one new line in PRICES.
    if requested_model is not None and requested_model in PRICES:
        _log.warning(
            "model %r has no price; billed at the price of the requested model %r",
            response_model,
            requested_model,
        )
        return requested_model
    raise _unknown_model(response_model)


def _unknown_model(model: str) -> UnknownModelError:
    known = ", ".join(sorted(PRICES))
    return UnknownModelError(
        f"no price for model {model!r}; known models: {known}. "
        f"Add it to warden.providers.pricing.PRICES."
    )


def cost_usd(model: str, usage: Usage) -> Decimal:
    try:
        price = PRICES[model]
    except KeyError:
        raise _unknown_model(model) from None

    prompt_tokens = (
        usage.input_tokens + usage.cache_creation_input_tokens + usage.cache_read_input_tokens
    )
    if price.long_prompt is not None and prompt_tokens > LONG_PROMPT_TOKENS:
        price = price.long_prompt

    cache_read_rate = (
        price.cache_read_per_mtok
        if price.cache_read_per_mtok is not None
        else price.input_per_mtok * CACHE_READ_MULTIPLIER
    )
    billable_input = (
        Decimal(usage.input_tokens)
        + Decimal(usage.cache_creation_input_tokens) * CACHE_WRITE_MULTIPLIER
    )
    total = (
        billable_input * price.input_per_mtok
        + Decimal(usage.cache_read_input_tokens) * cache_read_rate
        + Decimal(usage.output_tokens) * price.output_per_mtok
    ) / _PER_MTOK
    return total.quantize(_CENTS)
