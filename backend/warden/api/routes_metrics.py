"""GET /metrics/summary (briefing §14, §32).

No formula lives here (briefing §10): the route picks the tasks the caller may see and hands
them to `warden.metrics.summary`, the same module the eval runner uses.
"""

import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query

from warden.api.deps import SessionDep, require_scope
from warden.api.metrics_schemas import MetricsSummaryOut, StrategyMetricsOut
from warden.identity import Claims
from warden.metrics.summary import (
    MetricsSummary,
    read_runs,
    summarize,
    summarize_by_strategy,
)
from warden.models import Task
from warden.providers.router import RoutingStrategy

router = APIRouter(prefix="/metrics", tags=["metrics"])


def _user_id_of(claims: Claims) -> uuid.UUID:
    # Same rule as routes_tasks.py: `identity.issue_user_token` mints `user:<uuid>`; a subject
    # that does not parse is a bug upstream, so 401, not a 500.
    try:
        return uuid.UUID(claims.sub.split(":", 1)[1])
    except (IndexError, ValueError) as exc:
        raise HTTPException(401, "token subject is not a user id") from exc


def _figures(s: MetricsSummary) -> dict[str, Any]:
    """The names of the response. Only the two latencies differ: there they carry their unit."""
    figures = asdict(s)
    for name in ("latency_p50", "latency_p95"):
        figures[f"{name}_s"] = figures.pop(name)
    return figures


@router.get("/summary", response_model=MetricsSummaryOut)
async def metrics_summary(
    session: SessionDep,
    claims: Annotated[Claims, Depends(require_scope("tasks:read"))],
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
    strategy: Annotated[str | None, Query(max_length=64)] = None,
) -> MetricsSummaryOut:
    if from_ is not None and to is not None and from_ > to:
        raise HTTPException(422, "from must not be after to")

    conditions = []
    # Same visibility as GET /tasks: your own tasks, unless you carry the admin scope.
    if "admin" not in claims.scopes:
        conditions.append(Task.user_id == _user_id_of(claims))
    # The period is when a task finished: only terminal tasks count, and a task belongs to
    # the day it ended, not the day it was queued.
    if from_ is not None:
        conditions.append(Task.finished_at >= from_)
    if to is not None:
        conditions.append(Task.finished_at <= to)
    if strategy is not None:
        conditions.append(Task.routing_strategy == strategy)

    runs = await read_runs(session, *conditions)
    return MetricsSummaryOut(
        **_figures(summarize(runs)),
        by_strategy=[
            # The CHECK on `tasks.routing_strategy` is what makes this cast true.
            StrategyMetricsOut(strategy=cast(RoutingStrategy | None, name), **_figures(group))
            for name, group in summarize_by_strategy(runs).items()
        ],
    )
