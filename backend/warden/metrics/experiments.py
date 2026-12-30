"""Reads a kept experiment back, all its rounds together (ADR-042). Shared by the Evals screen and
by the command that publishes the tables, so both compare the same rows."""

from collections import defaultdict
from dataclasses import dataclass
from typing import cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from warden.models import EFFORTS, ROUTING_STRATEGIES, EvalResult, EvalRun
from warden.providers.router import RoutingStrategy

# A strategy at an effort. The CHECKs on `eval_runs` are what make the type true.
Arm = tuple[RoutingStrategy, str]


@dataclass(frozen=True)
class KeptExperiment:
    # Oldest first. Never empty.
    runs: list[EvalRun]
    # Rounds in the same order, their items by name.
    by_arm: dict[Arm, list[EvalResult]]

    @property
    def rehearsal(self) -> bool:
        return any(r.provider == "fake" for r in self.runs)

    @property
    def finished(self) -> bool:
        return all(r.finished_at is not None for r in self.runs)

    @property
    def git_shas(self) -> list[str]:
        return list(dict.fromkeys(r.git_sha for r in self.runs))

    def rounds(self, arm: Arm) -> int:
        return sum(arm_of(r) == arm for r in self.runs)


def arm_of(run: EvalRun) -> Arm:
    return cast(RoutingStrategy, run.strategy), run.effort


def _arm_order(arm: Arm) -> tuple[int, int]:
    strategy, effort = arm
    return -EFFORTS.index(effort), ROUTING_STRATEGIES.index(strategy)


async def read_experiment(session: AsyncSession, experiment_id: str) -> KeptExperiment | None:
    runs = list(
        await session.scalars(
            select(EvalRun)
            .where(EvalRun.experiment_id == experiment_id)
            .order_by(EvalRun.started_at, EvalRun.id)
        )
    )
    if not runs:
        return None
    by_run: dict[object, list[EvalResult]] = defaultdict(list)
    for result in await session.scalars(
        select(EvalResult)
        .where(EvalResult.run_id.in_([r.id for r in runs]))
        .order_by(EvalResult.item)
    ):
        by_run[result.run_id].append(result)
    by_arm: dict[Arm, list[EvalResult]] = {a: [] for a in sorted(map(arm_of, runs), key=_arm_order)}
    for run in runs:
        by_arm[arm_of(run)].extend(by_run[run.id])
    return KeptExperiment(runs, by_arm)
