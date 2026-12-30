"""Runs the `coding_v1` items once per arm and keeps the results (ADR-042). An arm is a routing
strategy and, after a colon, the effort its coder works at: `frontier_always:medium`.

Everything about ONE item is `evals/coding.py`'s: the real worker, the sandbox, the hidden test,
the scoring. What this adds is the comparison:

  - every arm gets an item before the next item starts, so a run cut short by the spend cap
    still compares the same items;
  - each result is committed to the application's database (`eval_runs`, `eval_results`) as soon as
    it exists. The tasks themselves stay in the scratch database, which the next run drops;
  - with `--self-review`, the coder is also asked to judge its own change. The same diff gets both
    verdicts, so the two reviewers are compared without a second run of the coder in between.

Usage: `make evals-experiment NAME=routing-1` (spends money, capped by --max-usd-total), or with
PROVIDER=fake to rehearse it: no key, no cost, and rows marked `fake`.
"""

import argparse
import asyncio
import pathlib
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import cast, get_args

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from warden.config import get_settings
from warden.core import events
from warden.core.loop import SYSTEM_PROMPT, Budget, agent_tools
from warden.core.replay import rebuild
from warden.db import make_engine, make_session_factory
from warden.identity import broker
from warden.metrics.comparison import Comparison, ScoredItem, compare
from warden.metrics.experiments import read_experiment
from warden.models import EvalResult, EvalRun, Evidence, Task
from warden.providers.anthropic import DEFAULT_EFFORT, AnthropicProvider, Effort
from warden.providers.base import (
    AssistantMessage,
    Completion,
    Message,
    ModelProvider,
    ProviderError,
    ToolResult,
    ToolResultsMessage,
    ToolSchema,
    UserMessage,
)
from warden.providers.factory import ProviderConfigError, model_tiers
from warden.providers.router import ModelTiers, RoutingStrategy
from warden.sandbox.docker import Sandbox
from warden.telemetry import configure_logging
from warden.tools.sandboxed import build_registry
from warden.verify.reviewer import VERDICT_TOOL, VerdictPayload, build_prompt

from evals import coding, runner
from evals.coding_checks import Item, ItemResult, render_comparison

STRATEGIES: tuple[RoutingStrategy, ...] = get_args(RoutingStrategy)
EFFORTS: tuple[Effort, ...] = get_args(Effort)
# The last one is the rival the router has to beat: the strong model, asked to think less.
DEFAULT_ARMS = ",".join((*STRATEGIES, "frontier_always:medium"))
# Each item runs once per arm, so the total of evals/coding.py would stop half way.
DEFAULT_MAX_USD_TOTAL = Decimal("10.00")

SELF_REVIEW_PROMPT = """Your work is done and no tool will run any more. Now review your own \
change, as strictly as you would review somebody else's. Below are the specification, the final \
diff and the checks the control plane ran.

Decide whether the diff does what the specification asks. Do not approve over a failing check.

Answer with one JSON object and nothing else: {"passed": true or false, "findings": ["..."]}. \
Set passed to true only if the specification is met. List concrete problems in findings."""


@dataclass(frozen=True)
class Experiment:
    name: str
    dataset: str
    arms: Mapping[str, tuple[RoutingStrategy, Effort]]
    provider: str
    tiers: ModelTiers
    budget: Budget
    total_cap: Decimal
    self_review: bool


# --------------------------------------------------------------------------------------
# The strong model at a lower effort
# --------------------------------------------------------------------------------------


class _CoderAtEffort:
    """A provider that lowers the effort of everybody but the reviewer. The worker gives all of
    them one provider, and only the reviewer is offered `submit_verdict`."""

    def __init__(self, reviewer: AnthropicProvider, effort: Effort) -> None:
        self.name = reviewer.name
        self._reviewer = reviewer
        self._coder = reviewer.at_effort(effort)

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        judging = any(tool.name == VERDICT_TOOL for tool in tools or ())
        return await (self._reviewer if judging else self._coder).generate(
            messages, tools=tools, system=system, model=model, max_tokens=max_tokens
        )


def at_effort(
    factory: Callable[[], ModelProvider], effort: Effort
) -> Callable[[], ModelProvider]:
    def build() -> ModelProvider:
        provider = factory()
        # A scripted model has no effort to lower: a rehearsal runs the arm like any other.
        if isinstance(provider, AnthropicProvider):
            return _CoderAtEffort(provider, effort)
        return provider

    return build


# --------------------------------------------------------------------------------------
# The coder judging its own work
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SelfReview:
    passed: bool
    cost_usd: Decimal


def _parse_verdict(text: str) -> tuple[VerdictPayload | None, str | None]:
    """The verdict in the answer, or why there is none. Models like to wrap JSON in prose or in a
    code fence, so what counts is the outermost object."""
    found = re.search(r"\{.*\}", text, re.DOTALL)
    if found is None:
        return None, "the coder did not answer with a JSON object"
    try:
        return VerdictPayload.model_validate_json(found[0]), None
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "object"
        return None, f"the coder's verdict is malformed at {where}: {first['msg']}"


async def self_review(
    session_factory: async_sessionmaker[AsyncSession],
    task_id: uuid.UUID,
    provider: ModelProvider,
) -> SelfReview | None:
    """Ask the coder, in the conversation where it did the work, whether the work is right.

    It reads what the independent reviewer reads (`build_prompt`) and runs on the model that wrote
    the change. What is left to differ is independence: it has its own reasoning in front of it.

    The conversation is only appended to, with the run's own system prompt and tools. The API ties
    the model's reasoning blocks to everything that came before them, so offering one more tool
    here could get the request refused, which is why the verdict is asked for as text.

    None when the provider failed: nobody judged, which is not the same as a rejection."""
    async with session_factory() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        history = await events.read_events(session, task_id)
        evidence = {
            e.kind: dict(e.payload)
            for e in await session.scalars(
                select(Evidence).where(Evidence.task_id == task_id)
            )
        }
        route = next(e.payload for e in history if e.type == events.TASK_CREATED).get(
            "route"
        )

        messages = rebuild(history).messages
        # The run ends at `finish`, which nobody answers, and the API refuses a conversation that
        # goes on with a call left open.
        last = messages[-1]
        if isinstance(last, AssistantMessage) and isinstance(last.raw_content, list):
            open_calls = [b["id"] for b in last.raw_content if b["type"] == "tool_use"]
            if open_calls:
                messages.append(
                    ToolResultsMessage(
                        results=[
                            ToolResult(tool_call_id=i, content="Recorded.")
                            for i in open_calls
                        ]
                    )
                )
        messages.append(
            UserMessage(
                text=f"{SELF_REVIEW_PROMPT}\n\n{build_prompt(task.spec, evidence)}"
            )
        )

        asked = time.monotonic()
        try:
            completion = await provider.generate(
                messages,
                # Only the descriptions are read, so no container has to exist behind them.
                tools=agent_tools(build_registry(cast(Sandbox, None))),
                system=SYSTEM_PROMPT,
                model=route["model"] if route else None,
            )
        except ProviderError as exc:
            print(f"       self-review failed: {broker.redact(str(exc))}")
            return None
        call = await events.add_model_call(
            session,
            task_id,
            completion,
            purpose="self_review",
            latency_ms=int((time.monotonic() - asked) * 1000),
        )
        verdict, malformed = _parse_verdict(completion.text)
        passed = verdict is not None and verdict.passed
        await events.record_verdict(
            session,
            task_id,
            passed=passed,
            findings=verdict.findings if verdict else [],
            malformed_reason=malformed,
            model_call_id=call.id,
            verifier="coder_self",
        )
        cost = call.cost_usd
        await session.commit()
    return SelfReview(passed, cost)


async def _with_self_reviews(
    ctx: runner.Context, result: ItemResult, provider: Callable[[], ModelProvider]
) -> ItemResult:
    asked = {
        # Only where the independent reviewer also judged: alone, the answer compares to nothing.
        "first_self_verdict_passed": result.first_task_id
        if result.first_verdict_passed is not None
        else None,
        "self_verdict_passed": result.task_id,
    }
    for field, task_id in asked.items():
        if task_id is None:
            continue
        review = await self_review(ctx.session_factory, task_id, provider())
        if review is not None:
            result = replace(
                result,
                **{field: review.passed},  # type: ignore[arg-type]
                self_review_cost_usd=result.self_review_cost_usd + review.cost_usd,
            )
    return result


# --------------------------------------------------------------------------------------
# The runs
# --------------------------------------------------------------------------------------


# Every column of `eval_results` that is a field of `ItemResult` under the same name.
_KEPT = tuple(
    c.name
    for c in EvalResult.__table__.columns
    if c.name in ItemResult.__dataclass_fields__ and c.name not in ("id", "detail")
)


async def _keep(
    results: async_sessionmaker[AsyncSession], run_id: uuid.UUID, result: ItemResult
) -> None:
    async with results() as session:
        session.add(
            EvalResult(
                run_id=run_id,
                item=result.id,
                # A test's output or an exception's message: nothing has redacted it yet.
                detail=broker.redact(result.detail),
                **{name: getattr(result, name) for name in _KEPT},
            )
        )
        await session.commit()


async def run(
    experiment: Experiment,
    items: Sequence[Item],
    ctx: runner.Context,
    results: async_sessionmaker[AsyncSession],
    factory_for: Callable[[Item], Callable[[], ModelProvider] | None],
) -> dict[str, list[ItemResult]]:
    """`ctx` is where the tasks run, `results` where the measurements are kept."""
    sha = coding.git_sha()
    models = {
        "dataset": experiment.dataset,
        "provider": experiment.provider,
        "strong_model": experiment.tiers.strong,
        "cheap_model": experiment.tiers.cheap,
    }
    async with results() as session:
        # First of all, so a database that cannot take the results fails before a cent is spent.
        runs = {
            arm: EvalRun(
                id=uuid.uuid4(),
                experiment_id=experiment.name,
                strategy=strategy,
                effort=effort,
                git_sha=sha,
                **models,
            )
            for arm, (strategy, effort) in experiment.arms.items()
        }
        run_ids = {arm: r.id for arm, r in runs.items()}
        try:
            # Runs under one name are read as repeats of one thing, so they have to be that. A
            # rehearsal and a measurement sharing a name would be averaged together.
            earlier = await session.scalar(
                select(EvalRun).where(EvalRun.experiment_id == experiment.name).limit(1)
            )
            if earlier is not None and any(
                getattr(earlier, field) != value for field, value in models.items()
            ):
                raise SystemExit(
                    f"the name {experiment.name!r} is already used by an experiment with another "
                    "provider, dataset or pair of models; choose another one"
                )
            session.add_all(runs.values())
            await session.commit()
        except ProgrammingError as exc:
            raise SystemExit(
                "DATABASE_URL has no tables for the results: run `make migrate` first"
            ) from exc

    scored: dict[str, list[ItemResult]] = {arm: [] for arm in experiment.arms}
    spent = Decimal(0)
    for item in items:
        # Asked once per item and not once per arm: an item that only some arms ran
        # would be paid for and then left out of the comparison.
        factory = factory_for(item)
        skip = (
            "sem fake script"
            if factory is None
            else "budget cap"
            if spent >= experiment.total_cap
            else None
        )
        for name, (strategy, effort) in experiment.arms.items():
            if factory is None or skip is not None:
                result = ItemResult(id=item.id, state="skipped", detail=skip or "")
            else:
                arm = coding.Arm(strategy, experiment.name, experiment.tiers)
                provider = at_effort(factory, effort)
                result = await coding.run_item(
                    item, ctx, provider, experiment.budget, arm=arm
                )
                if experiment.self_review:
                    result = await _with_self_reviews(ctx, result, provider)
                spent += result.cost_usd + result.self_review_cost_usd
            await _keep(results, run_ids[name], result)
            scored[name].append(result)
            print(f"{name:<23}", end="")
            coding.print_result(result)

    async with results() as session:
        await session.execute(
            update(EvalRun)
            .where(EvalRun.id.in_(run_ids.values()))
            .values(finished_at=func.now())
        )
        await session.commit()
    return scored


def compared(by_arm: Mapping[str, Sequence[ItemResult]]) -> Comparison[str]:
    return compare(
        {arm: [ScoredItem.of(r.id, r) for r in rs] for arm, rs in by_arm.items()}
    )


# --------------------------------------------------------------------------------------
# Publishing
# --------------------------------------------------------------------------------------

PUBLISHED_BEGIN = "<!-- evals:experiment:begin -->"
PUBLISHED_END = "<!-- evals:experiment:end -->"


async def publish(
    results: async_sessionmaker[AsyncSession],
    name: str,
    items: Sequence[Item],
    path: pathlib.Path,
) -> None:
    """Write every round of a kept experiment, together, between the markers of docs/metrics.md.

    Refuses whatever would pass for a measurement of the dataset and is not one."""
    async with results() as session:
        kept = await read_experiment(session, name)
    if kept is None:
        raise SystemExit(f"there is no experiment {name!r} in DATABASE_URL")
    if kept.rehearsal:
        raise SystemExit(f"{name!r} is a rehearsal: its numbers are scripted")
    if not kept.finished:
        raise SystemExit(f"a round of {name!r} did not finish")
    ran = [{r.item for r in rs if r.state != "skipped"} for rs in kept.by_arm.values()]
    if missing := sorted({i.id for i in items} - set[str].intersection(*ran)):
        raise SystemExit(f"not the whole dataset: {', '.join(missing)} did not run")

    result = compare(
        {
            _label(strategy, effort): [ScoredItem.of(r.item, r) for r in rs]
            for (strategy, effort), rs in kept.by_arm.items()
        }
    )
    first, last = kept.runs[0], kept.runs[-1]
    dates = sorted({r.started_at.date().isoformat() for r in (first, last)})
    rounds = max(map(kept.rounds, kept.by_arm))
    scored = next(iter(result.arms.values())).scored
    block = "\n".join(
        [
            PUBLISHED_BEGIN,
            "",
            (
                f"Medido em {' e '.join(dates)} · experimento `{name}` · dataset `{first.dataset}` "
                f"· forte `{first.strong_model}` · barato `{first.cheap_model}` · "
                f"{rounds} {'rodada' if rounds == 1 else 'rodadas'} · "
                f"commit {', '.join(f'`{sha}`' for sha in kept.git_shas)}. "
                f"Gerado por `make evals-publish NAME={name}`."
            ),
            "",
            render_comparison(result),
            "",
            (
                f"**{scored} resultados por braço:** uma diferença de um ou dois sucessos é ruído, "
                "não um vencedor."
            ),
            "",
            PUBLISHED_END,
        ]
    )
    text = path.read_text(encoding="utf-8")
    before, rest = text.split(PUBLISHED_BEGIN, 1)
    _, after = rest.split(PUBLISHED_END, 1)
    path.write_text(before + block + after, encoding="utf-8")


def _label(strategy: str, effort: str) -> str:
    """The name `--arms` knows it by."""
    return strategy if effort == DEFAULT_EFFORT else f"{strategy}:{effort}"


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def parse_arms(value: str) -> dict[str, tuple[RoutingStrategy, Effort]]:
    arms: dict[str, tuple[RoutingStrategy, Effort]] = {}
    for name in value.split(","):
        strategy, _, effort = name.partition(":")
        effort = effort or DEFAULT_EFFORT
        if strategy not in STRATEGIES or effort not in EFFORTS:
            raise SystemExit(
                f"unknown arm {name!r}: a strategy ({', '.join(STRATEGIES)}) and, after a "
                f"colon, an effort ({', '.join(EFFORTS)})"
            )
        arm = (strategy, effort)
        if arm in arms.values():
            raise SystemExit(f"--arms names {name!r} twice")
        arms[name] = arm
    return arms


async def _amain(args: argparse.Namespace) -> int:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", args.name):
        raise SystemExit(
            "the experiment name takes letters, digits, '.', '_' and '-', up to 64"
        )
    arms = parse_arms(args.arms)
    # Read before GitHub is switched off, which rebuilds the settings: same value either way, but
    # this one is the application's database and nothing below may confuse it with the scratch one.
    results_url = get_settings().database_url
    coding.isolate_coding_github()
    items = coding.pick_items(args.dataset, args.only)
    engine = make_engine(results_url)
    kept_in = make_session_factory(engine)
    if args.publish:
        # Before anything asks for a key: this calls no model.
        try:
            await publish(kept_in, args.name, items, coding.DEFAULT_METRICS)
        finally:
            await engine.dispose()
        print(f"wrote {coding.DEFAULT_METRICS}")
        return 0
    factory_for = coding.provider_factories(args.provider)
    try:
        tiers = model_tiers(
            get_settings().model_copy(update={"warden_provider": args.provider})
        )
    except ProviderConfigError as exc:
        raise SystemExit(str(exc)) from None

    experiment = Experiment(
        name=args.name,
        dataset=args.dataset.stem,
        arms=arms,
        provider=args.provider,
        tiers=tiers,
        budget=Budget(
            max_iterations=coding.DEFAULT_MAX_ITERATIONS,
            max_usd=coding.DEFAULT_MAX_USD,
            max_seconds=coding.DEFAULT_MAX_SECONDS,
        ),
        total_cap=args.max_usd_total,
        self_review=args.self_review,
    )
    try:
        async with coding.eval_context() as ctx:
            scored = await run(experiment, items, ctx, kept_in, factory_for)
    finally:
        await engine.dispose()

    print(f"\n{render_comparison(compared(scored))}")
    flat = [r for results in scored.values() for r in results]
    total = sum((r.cost_usd + r.self_review_cost_usd for r in flat), Decimal(0))
    print(f"\nspent ${total:.4f}; kept as experiment {args.name!r}")
    # Same rule as evals/coding.py: a model failing an item is a result, a broken harness is not.
    done = any(r.state == "done" for r in flat)
    return 1 if not done or any(r.state == "error" for r in flat) else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="what these runs are filed under")
    parser.add_argument("--dataset", type=pathlib.Path, default=coding.DEFAULT_DATASET)
    parser.add_argument(
        "--provider", choices=["anthropic", "fake"], default="anthropic"
    )
    parser.add_argument("--arms", default=DEFAULT_ARMS)
    parser.add_argument(
        "--self-review", action="store_true", help="one more model call per item"
    )
    parser.add_argument("--only", help="comma-separated item ids")
    parser.add_argument(
        "--publish",
        action="store_true",
        help=f"run nothing: write what is kept under this name to {coding.DEFAULT_METRICS}",
    )
    parser.add_argument(
        "--max-usd-total",
        type=Decimal,
        default=DEFAULT_MAX_USD_TOTAL,
        help="stop starting new items once the running total reaches this",
    )
    return asyncio.run(_amain(parser.parse_args(argv)))


if __name__ == "__main__":
    configure_logging(stream=sys.stderr)
    sys.exit(main())
