"""The planted defects and the two reviewers that judge them (ADR-044): the dataset proves itself,
the author's turns look like the model's own, and only a whole measurement is published."""

import itertools
import json
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from warden.core.worker import POLICY_FILE, WORKSPACE
from warden.policy.engine import load_policy
from warden.providers.anthropic import to_anthropic_messages
from warden.providers.base import (
    AssistantMessage,
    Completion,
    Message,
    ProviderError,
    ToolCall,
    ToolSchema,
    Usage,
    UserMessage,
)
from warden.verify.reviewer import VERDICT_TOOL
from warden.verify.runner import LINT_COMMANDS, TYPES_COMMANDS

from evals import coding, reviewers, runner
from evals.coding_checks import DatasetError, ItemResult

aio = pytest.mark.asyncio(loop_scope="module")
CHANGES = reviewers.load_changes(reviewers.DATASET)


def _change(id: str) -> reviewers.Change:
    return next(c for c in CHANGES if c.id == id)


# --------------------------------------------------------------------------------------
# The dataset
# --------------------------------------------------------------------------------------


def test_every_issue_has_a_correct_change_and_two_defects() -> None:
    by_item: dict[str, list[str | None]] = {}
    for change in CHANGES:
        by_item.setdefault(change.item.id, []).append(change.defect)
    assert sorted(by_item) == [f"issue-{n:02}" for n in range(1, 11)]
    for defects in by_item.values():
        assert defects[0] is None and None not in defects[1:]
        assert len(defects) == 3
    assert len({c.id for c in CHANGES}) == 30


def _run(argv: Sequence[str], cwd: pathlib.Path) -> tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-m", *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout[-1500:] + done.stderr[-500:]


def test_no_check_gives_a_defect_away_and_the_acceptance_tests_do(
    tmp_path: pathlib.Path,
) -> None:
    """The experiment is worth what this says: a defect the checks see would be no test of a
    reviewer, and a correct change that is not correct would make a good reviewer look wrong."""

    def wrong(change: reviewers.Change) -> str | None:
        workspace = tmp_path / change.id.replace("/", "-")
        for source in WORKSPACE.rglob("*"):
            path = source.relative_to(WORKSPACE)
            if source.is_file() and path.parts[0] in ("src", "tests", "pyproject.toml"):
                (workspace / path).parent.mkdir(parents=True, exist_ok=True)
                (workspace / path).write_bytes(source.read_bytes())
        for name, content in change.files.items():
            (workspace / name).write_text(content, encoding="utf-8")
        tests = ("pytest", "-q", "-p", "no:cacheprovider")
        for argv in (*LINT_COMMANDS, *TYPES_COMMANDS, tests):
            code, output = _run(argv, workspace)
            if code != 0:
                return f"{change.id}: {argv[0]} is red\n{output}"
        # The hidden test of issue 10 counts log lines, and silences the HTTP client of the sandbox
        # image. This environment has a newer one, under another name.
        (workspace / "conftest.py").write_text(
            "import logging\nlogging.getLogger('httpx2').disabled = True\n"
        )
        (workspace / "acceptance.py").write_text(change.acceptance, encoding="utf-8")
        code, output = _run((*tests, "acceptance.py"), workspace)
        # 1 is "a test failed". Anything else would be a broken test passing for a found defect.
        if code != (1 if change.defect else 0):
            return f"{change.id}: acceptance exited {code}\n{output}"
        return None

    with ThreadPoolExecutor(4) as pool:
        assert [w for w in pool.map(wrong, CHANGES) if w] == []


_ONE = """
version: 1
changes:
  - item: issue-08
    summary: done
    edits: [{file: src/app.py, old: '"average_price_cents": total', new: '"average_price_cents": 1'}]
    defects:
      - {id: bad, breaks: all of it, edits: [{file: src/app.py, old: '"average_price_cents": 1', new: '"average_price_cents": 2'}]}
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("summary: done", "sumary: done"),
        ("breaks: all of it, ", ""),
        ("item: issue-08", "item: issue-99"),
        # The text to replace is not there, or is there more than once.
        ("old: '\"average_price_cents\": total'", "old: 'averege'"),
        ("old: '\"average_price_cents\": total'", "old: 'widget'"),
    ],
)
def test_a_dataset_that_does_not_say_what_it_means_is_refused(
    tmp_path: pathlib.Path, old: str, new: str
) -> None:
    path = tmp_path / "seeded.yaml"
    path.write_text(_ONE, encoding="utf-8")
    assert [c.id for c in reviewers.load_changes(path)] == [
        "issue-08/correct",
        "issue-08/bad",
    ]
    assert old in _ONE
    path.write_text(_ONE.replace(old, new), encoding="utf-8")
    with pytest.raises(DatasetError):
        reviewers.load_changes(path)


# --------------------------------------------------------------------------------------
# The author and the judge
# --------------------------------------------------------------------------------------


class _Judge:
    """A model that trusts itself and not others: refuses as a reviewer, approves as the coder."""

    name = "anthropic"

    def __init__(self) -> None:
        self.asked: list[list[Message]] = []

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        self.asked.append(list(messages))
        reviewing = [t.name for t in tools or ()] == [VERDICT_TOOL]
        verdict = {"passed": not reviewing, "findings": ["no 404"] if reviewing else []}
        return Completion(
            provider="anthropic",
            model="claude-opus-5-5",
            stop_reason="tool_use" if reviewing else "end_turn",
            text="" if reviewing else json.dumps(verdict),
            tool_calls=[ToolCall(id="v", name=VERDICT_TOOL, arguments=verdict)]
            if reviewing
            else [],
            usage=Usage(input_tokens=1000, output_tokens=100),
            raw_content=[],
        )


@aio
async def test_the_authors_turns_have_the_shape_the_judge_would_have_written() -> None:
    """The coder is asked inside this conversation, and the API only takes its own format."""
    author = reviewers.Author(_change("issue-01/second-delete-204"), _Judge())
    turn = await author.generate(
        [UserMessage(text="spec"), AssistantMessage(raw_content=[])], tools=[]
    )
    (block,) = [b for b in turn.raw_content if b["type"] == "tool_use"][:1]
    assert (block["name"], block["input"]["path"]) == ("write_file", "src/app.py")
    assert "_WIDGETS.pop(widget_id, None)" in block["input"]["content"]
    assert block["id"] == turn.tool_calls[0].id


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def ctx(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[runner.Context]:
    patch = pytest.MonkeyPatch()
    for key in ("GITHUB_REPO", "GITHUB_TOKEN", "GITHUB_API_URL"):
        patch.setenv(key, "x")
    coding.isolate_coding_github()
    runner.TEST_DB = coding.TEST_DB
    session_factory, url = await runner.prepare_database()
    yield runner.Context(
        session_factory=session_factory,
        keys=runner.ephemeral_keys(),
        policy=load_policy(POLICY_FILE),
        tmp_dir=tmp_path_factory.mktemp("reviewers"),
        test_db_url=url,
    )
    coding.get_settings.cache_clear()
    patch.undo()


def _blocks(message: Any) -> list[dict[str, Any]]:
    return list(message["content"])


@pytest.mark.sandbox
@aio
async def test_three_judge_the_same_change_and_differ_in_what_they_know(
    ctx: runner.Context, tmp_path: pathlib.Path
) -> None:
    judge = _Judge()
    log = tmp_path / "verdicts.jsonl"
    changes = [_change("issue-01/correct"), _change("issue-01/second-delete-204")]

    results = await reviewers.run(changes, ctx, judge, log, cap=Decimal(5))

    assert [r.state for r in results] == ["done", "done"], [r.detail for r in results]
    assert [{k: v.passed for k, v in r.opinions.items()} for r in results] == [
        {"independent": False, "independent_with_files": False, "coder_self": True}
    ] * 2
    assert all(v.cost_usd > 0 for r in results for v in r.opinions.values())

    # Three paid calls per change, and nothing else reached the judge.
    assert len(judge.asked) == 6
    (diff_only,), (with_files,), coder = judge.asked[3:]
    assert isinstance(diff_only, UserMessage) and isinstance(with_files, UserMessage)
    # The issue asks for "the same error shape" as a handler the diff does not show. In the first
    # paid run that alone made the reviewer refuse a correct change and approve a wrong one.
    assert "def get_widget" not in diff_only.text
    assert with_files.text.startswith(diff_only.text)
    assert "def get_widget" in with_files.text
    assert "def test_delete_removes_the_widget" in with_files.text
    turns = [m for m in coder if isinstance(m, AssistantMessage)]
    assert "_WIDGETS.pop(widget_id, None)" in json.dumps(turns[1].raw_content)

    # What the API refuses with a 400: roles that do not alternate, and a call left unanswered.
    wire = to_anthropic_messages(coder)
    assert [m["role"] for m in wire] == ["user", "assistant"] * 4 + ["user"]
    for said, answered in itertools.pairwise(wire):
        if said["role"] == "assistant":
            calls = [b["id"] for b in _blocks(said) if b["type"] == "tool_use"]
            answers = [b for b in _blocks(answered) if b["type"] == "tool_result"]
            assert [b["tool_use_id"] for b in answers] == calls
            # The script's own calls all worked: a refused one would tell the judge something.
            assert not any(b.get("is_error") for b in answers), answers

    # Kept as they come: the scratch database is dropped by the next run.
    lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [line["change"] for line in lines] == [c.id for c in changes]
    assert lines[1]["breaks"] == changes[1].breaks
    assert lines[1]["verdicts"]["independent"] == {
        "passed": False,
        "findings": ["no 404"],
        "malformed_reason": None,
        "cost_usd": str(results[1].opinions["independent"].cost_usd),
    }
    assert list(lines[1]["verdicts"]) == list(reviewers.JUDGES)


@aio
async def test_a_change_that_is_not_what_the_dataset_says_stops_the_run(
    ctx: runner.Context, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fixed_after_all(*_: Any, **__: Any) -> ItemResult:
        return ItemResult(id="x", state="done", gating_green=True, hidden_passed=True)

    monkeypatch.setattr(coding, "run_item", fixed_after_all)
    judge = _Judge()
    with pytest.raises(SystemExit, match="issue-01/second-delete-204"):
        await reviewers.run(
            [_change("issue-01/second-delete-204")],
            ctx,
            judge,
            tmp_path / "v.jsonl",
            cap=Decimal(5),
        )
    assert judge.asked == []


@aio
async def test_the_cap_stops_new_changes(
    ctx: runner.Context, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def costly(item: Any, *_: Any, **__: Any) -> ItemResult:
        return ItemResult(id=item.id, state="error", cost_usd=Decimal(3))

    monkeypatch.setattr(coding, "run_item", costly)
    results = await reviewers.run(CHANGES[:3], ctx, _Judge(), None, cap=Decimal(5))
    assert [r.state for r in results] == ["error", "error", "skipped"]


@aio
async def test_an_outage_leaves_the_judge_out_instead_of_counting_a_refusal(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Down(_Judge):
        async def generate(self, *_: Any, **__: Any) -> Completion:
            raise ProviderError(
                provider="anthropic",
                model="m",
                error_type="overloaded_error",
                status_code=529,
                detail="overloaded",
            )

    async def scored(item: Any, *_: Any, **__: Any) -> ItemResult:
        return ItemResult(
            id=item.id,
            state="done",
            gating_green=True,
            hidden_passed=True,
            task_id=uuid.uuid4(),
        )

    async def no_answer(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(coding, "run_item", scored)
    monkeypatch.setattr(reviewers.experiment, "self_review", no_answer)
    (result,) = await reviewers.run(CHANGES[:1], ctx, _Down(), None, cap=Decimal(5))
    assert (result.state, dict(result.opinions)) == ("done", {})


# --------------------------------------------------------------------------------------
# Publishing
# --------------------------------------------------------------------------------------

_DOC = f"before\n{reviewers.PUBLISHED_BEGIN}\nOLD\n{reviewers.PUBLISHED_END}\nafter\n"


COSTS = {"independent": "0.02", "independent_with_files": "0.03", "coder_self": "0.04"}


def _measured() -> list[reviewers.Judged]:
    """Every change judged by the three, and nobody wrong."""
    return [
        reviewers.Judged(
            change=c,
            state="done",
            opinions={
                name: reviewers.Opinion(c.defect is None, [], None, Decimal(cost))
                for name, cost in COSTS.items()
            },
        )
        for c in CHANGES
    ]


def _flip(result: reviewers.Judged, judge: str) -> reviewers.Judged:
    said = result.opinions[judge]
    return replace(
        result,
        opinions={**result.opinions, judge: replace(said, passed=not said.passed)},
    )


def test_the_table_names_every_mistake(tmp_path: pathlib.Path) -> None:
    results = _measured()
    missed = next(i for i, c in enumerate(CHANGES) if c.id == "issue-08/rounded-down")
    results[missed] = _flip(results[missed], "coder_self")
    results[0] = _flip(results[0], "independent")
    doc = tmp_path / "metrics.md"
    doc.write_text(_DOC, encoding="utf-8")

    reviewers.publish(doc, results, model="claude-opus-5-5", log="v.jsonl")

    text = doc.read_text(encoding="utf-8")
    assert (
        text.startswith("before\n") and text.endswith("after\n") and "OLD" not in text
    )
    assert "| `independent` | 20/20 | 1/10 | $0.0200 |" in text
    assert "| `independent_with_files` | 20/20 | 0/10 | $0.0300 |" in text
    assert "| `coder_self` | 19/20 | 0/10 | $0.0400 |" in text
    assert "| `issue-08/rounded-down` | `coder_self` deixou passar |" in text
    assert "| `issue-01/correct` | `independent` recusou |" in text
    assert text.count("`issue-") == 2
    assert "`v.jsonl`" in text


@pytest.mark.parametrize("missing", ["the change", *COSTS])
def test_half_a_measurement_is_not_published(
    tmp_path: pathlib.Path, missing: str
) -> None:
    results = _measured()
    left = {k: v for k, v in results[7].opinions.items() if k != missing}
    results[7] = (
        replace(results[7], state="skipped", opinions={})
        if missing == "the change"
        else replace(results[7], opinions=left)
    )
    doc = tmp_path / "metrics.md"
    doc.write_text(_DOC, encoding="utf-8")
    with pytest.raises(ValueError, match="not the whole"):
        reviewers.publish(doc, results, model="m", log="v.jsonl")
    with pytest.raises(ValueError, match="not the whole"):
        reviewers.publish(doc, _measured()[:3], model="m", log="v.jsonl")
    assert doc.read_text(encoding="utf-8") == _DOC


def test_the_document_has_the_place_the_table_goes_to() -> None:
    text = coding.DEFAULT_METRICS.read_text(encoding="utf-8")
    assert text.count(reviewers.PUBLISHED_BEGIN) == 1
    assert text.index(reviewers.PUBLISHED_BEGIN) < text.index(reviewers.PUBLISHED_END)
