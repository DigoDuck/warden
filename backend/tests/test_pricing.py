"""Cost feeds a published metrics table, so it is arithmetic that has to be checked."""

import logging
from decimal import Decimal

import pytest

from warden.providers.base import Usage
from warden.providers.pricing import UnknownModelError, billed_model, cost_usd


def test_known_model_costs_the_posted_rate() -> None:
    # claude-opus-5 is $5.00 per 1M input and $25.00 per 1M output.
    # 200_000 in  -> 0.2 * 5.00  = 1.00
    # 100_000 out -> 0.1 * 25.00 = 2.50
    usage = Usage(input_tokens=200_000, output_tokens=100_000)
    assert cost_usd("claude-opus-5", usage) == Decimal("3.500000")


def test_cheaper_model_costs_less_for_identical_usage() -> None:
    usage = Usage(input_tokens=200_000, output_tokens=100_000)
    assert cost_usd("claude-haiku-4-5", usage) < cost_usd("claude-opus-5", usage)


def test_cache_read_is_billed_below_the_input_rate() -> None:
    """A cached token must not be billed as a fresh input token."""
    fresh = Usage(input_tokens=1_000_000)
    cached = Usage(cache_read_input_tokens=1_000_000)
    assert cost_usd("claude-opus-5", fresh) == Decimal("5.000000")
    assert cost_usd("claude-opus-5", cached) == Decimal("0.500000")


def test_cache_write_is_billed_above_the_input_rate() -> None:
    written = Usage(cache_creation_input_tokens=1_000_000)
    assert cost_usd("claude-opus-5", written) == Decimal("6.250000")


def test_result_is_quantised_to_the_database_column() -> None:
    """`model_calls.cost_usd` is Numeric(12, 6); what is asserted must be what is stored."""
    cost = cost_usd("claude-opus-5", Usage(input_tokens=1, output_tokens=1))
    assert cost.as_tuple().exponent == -6


def test_zero_usage_costs_nothing() -> None:
    assert cost_usd("claude-opus-5", Usage()) == Decimal("0")


def test_unknown_model_raises_and_names_it() -> None:
    """Never a silent zero: that would become a wrong number in docs/metrics.md."""
    with pytest.raises(UnknownModelError) as excinfo:
        cost_usd("gpt-9-ultra", Usage(input_tokens=10))
    assert "gpt-9-ultra" in str(excinfo.value)
    assert "claude-opus-5" in str(excinfo.value)


def test_opus_5_5_costs_its_posted_rate() -> None:
    # claude-opus-5-5: $4.00 per 1M input, $20.00 per 1M output.
    usage = Usage(input_tokens=1_000_000, output_tokens=100_000)
    assert cost_usd("claude-opus-5-5", usage) == Decimal("6.000000")


def test_opus_5_5_cache_reads_cost_their_own_rate() -> None:
    # Posted cache-read price is $0.20 per 1M: 5% of input, not the 10% older models use.
    # A flat multiplier would publish twice the real cost of a cache-heavy run.
    assert cost_usd("claude-opus-5-5", Usage(cache_read_input_tokens=1_000_000)) == Decimal(
        "0.200000"
    )


@pytest.mark.parametrize(
    ("usage", "cost"),
    [
        # Up to 100 000 tokens of prompt: $0.10 in, $0.50 out per 1M.
        (Usage(input_tokens=100_000, output_tokens=10_000), "0.015000"),
        # One token over and the whole call moves to $0.50 and $2.50, the output included.
        (Usage(input_tokens=100_001, output_tokens=10_000), "0.075001"),
        # What was read from the cache counts as prompt, and is billed at 10% of the new price.
        (Usage(input_tokens=1_000, cache_read_input_tokens=100_000), "0.005500"),
        # So does what was written to it, at 125%.
        (Usage(input_tokens=1_000, cache_creation_input_tokens=100_000), "0.063000"),
        # A long answer is not a long prompt.
        (Usage(input_tokens=1_000, output_tokens=120_000), "0.060100"),
    ],
)
def test_haiku_5_5_costs_five_times_more_over_a_long_prompt(usage: Usage, cost: str) -> None:
    assert cost_usd("claude-haiku-5-5", usage) == Decimal(cost)


def test_a_priced_response_model_is_billed_at_its_own_price() -> None:
    assert billed_model("claude-sonnet-5", "claude-opus-5-5") == "claude-sonnet-5"


def test_an_unpriced_response_model_is_billed_at_the_requested_price(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="warden.providers.pricing"):
        billed = billed_model("claude-opus-5-5-20261231", "claude-opus-5-5")

    assert billed == "claude-opus-5-5"
    records = [r for r in caplog.records if r.name == "warden.providers.pricing"]
    assert len(records) == 1
    message = records[0].getMessage()
    assert "claude-opus-5-5-20261231" in message
    assert "'claude-opus-5-5'" in message


def test_both_unpriced_still_raises() -> None:
    with pytest.raises(UnknownModelError):
        billed_model("x-unpriced", "y-unpriced")


def test_without_a_requested_model_an_unpriced_response_still_raises() -> None:
    with pytest.raises(UnknownModelError):
        billed_model("x-unpriced", None)
