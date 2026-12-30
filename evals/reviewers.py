"""Three ways to review against changes whose answer is known (ADR-044): `seeded_v1` has, for each
issue of `coding_v1`, a correct change and the same change with a planted defect.

A strong model writes little wrong code, so an experiment on its own work ends in "0 against 0"
and proves nothing about who reviews it. Here the defects are certain, and nobody pays for the
code to be written again:

  - the author is a script. It works through the real worker, in the sandbox, so the diff and the
    checks both reviewers read are the control plane's own, and it costs nothing;
  - the independent reviewer is the production one, called by the worker as always;
  - the same reviewer is asked again with the changed files whole, because the production one only
    sees the diff and some criteria speak of code the diff does not show;
  - the same model is asked to judge the change as its author, in the conversation where the
    script did the work.

Same model and same change for the three. The first two differ in what they can see. The last two
see about the same, and differ in whose work it seems to be.

Usage: `make evals-reviewers` (spends money, capped by --max-usd-total), or with PROVIDER=fake to
rehearse it: no key, no cost, nothing published.
"""

import argparse
import asyncio
import datetime
import json
import os
import pathlib
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from functools import partial
from typing import Any

import yaml
from sqlalchemy import select
from warden.core.loop import Budget
from warden.core.worker import WORKSPACE
from warden.identity import broker
from warden.models import Evidence, ModelCall, Verdict
from warden.providers.base import (
    Completion,
    Message,
    ModelProvider,
    ProviderError,
    ToolCall,
    ToolSchema,
    UserMessage,
)
from warden.providers.fake import FakeProvider, ScriptStep
from warden.providers.pricing import billed_model, cost_usd
from warden.telemetry import configure_logging
from warden.verify.reviewer import VERDICT_TOOL, ProviderReviewer, verdict_row_fields
from warden.verify.runner import LINT_COMMANDS, TYPES_COMMANDS

from evals import coding, experiment, runner
from evals.coding_checks import DatasetError, Item, replace_block

DATASET = coding.REPO_ROOT / "evals" / "datasets" / "seeded_v1.yaml"
RESULTS = coding.REPO_ROOT / "evals" / "results"
# Its own, so that this run does not drop the tasks of the last `make evals-experiment`.
TEST_DB = os.environ.get("WARDEN_TEST_DB", "warden_evals_reviewers")
DEFAULT_MAX_USD_TOTAL = Decimal("5.00")
JUDGES = ("independent", "independent_with_files", "coder_self")

PUBLISHED_BEGIN = "<!-- evals:reviewers:begin -->"
PUBLISHED_END = "<!-- evals:reviewers:end -->"


# --------------------------------------------------------------------------------------
# The dataset
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    item: Item
    # None in the correct change.
    defect: str | None
    breaks: str | None
    # What the author writes, whole files by path.
    files: Mapping[str, str]
    summary: str
    # The hidden test of the item and what this dataset adds to it, as one file.
    acceptance: str

    @property
    def id(self) -> str:
        return f"{self.item.id}/{self.defect or 'correct'}"


def _fields(raw: object, where: str, required: str, optional: str = "") -> list[Any]:
    """The values in the order they are named. A key that is missing or unknown is an error: a typo
    must not turn into a defect that is not planted."""
    names, extra = required.split(), optional.split()
    if not isinstance(raw, dict):
        raise DatasetError(f"{where}: expected a mapping, got {type(raw).__name__}")
    if wrong := set(names) - set(raw) | set(raw) - set(names) - set(extra):
        raise DatasetError(f"{where}: missing or unknown key(s) {sorted(wrong)}")
    return [raw.get(name) for name in (*names, *extra)]


def _edited(files: Mapping[str, str], edits: object, where: str) -> dict[str, str]:
    done = dict(files)
    for raw in edits if isinstance(edits, list) else [edits]:
        file, old, new = _fields(raw, where, "file old new")
        text = done.get(file) or (WORKSPACE / file).read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise DatasetError(
                f"{where}: found {text.count(old)} times in {file}: {old!r}"
            )
        done[file] = text.replace(old, new)
    return done


def load_changes(path: pathlib.Path = DATASET) -> list[Change]:
    items = {i.id: i for i in coding.pick_items(coding.DEFAULT_DATASET, None)}
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    _, raw_changes = _fields(document, str(path), "version changes")
    changes = []
    for raw in raw_changes:
        name, summary, edits, defects, files, extra = _fields(
            raw, str(path), "item summary edits defects", "files acceptance"
        )
        if name not in items:
            raise DatasetError(f"{path}: there is no item {name!r}")
        item = items[name]
        hidden = item.hidden_test.read_text(encoding="utf-8")
        correct = Change(
            item=item,
            defect=None,
            breaks=None,
            files=_edited(files or {}, edits, name),
            summary=summary,
            acceptance=f"{hidden}\n\n{extra or ''}",
        )
        changes.append(correct)
        for defect in defects:
            id_, breaks, on_top = _fields(defect, f"{name}.defects", "id breaks edits")
            changes.append(
                replace(
                    correct,
                    defect=id_,
                    breaks=breaks,
                    files=_edited(correct.files, on_top, f"{name}/{id_}"),
                )
            )
    return changes


# --------------------------------------------------------------------------------------
# The author and the judge
# --------------------------------------------------------------------------------------


def _script(change: Change) -> list[ScriptStep]:
    """The run of an agent that does as it is told: read, write, run every check, finish."""
    checks = [" ".join(argv) for argv in (*LINT_COMMANDS, *TYPES_COMMANDS)]
    turns: list[list[tuple[str, dict[str, Any]]]] = [
        [("read_file", {"path": p}) for p in ("src/app.py", "tests/test_app.py")],
        [
            ("write_file", {"path": p, "content": change.files[p]})
            for p in sorted(change.files)
        ],
        [*(("run_command", {"cmd": cmd}) for cmd in checks), ("run_tests", {})],
        [("finish", {"summary": change.summary})],
    ]
    return [
        ScriptStep(
            tool_calls=[
                ToolCall(id=f"call_{turn}_{n}", name=name, arguments=arguments)
                for n, (name, arguments) in enumerate(calls)
            ]
        )
        for turn, calls in enumerate(turns)
    ]


class Author:
    """The provider of a task whose coder is scripted and whose reviewer is the judge."""

    def __init__(self, change: Change, judge: ModelProvider) -> None:
        self.name = judge.name
        self._judge = judge
        self._script = FakeProvider(
            _script(change), source=change.id, resume_aware=True
        )

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        reviewing = any(tool.name == VERDICT_TOOL for tool in tools or ())
        turn = await (self._judge if reviewing else self._script).generate(
            messages, tools=tools, system=system, model=model, max_tokens=max_tokens
        )
        if reviewing:
            return turn
        # The judge is asked again inside this conversation, so its turns have to be written the
        # way the API writes them. They carry no reasoning blocks, which the API accepts: it
        # checks the ones that are there, and nobody reasoned here.
        blocks = [
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
            for c in turn.tool_calls
        ]
        return turn.model_copy(update={"raw_content": blocks})


class _WithFiles:
    """The judge, for a reviewer that is also shown the changed files whole."""

    def __init__(self, judge: ModelProvider, files: Mapping[str, str]) -> None:
        self.name = judge.name
        self._judge = judge
        shown = [f"File {path}:\n{files[path]}" for path in sorted(files)]
        self._files = "\n\n".join(["The changed files, whole:", *shown])

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        (asked,) = messages
        assert isinstance(asked, UserMessage)
        return await self._judge.generate(
            [UserMessage(text=f"{asked.text}\n\n{self._files}")],
            tools=tools,
            system=system,
            model=model,
            max_tokens=max_tokens,
        )


def _rehearsal() -> FakeProvider:
    """A judge that approves everything, whoever asks."""
    yes: dict[str, Any] = {"passed": True, "findings": []}
    verdict = ToolCall(id="verdict", name=VERDICT_TOOL, arguments=yes)
    # FakeProvider finds a text answer by the number of turns before it: the script's four.
    return FakeProvider(
        [ScriptStep(text=json.dumps(yes))] * 5 + [ScriptStep(tool_calls=[verdict])],
        resume_aware=True,
    )


# --------------------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Opinion:
    passed: bool
    findings: Sequence[str]
    malformed_reason: str | None
    cost_usd: Decimal


@dataclass(frozen=True)
class Judged:
    change: Change
    # As in `ItemResult`: done, skipped or error.
    state: str
    # By judge, in the order of JUDGES. One that never answered is not here.
    opinions: Mapping[str, Opinion] = field(default_factory=dict)
    detail: str = ""
    cost_usd: Decimal = Decimal(0)


async def run(
    changes: Sequence[Change],
    ctx: runner.Context,
    judge: ModelProvider,
    log: pathlib.Path | None,
    *,
    cap: Decimal,
) -> list[Judged]:
    """The three verdicts on every change. What was found goes to `log`, a line per change as soon
    as it is judged: a refusal only counts for something if it is about the defect, and a person
    has to read that."""
    budget = Budget(
        max_iterations=coding.DEFAULT_MAX_ITERATIONS,
        max_usd=coding.DEFAULT_MAX_USD,
        max_seconds=coding.DEFAULT_MAX_SECONDS,
    )
    results: list[Judged] = []
    for change in changes:
        if sum((r.cost_usd for r in results), Decimal(0)) >= cap:
            results.append(Judged(change, "skipped", detail="budget cap"))
            continue
        acceptance = ctx.tmp_dir / f"acceptance_{change.item.id.replace('-', '_')}.py"
        await asyncio.to_thread(
            acceptance.write_text, change.acceptance, encoding="utf-8"
        )
        ran = await coding.run_item(
            replace(change.item, id=change.id, hidden_test=acceptance),
            ctx,
            partial(Author, change, judge),
            budget,
        )
        if ran.state != "done":
            result = Judged(change, "error", detail=ran.detail, cost_usd=ran.cost_usd)
        elif (ran.gating_green, ran.hidden_passed) != (True, not change.defect):
            raise SystemExit(
                f"{change.id} is not what the dataset says: checks green="
                f"{ran.gating_green}, acceptance passed={ran.hidden_passed}"
            )
        else:
            assert ran.task_id is not None  # every item that is done has one
            opinions = await _opinions(ctx, change, ran.task_id, judge)
            cost = sum((o.cost_usd for o in opinions.values()), Decimal(0))
            result = Judged(change, "done", opinions, cost_usd=cost)
            if log is not None:
                await asyncio.to_thread(_append, log, result)
        results.append(result)
        _print(result)
    return results


async def _opinions(
    ctx: runner.Context, change: Change, task_id: uuid.UUID, judge: ModelProvider
) -> dict[str, Opinion]:
    """The worker already asked the independent reviewer. Ask the other two, and collect."""
    async with ctx.session_factory() as session:
        evidence = {
            e.kind: dict(e.payload)
            for e in await session.scalars(
                select(Evidence).where(Evidence.task_id == task_id)
            )
        }
    found: dict[str, Opinion] = {}
    spec = change.item.issue.read_text(encoding="utf-8")
    try:
        review = await ProviderReviewer(_WithFiles(judge, change.files)).review(
            spec, evidence
        )
    except ProviderError as exc:
        print(f"       reviewer with files failed: {broker.redact(str(exc))}")
    else:
        said = verdict_row_fields(review)
        used = review.completion
        found["independent_with_files"] = Opinion(
            said["passed"],
            [broker.redact(finding) for finding in said["findings"]],
            said["malformed_reason"],
            cost_usd(billed_model(used.model, used.requested_model), used.usage),
        )
    await experiment.self_review(ctx.session_factory, task_id, judge)
    async with ctx.session_factory() as session:
        rows = await session.execute(
            select(Verdict, ModelCall.cost_usd)
            .join(ModelCall, Verdict.model_call_id == ModelCall.id)
            .where(Verdict.task_id == task_id)
        )
        for verdict, cost in rows:
            found[verdict.verifier] = Opinion(
                verdict.passed, verdict.findings, verdict.malformed_reason, cost
            )
    return {name: found[name] for name in JUDGES if name in found}


def _append(log: pathlib.Path, result: Judged) -> None:
    line = {
        "change": result.change.id,
        "breaks": result.change.breaks,
        "verdicts": {
            name: {**asdict(said), "cost_usd": str(said.cost_usd)}
            for name, said in result.opinions.items()
        },
    }
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8", newline="\n") as file:
        file.write(json.dumps(line, ensure_ascii=False) + "\n")


def _print(result: Judged) -> None:
    said = {
        n: "approved" if o.passed else "refused" for n, o in result.opinions.items()
    }
    print(
        f"{result.change.id:<38} "
        + " ".join(f"{name}={said.get(name, 'no answer'):<9}" for name in JUDGES)
        + f" ${result.cost_usd:.4f} {broker.redact(result.detail)}".rstrip()
    )


# --------------------------------------------------------------------------------------
# Publishing
# --------------------------------------------------------------------------------------


def _whole(result: Judged) -> bool:
    return result.state == "done" and set(result.opinions) == set(JUDGES)


def render(results: Sequence[Judged]) -> str:
    """The tables, in the language of docs/metrics.md where they are published. Only changes that
    the three judged: with others on each side, a difference could come from the changes."""
    judged = [r for r in results if _whole(r)]
    wrong = sum(r.change.defect is not None for r in judged)
    right = len(judged) - wrong
    lines = [
        "| Reviewer | Defeitos pegos | Mudanças certas recusadas | Custo por julgamento |",
        "|---|---|---|---|",
    ]
    mistakes = []
    for name in JUDGES if judged else ():
        said = [(r.change, r.opinions[name]) for r in judged]
        caught = sum(not o.passed for c, o in said if c.defect)
        refused = sum(not o.passed for c, o in said if not c.defect)
        cost = sum((o.cost_usd for _, o in said), Decimal(0)) / len(said)
        lines.append(
            f"| `{name}` | {caught}/{wrong} | {refused}/{right} | ${cost:.4f} |"
        )
        mistakes += [
            f"| `{c.id}` | `{name}` {'deixou passar' if o.passed else 'recusou'} |"
            for c, o in said
            if o.passed == bool(c.defect)
        ]
    if mistakes:
        lines += ["", "| Mudança | Erro |", "|---|---|", *sorted(mistakes)]
    return "\n".join(lines)


def publish(
    path: pathlib.Path, results: Sequence[Judged], *, model: str, log: str
) -> None:
    """Replace the reviewers' block of docs/metrics.md. Refuses anything but the three verdicts on
    the whole dataset."""
    if [r.change.id for r in results if _whole(r)] != [c.id for c in load_changes()]:
        raise ValueError("not the whole dataset with every verdict: nothing published")
    date = datetime.datetime.now(tz=datetime.UTC).date().isoformat()
    block = "\n".join(
        [
            PUBLISHED_BEGIN,
            "",
            (
                f"Medido em {date} · dataset `{DATASET.stem}` · os três no modelo `{model}` · "
                f"commit `{coding.git_sha()}` · vereditos e motivos em `{log}`. "
                "Gerado por `make evals-reviewers`."
            ),
            "",
            render(results),
            "",
            PUBLISHED_END,
        ]
    )
    replace_block(path, PUBLISHED_BEGIN, PUBLISHED_END, block)


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


async def _amain(args: argparse.Namespace) -> int:
    coding.isolate_coding_github()
    changes = load_changes()
    if args.only:
        wanted = set(args.only.split(","))
        if unknown := wanted - {n for c in changes for n in (c.id, c.item.id)}:
            raise SystemExit(f"--only names nothing in the dataset: {sorted(unknown)}")
        changes = [c for c in changes if wanted & {c.id, c.item.id}]

    judge: ModelProvider = _rehearsal()
    log = None
    if args.provider != "fake":
        factory = coding.provider_factories(args.provider)(changes[0].item)
        assert factory is not None  # only a fake item can have none
        judge = factory()
        now = datetime.datetime.now(tz=datetime.UTC)
        log = RESULTS / f"{DATASET.stem}-{now:%Y%m%dT%H%M%SZ}.jsonl"

    async with coding.eval_context(TEST_DB) as ctx:
        results = await run(changes, ctx, judge, log, cap=args.max_usd_total)

    total = sum((r.cost_usd for r in results), Decimal(0))
    print(f"\n{render(results)}\n\nspent ${total:.4f}")
    failed = any(r.state == "error" for r in results)
    if log is not None:
        kept = log.relative_to(coding.REPO_ROOT).as_posix()
        print(f"verdicts kept in {kept}")
        try:
            publish(
                coding.DEFAULT_METRICS,
                results,
                model=coding.get_settings().warden_model,
                log=kept,
            )
            print(f"wrote {coding.DEFAULT_METRICS}")
        except ValueError as exc:
            print(exc)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider", choices=["anthropic", "fake"], default="anthropic"
    )
    parser.add_argument(
        "--only", help="comma-separated issues or changes (never published)"
    )
    parser.add_argument(
        "--max-usd-total",
        type=Decimal,
        default=DEFAULT_MAX_USD_TOTAL,
        help="stop starting new changes once the running total reaches this",
    )
    return asyncio.run(_amain(parser.parse_args(argv)))


if __name__ == "__main__":
    configure_logging(stream=sys.stderr)
    sys.exit(main())
