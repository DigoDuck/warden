"""metrics/comparison.py: what an experiment's arms and reviewers are compared on (ADR-042)."""

from decimal import Decimal
from typing import Any

from warden.metrics.comparison import ScoredItem, compare


def _done(item: str, **values: Any) -> ScoredItem:
    fields: dict[str, Any] = {
        "state": "done",
        "status": "SUCCEEDED",
        "success": True,
        "hidden_passed": True,
        "gating_green": True,
        "verdict_passed": True,
        "self_verdict_passed": None,
        "escalated": False,
        "cost_usd": Decimal("0.20"),
        "review_cost_usd": Decimal("0.05"),
        "latency_s": 10.0,
        "first_hidden_passed": None,
        "first_gating_green": None,
        "first_verdict_passed": None,
        "first_self_verdict_passed": None,
    }
    return ScoredItem(item=item, **{**fields, **values})


LOST: dict[str, Any] = {"success": False, "status": "FAILED"}


def test_only_items_every_arm_finished_are_compared() -> None:
    result = compare(
        {
            "strong": [_done("a"), _done("b"), _done("c", **LOST)],
            "cheap": [_done("a", escalated=True), _done("b", **LOST), _done("c", state="error")],
        }
    )
    assert (result.compared, result.left_out) == (["a", "b"], ["c"])
    strong, cheap = result.arms["strong"], result.arms["cheap"]
    assert (strong.successes, strong.scored) == (2, 2)
    assert (strong.cost_per_success, cheap.cost_per_success) == (Decimal("0.20"), Decimal("0.40"))
    assert (strong.escalation_rate, cheap.escalation_rate) == (0, 0.5)
    assert strong.review_share == 0.25


def test_an_item_repeated_more_often_in_one_arm_does_not_weigh_more_there() -> None:
    """A second round that died half way: `a` ran twice in one arm and once in the other."""
    result = compare(
        {
            "strong": [_done("a"), _done("b"), _done("a", **LOST)],
            "cheap": [_done("a"), _done("b")],
        }
    )
    assert [(s.scored, s.successes) for s in result.arms.values()] == [(2, 2), (2, 2)]


def test_an_arm_with_nothing_finished_compares_nothing() -> None:
    result = compare({"strong": [_done("a")], "cheap": [_done("a", state="skipped")]})
    assert (result.compared, result.left_out) == ([], ["a"])
    assert result.arms["strong"].cost_per_task is None
    assert result.arms["strong"].review_share is None


def test_reviewers_are_scored_only_where_both_judged() -> None:
    wrong: dict[str, Any] = {"hidden_passed": False, "success": False}
    result = compare(
        {
            "strong": [
                _done("a", **wrong, verdict_passed=False, self_verdict_passed=True),
                _done("b", verdict_passed=False, self_verdict_passed=True),
                _done("c", gating_green=False, verdict_passed=False, self_verdict_passed=False),
                _done("d", **wrong),
            ]
        }
    )
    assert [
        (r.verifier, r.judged, r.escaped_defects, r.false_rejections) for r in result.reviewers
    ] == [("independent", 3, 0, 1), ("coder_self", 3, 1, 0)]


def test_the_attempt_an_escalation_threw_away_was_judged_too() -> None:
    """It is where a cheap model's wrong code is, so leaving it out hides what a reviewer caught."""
    rescued = _done(
        "a",
        escalated=True,
        self_verdict_passed=True,
        first_hidden_passed=False,
        first_gating_green=True,
        first_verdict_passed=False,
        first_self_verdict_passed=True,
    )
    result = compare({"cheap": [rescued]})
    assert [
        (r.verifier, r.judged, r.escaped_defects, r.false_rejections) for r in result.reviewers
    ] == [("independent", 2, 0, 0), ("coder_self", 2, 1, 0)]
    # The item is still one task.
    assert (result.arms["cheap"].scored, result.arms["cheap"].successes) == (1, 1)


def test_no_self_review_is_no_comparison_of_reviewers() -> None:
    assert compare({"strong": [_done("a")]}).reviewers == []
