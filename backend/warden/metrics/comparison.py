"""What an experiment's arms are compared on (ADR-042), in one place.

Two callers read the same scored items: the runner that prints the tables for docs/metrics.md
(`evals/coding_checks.py`) and the API behind the Evals screen. The costs and rates themselves are
`metrics/summary.py`'s, like on every other screen.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import Decimal

from warden.metrics.summary import RunMetrics, summarize


@dataclass(frozen=True)
class ScoredItem:
    """One item in one arm. The same names as `eval_results` and as the runner's `ItemResult`."""

    item: str
    state: str
    status: str
    success: bool
    hidden_passed: bool
    gating_green: bool
    verdict_passed: bool | None
    self_verdict_passed: bool | None
    escalated: bool
    cost_usd: Decimal
    review_cost_usd: Decimal
    latency_s: float | None

    @classmethod
    def of(cls, item: str, source: object) -> "ScoredItem":
        names = [f.name for f in fields(cls) if f.name != "item"]
        return cls(item=item, **{name: getattr(source, name) for name in names})


@dataclass(frozen=True)
class ArmScore:
    scored: int
    successes: int
    cost_per_task: Decimal | None
    cost_per_success: Decimal | None
    latency_p50: float | None
    escalation_rate: float | None
    # The independent reviewer's part of the cost.
    review_share: float | None


@dataclass(frozen=True)
class ReviewerScore:
    verifier: str
    judged: int
    escaped_defects: int
    false_rejections: int


@dataclass(frozen=True)
class Comparison[Arm]:
    compared: list[str]
    left_out: list[str]
    arms: dict[Arm, ArmScore]
    # Empty when no change was judged by both.
    reviewers: list[ReviewerScore]


def is_escaped_defect(verdict_passed: bool | None, green: bool, hidden_passed: bool) -> bool:
    """A change every control plane check approved (the verdict AND all gating evidence) that
    the hidden acceptance test still rejects. The measure of what verification cannot see."""
    return bool(verdict_passed) and green and not hidden_passed


def compare[Arm](by_arm: Mapping[Arm, Sequence[ScoredItem]]) -> Comparison[Arm]:
    """Every arm is scored on the same items, each counted as many times as the arm that finished
    it least often: with other items, or other weights, on each side, a difference could come from
    the items and not from the arms."""
    done = {arm: [r for r in rs if r.state == "done"] for arm, rs in by_arm.items()}
    counts = [Counter(r.item for r in rs) for rs in done.values()]
    seen = sorted({r.item for rs in by_arm.values() for r in rs})
    times = {item: min((c[item] for c in counts), default=0) for item in seen}

    scores: dict[Arm, ArmScore] = {}
    for arm, results in done.items():
        used: Counter[str] = Counter()
        kept = []
        for r in results:
            if used[r.item] < times[r.item]:
                used[r.item] += 1
                kept.append(r)
        scores[arm] = _score(kept)

    judged = [
        r
        for rs in done.values()
        for r in rs
        if r.verdict_passed is not None and r.self_verdict_passed is not None
    ]
    return Comparison(
        compared=[i for i in seen if times[i]],
        left_out=[i for i in seen if not times[i]],
        arms=scores,
        reviewers=[
            _review_score("independent", [(r, r.verdict_passed) for r in judged]),
            _review_score("coder_self", [(r, r.self_verdict_passed) for r in judged]),
        ]
        if judged
        else [],
    )


def _score(items: Sequence[ScoredItem]) -> ArmScore:
    s = summarize(
        [
            RunMetrics(
                status=r.status,
                success=r.success,
                cost_usd=r.cost_usd,
                latency_s=r.latency_s,
                escalated=r.escalated,
                review_cost_usd=r.review_cost_usd,
                # Not compared, so not carried this far.
                tokens_in=0,
                tokens_out=0,
                iterations=0,
                tool_calls=0,
                tool_attempts=0,
                tool_failures=0,
                interventions=0,
                decisions=0,
                denies=0,
            )
            for r in items
        ]
    )
    return ArmScore(
        scored=s.tasks,
        successes=s.successes,
        cost_per_task=s.cost_per_task,
        cost_per_success=s.cost_per_success,
        latency_p50=s.latency_p50,
        escalation_rate=s.escalation_rate,
        review_share=float(s.review_cost_total / s.cost_total) if s.cost_total else None,
    )


def _review_score(verifier: str, judged: Sequence[tuple[ScoredItem, bool | None]]) -> ReviewerScore:
    return ReviewerScore(
        verifier=verifier,
        judged=len(judged),
        escaped_defects=sum(
            is_escaped_defect(passed, r.gating_green, r.hidden_passed) for r, passed in judged
        ),
        # Refused with every check green and the hidden test passing. With a red check the task
        # was lost already, and refusing it is nobody's mistake.
        false_rejections=sum(
            not passed and r.gating_green and r.hidden_passed for r, passed in judged
        ),
    )
