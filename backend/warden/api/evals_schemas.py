"""Response bodies for routes_evals.py. Same conventions as metrics_schemas.py: money is a string,
rates are fractions, and what has no denominator is null and never zero."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from warden.providers.router import RoutingStrategy


class _Experiment(BaseModel):
    experiment_id: str
    dataset: str
    # The model was scripted: nothing here was measured, and a client must say so.
    rehearsal: bool
    # False when any of its runs died half way.
    finished: bool
    started_at: datetime
    # Every model call, the coder's reviews of itself included.
    cost_total: Decimal


class ExperimentListItemOut(_Experiment):
    arms: int


class ArmOut(BaseModel):
    strategy: RoutingStrategy
    effort: str
    # How many times the dataset was run in this arm.
    runs: int
    # Results compared, not items: an item that ran twice in every arm counts twice.
    scored: int
    successes: int
    cost_per_task: Decimal | None
    cost_per_success: Decimal | None
    latency_p50_s: float | None
    escalation_rate: float | None
    review_share: float | None


class ReviewerOut(BaseModel):
    verifier: str
    judged: int
    escaped_defects: int
    false_rejections: int


class ItemResultOut(BaseModel):
    strategy: RoutingStrategy
    effort: str
    state: Literal["done", "skipped", "error"]
    success: bool
    escalated: bool
    failure_category: str | None
    cost_usd: Decimal
    detail: str


class ItemOut(BaseModel):
    item: str
    results: list[ItemResultOut]


class ExperimentOut(_Experiment):
    provider: str
    strong_model: str
    cheap_model: str | None
    # More than one when the code changed between two rounds.
    git_shas: list[str]
    arms: list[ArmOut]
    # The items every arm finished, which are the only ones the arms are scored on.
    compared: list[str]
    left_out: list[str]
    reviewers: list[ReviewerOut]
    items: list[ItemOut]
