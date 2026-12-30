"""GET /evals/experiments (ADR-042): the experiments kept by `make evals-experiment`.

Read-only: an experiment runs containers and spends money, so it is started from a terminal by
someone who holds the key, never from here. No formula lives here either (briefing §10): the
comparison is `warden.metrics.comparison`'s, the same one the runner prints.

`tasks:read` and no per-user filter: these are measurements of the system on a public dataset, not
anybody's tasks.
"""

from collections import defaultdict
from decimal import Decimal
from typing import Annotated, cast

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import distinct, func, select, tuple_

from warden.api.deps import SessionDep, require_scope
from warden.api.evals_schemas import (
    ArmOut,
    ExperimentListItemOut,
    ExperimentOut,
    ItemOut,
    ItemResultOut,
    ReviewerOut,
)
from warden.identity import Claims
from warden.metrics.comparison import ScoredItem, compare
from warden.models import EFFORTS, ROUTING_STRATEGIES, EvalResult, EvalRun
from warden.providers.router import RoutingStrategy

router = APIRouter(prefix="/evals", tags=["evals"])

ReadScope = Annotated[Claims, Depends(require_scope("tasks:read"))]

# shortcut: the newest ones and no cursor; add one when somebody has run a hundred experiments.
_MAX_EXPERIMENTS = 100

# A strategy at an effort. The CHECKs on `eval_runs` are what make the type true.
Arm = tuple[RoutingStrategy, str]


def _arm(run: EvalRun) -> Arm:
    return cast(RoutingStrategy, run.strategy), run.effort


def _arm_order(arm: Arm) -> tuple[int, int]:
    strategy, effort = arm
    return -EFFORTS.index(effort), ROUTING_STRATEGIES.index(strategy)


@router.get("/experiments", response_model=list[ExperimentListItemOut])
async def list_experiments(session: SessionDep, claims: ReadScope) -> list[ExperimentListItemOut]:
    started = func.min(EvalRun.started_at)
    rows = await session.execute(
        select(
            EvalRun.experiment_id,
            func.min(EvalRun.dataset),
            func.bool_or(EvalRun.provider == "fake"),
            func.bool_and(EvalRun.finished_at.is_not(None)),
            func.count(distinct(tuple_(EvalRun.strategy, EvalRun.effort))),
            started,
            func.coalesce(func.sum(EvalResult.cost_usd + EvalResult.self_review_cost_usd), 0),
        )
        # Outer: a run that died on its first item has no result and still has to be seen. The join
        # repeats a run once per result, which none of the other aggregates minds.
        .join(EvalResult, EvalResult.run_id == EvalRun.id, isouter=True)
        .group_by(EvalRun.experiment_id)
        .order_by(started.desc(), EvalRun.experiment_id)
        .limit(_MAX_EXPERIMENTS)
    )
    return [
        ExperimentListItemOut(
            experiment_id=name,
            dataset=dataset,
            rehearsal=rehearsal,
            finished=finished,
            arms=arms,
            started_at=started_at,
            cost_total=cost,
        )
        for name, dataset, rehearsal, finished, arms, started_at, cost in rows.tuples()
    ]


@router.get("/experiments/{experiment_id}", response_model=ExperimentOut)
async def get_experiment(
    experiment_id: str, session: SessionDep, claims: ReadScope
) -> ExperimentOut:
    runs = list(
        await session.scalars(
            select(EvalRun)
            .where(EvalRun.experiment_id == experiment_id)
            .order_by(EvalRun.started_at, EvalRun.id)
        )
    )
    if not runs:
        raise HTTPException(404, "experiment not found")

    by_run: dict[object, list[EvalResult]] = defaultdict(list)
    for result in await session.scalars(
        select(EvalResult)
        .where(EvalResult.run_id.in_([r.id for r in runs]))
        .order_by(EvalResult.item)
    ):
        by_run[result.run_id].append(result)

    by_arm: dict[Arm, list[EvalResult]] = {a: [] for a in sorted(map(_arm, runs), key=_arm_order)}
    for run in runs:
        by_arm[_arm(run)].extend(by_run[run.id])
    comparison = compare(
        {arm: [ScoredItem.of(r.item, r) for r in rs] for arm, rs in by_arm.items()}
    )

    items: dict[str, list[ItemResultOut]] = defaultdict(list)
    for (strategy, effort), results in by_arm.items():
        for r in results:
            items[r.item].append(
                ItemResultOut.model_validate(
                    {
                        **{f: getattr(r, f) for f in ItemResultOut.model_fields if hasattr(r, f)},
                        "strategy": strategy,
                        "effort": effort,
                    }
                )
            )

    first = runs[0]
    return ExperimentOut(
        experiment_id=experiment_id,
        dataset=first.dataset,
        rehearsal=any(r.provider == "fake" for r in runs),
        finished=all(r.finished_at is not None for r in runs),
        started_at=first.started_at,
        cost_total=sum(
            (r.cost_usd + r.self_review_cost_usd for rs in by_arm.values() for r in rs), Decimal(0)
        ),
        provider=first.provider,
        strong_model=first.strong_model,
        cheap_model=first.cheap_model,
        git_shas=list(dict.fromkeys(r.git_sha for r in runs)),
        arms=[
            ArmOut(
                strategy=arm[0],
                effort=arm[1],
                runs=sum(_arm(r) == arm for r in runs),
                scored=score.scored,
                successes=score.successes,
                cost_per_task=score.cost_per_task,
                cost_per_success=score.cost_per_success,
                latency_p50_s=score.latency_p50,
                escalation_rate=score.escalation_rate,
                review_share=score.review_share,
            )
            for arm, score in comparison.arms.items()
        ],
        compared=comparison.compared,
        left_out=comparison.left_out,
        reviewers=[ReviewerOut(**vars(r)) for r in comparison.reviewers],
        items=[ItemOut(item=item, results=items[item]) for item in sorted(items)],
    )
