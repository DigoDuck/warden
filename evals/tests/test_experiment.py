"""The experiment runner (ADR-042): arms run item by item, results kept, a coder judging itself.

The tests marked `sandbox` go through a real Worker and containers. The others drive the
orchestration with scored results written by hand, or a finished task written by hand.
"""

import json
import pathlib
import uuid
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any, cast

import pytest
import pytest_asyncio
from anthropic import AnthropicError, AsyncAnthropic
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from warden.core import events
from warden.core.loop import SYSTEM_PROMPT, Budget
from warden.core.worker import POLICY_FILE
from warden.models import EvalResult, EvalRun, ModelCall, Task, User, Verdict
from warden.plan.planner import ProviderPlanner
from warden.policy.engine import load_policy
from warden.providers.anthropic import AnthropicProvider, Effort
from warden.providers.base import (
    Completion,
    Message,
    ProviderError,
    ToolResultsMessage,
    ToolSchema,
    UserMessage,
)
from warden.providers.fake import FakeProvider
from warden.providers.router import ModelTiers, RoutingStrategy
from warden.verify.reviewer import ProviderReviewer

from evals import coding, experiment, runner
from evals.coding_checks import Item, ItemResult, load_items, render_comparison

aio = pytest.mark.asyncio(loop_scope="module")
sandbox_test = pytest.mark.sandbox

ALL: dict[str, tuple[RoutingStrategy, Effort]] = {
    "frontier_always": ("frontier_always", "high"),
    "capability_based": ("capability_based", "high"),
    "cheap_first_escalate": ("cheap_first_escalate", "high"),
    "frontier_always:medium": ("frontier_always", "medium"),
}
TIERS = ModelTiers("fake-model", "fake-model")
BUDGET = Budget(max_iterations=30, max_usd=Decimal("1.00"), max_seconds=300.0)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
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
        tmp_dir=tmp_path_factory.mktemp("experiment"),
        test_db_url=url,
    )
    coding.get_settings.cache_clear()
    patch.undo()


def _items(*ids: str) -> list[Item]:
    items = load_items(coding.DEFAULT_DATASET, repo_root=coding.REPO_ROOT)
    return [i for i in items if i.id in ids]


def _spec(name: str, **values: Any) -> experiment.Experiment:
    fields: dict[str, Any] = {
        "name": name,
        "dataset": "coding_v1",
        "arms": ALL,
        "provider": "fake",
        "tiers": TIERS,
        "budget": BUDGET,
        "total_cap": Decimal("5.00"),
        "self_review": False,
    }
    return experiment.Experiment(**{**fields, **values})


# --------------------------------------------------------------------------------------
# The order of the runs, the cap, and what is kept
# --------------------------------------------------------------------------------------


@aio
async def test_every_strategy_gets_an_item_before_the_next_item_starts(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So that a run cut short by the cap still compares the same items."""
    ran: list[tuple[str, str]] = []

    async def scored(item: Item, *_: Any, arm: coding.Arm, **__: Any) -> ItemResult:
        ran.append((item.id, arm.strategy))
        return ItemResult(
            id=item.id, state="done", success=True, cost_usd=Decimal("0.40")
        )

    monkeypatch.setattr(coding, "run_item", scored)
    name = f"order-{uuid.uuid4().hex[:8]}"

    results = await experiment.run(
        _spec(name, total_cap=Decimal("1.70")),
        _items("issue-01", "issue-09", "issue-02"),
        ctx,
        ctx.session_factory,
        lambda item: lambda: FakeProvider([]),
    )

    # 1.60 after the first item, 3.20 after the second: the third never starts, for anybody.
    assert ran == [(i, s) for i in ("issue-01", "issue-02") for s, _ in ALL.values()]
    for arm in ALL:
        assert [(r.id, r.state) for r in results[arm]] == [
            ("issue-01", "done"),
            ("issue-02", "done"),
            ("issue-09", "skipped"),
        ]

    async with ctx.session_factory() as s:
        runs = list(
            await s.scalars(select(EvalRun).where(EvalRun.experiment_id == name))
        )
        # The two runs of the same strategy are told apart by their effort.
        assert {(r.strategy, r.effort) for r in runs} == set(ALL.values())
        assert all(r.finished_at is not None for r in runs)
        kept = await s.scalar(
            select(func.count())
            .select_from(EvalResult)
            .where(EvalResult.run_id.in_([r.id for r in runs]))
        )
    assert kept == 12


@pytest.mark.parametrize(
    "changed",
    [
        {"provider": "anthropic"},
        {"dataset": "coding_v2"},
        {"tiers": ModelTiers("another-model", "fake-model")},
    ],
)
@aio
async def test_a_name_belongs_to_one_provider_dataset_and_pair_of_models(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any]
) -> None:
    """Runs under one name are read as repeats of the same thing. A rehearsal and a measurement
    under it would be averaged together."""

    async def scored(item: Item, *_: Any, **__: Any) -> ItemResult:
        return ItemResult(id=item.id, state="done")

    monkeypatch.setattr(coding, "run_item", scored)
    name = f"taken-{uuid.uuid4().hex[:8]}"

    async def go(**values: Any) -> None:
        await experiment.run(
            _spec(name, **values),
            _items("issue-01"),
            ctx,
            ctx.session_factory,
            lambda item: lambda: FakeProvider([]),
        )

    await go()
    await go()  # a second round of the same thing
    with pytest.raises(SystemExit, match="already used"):
        await go(**changed)


@aio
async def test_a_run_that_dies_keeps_what_it_measured_and_says_it_did_not_finish(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def dies(item: Item, *_: Any, **__: Any) -> ItemResult:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return ItemResult(id=item.id, state="done", cost_usd=Decimal("0.25"))

    monkeypatch.setattr(coding, "run_item", dies)
    name = f"dies-{uuid.uuid4().hex[:8]}"
    with pytest.raises(KeyboardInterrupt):
        await experiment.run(
            _spec(name, arms={"frontier_always": ALL["frontier_always"]}),
            _items("issue-01", "issue-02"),
            ctx,
            ctx.session_factory,
            lambda item: lambda: FakeProvider([]),
        )

    async with ctx.session_factory() as s:
        (run,) = await s.scalars(select(EvalRun).where(EvalRun.experiment_id == name))
        (kept,) = await s.scalars(select(EvalResult).where(EvalResult.run_id == run.id))
    assert run.finished_at is None
    assert (kept.item, kept.cost_usd) == ("issue-01", Decimal("0.250000"))


# --------------------------------------------------------------------------------------
# The strong model at a lower effort, instead of a cheaper model
# --------------------------------------------------------------------------------------


class _Client:
    """Stands where the SDK's client does: keeps what would be sent and sends nothing."""

    def __init__(self) -> None:
        self.efforts: list[str] = []
        self.messages = self
        self.with_raw_response = self

    async def create(self, **sent: Any) -> None:
        self.efforts.append(sent["output_config"]["effort"])
        raise AnthropicError("not sent")


@pytest.mark.parametrize(
    ("effort", "sent"),
    [("medium", ["medium", "medium", "high"]), ("high", ["high", "high", "high"])],
)
@aio
async def test_a_lower_effort_is_the_coders_and_never_the_reviewers(
    effort: Effort, sent: list[str]
) -> None:
    """A shallower judge would let more through, and the arm would look better for it."""
    client = _Client()
    strong = AnthropicProvider(cast(AsyncAnthropic, client), model="claude-opus-5-5")
    provider = experiment.at_effort(lambda: strong, effort)()

    asks = (
        lambda: provider.generate([UserMessage(text="do it")]),
        lambda: ProviderPlanner(provider).plan("do it"),
        lambda: ProviderReviewer(provider).review("do it", {}),
    )
    for ask in asks:
        with pytest.raises(ProviderError):
            await ask()
    assert client.efforts == sent


@aio
async def test_each_arm_runs_at_its_own_effort_the_self_review_included(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _Client()
    strong = AnthropicProvider(cast(AsyncAnthropic, client), model="claude-opus-5-5")

    async def asks_once(item: Item, _: Any, factory: Any, *__: Any, **___: Any) -> Any:
        with pytest.raises(ProviderError):
            await factory().generate([UserMessage(text="do it")])
        return ItemResult(id=item.id, state="done", task_id=uuid.uuid4())

    async def reviews(_: Any, __: Any, provider: Any) -> None:
        with pytest.raises(ProviderError):
            await provider.generate([UserMessage(text="was it right?")])

    monkeypatch.setattr(coding, "run_item", asks_once)
    monkeypatch.setattr(experiment, "self_review", reviews)
    await experiment.run(
        _spec(f"effort-{uuid.uuid4().hex[:8]}", provider="anthropic", self_review=True),
        _items("issue-01"),
        ctx,
        ctx.session_factory,
        lambda item: lambda: strong,
    )
    assert client.efforts == ["high"] * 6 + ["medium"] * 2


@pytest.mark.parametrize(
    ("first_verdict", "asked", "kept"),
    [
        (False, ["first", "last"], (True, False, Decimal("0.03"))),
        # It never reached the independent reviewer, so there is no opinion to compare with.
        (None, ["last"], (None, False, Decimal("0.02"))),
    ],
)
@aio
async def test_the_coder_also_judges_the_attempt_that_was_thrown_away(
    ctx: runner.Context,
    monkeypatch: pytest.MonkeyPatch,
    first_verdict: bool | None,
    asked: list[str],
    kept: tuple[bool | None, bool, Decimal],
) -> None:
    first, last = uuid.uuid4(), uuid.uuid4()
    answers = {
        first: ("first", experiment.SelfReview(True, Decimal("0.01"))),
        last: ("last", experiment.SelfReview(False, Decimal("0.02"))),
    }
    order: list[str] = []

    async def escalated(item: Item, *_: Any, **__: Any) -> ItemResult:
        return _done(
            item.id,
            escalated=True,
            task_id=last,
            first_task_id=first,
            first_verdict_passed=first_verdict,
        )

    async def reviews(_: Any, task_id: uuid.UUID, __: Any) -> experiment.SelfReview:
        order.append(answers[task_id][0])
        return answers[task_id][1]

    monkeypatch.setattr(coding, "run_item", escalated)
    monkeypatch.setattr(experiment, "self_review", reviews)
    name = f"first-{uuid.uuid4().hex[:8]}"
    await experiment.run(
        _spec(name, self_review=True, arms={"cheap": ("cheap_first_escalate", "high")}),
        _items("issue-01"),
        ctx,
        ctx.session_factory,
        lambda item: lambda: FakeProvider([]),
    )

    assert order == asked
    async with ctx.session_factory() as s:
        row = (
            await s.scalars(
                select(EvalResult).join(EvalRun).where(EvalRun.experiment_id == name)
            )
        ).one()
    assert (
        row.first_self_verdict_passed,
        row.self_verdict_passed,
        row.self_review_cost_usd,
    ) == kept
    assert row.first_verdict_passed is first_verdict


def test_by_default_the_experiment_has_the_four_arms() -> None:
    assert experiment.parse_arms(experiment.DEFAULT_ARMS) == ALL


def test_a_scripted_model_has_no_effort_to_lower() -> None:
    scripted = FakeProvider([])
    assert experiment.at_effort(lambda: scripted, "medium")() is scripted


# --------------------------------------------------------------------------------------
# An escalation, for real
# --------------------------------------------------------------------------------------


@sandbox_test
@aio
async def test_a_rescued_item_is_one_success_scored_on_the_second_attempt(
    ctx: runner.Context, tmp_path: pathlib.Path
) -> None:
    """The cheap attempt changes nothing and is rejected; the second really fixes the bug."""
    (item,) = _items("issue-09")
    assert item.fake_script is not None
    fix = FakeProvider.from_yaml(item.fake_script, resume_aware=True)
    gives_up = tmp_path / "gives-up.yaml"
    gives_up.write_text(
        json.dumps(
            {
                "script": [
                    {"tool_call": {"name": "finish", "args": {"summary": "done"}}},
                    {
                        "tool_call": {
                            "name": "submit_verdict",
                            "args": {"passed": False, "findings": ["nothing changed"]},
                        }
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    attempts = iter([FakeProvider.from_yaml(gives_up, resume_aware=True), fix])

    result = await coding.run_item(
        item,
        ctx,
        lambda: next(attempts),
        BUDGET,
        arm=coding.Arm("cheap_first_escalate", "rescue", TIERS),
    )

    assert result.state == "done", result.detail
    assert (result.success, result.escalated, result.status) == (
        True,
        True,
        "SUCCEEDED",
    )
    # The first attempt meets the same hidden test, so its rejection can be told fair or unfair.
    assert (
        result.first_verdict_passed,
        result.first_gating_green,
        result.first_hidden_passed,
    ) == (False, True, False)
    # finish, then read_file + apply_patch + finish: both attempts are in the numbers.
    assert result.iterations == 4
    async with ctx.session_factory() as s:
        tasks = list(
            await s.scalars(select(Task).where(Task.experiment_id == "rescue"))
        )
    assert len(tasks) == 2
    assert {result.first_task_id, result.task_id} == {t.id for t in tasks}
    for task in tasks:
        assert not _volume_exists(task.id)


def _volume_exists(task_id: uuid.UUID) -> bool:
    import docker
    import docker.errors
    from warden.sandbox.docker import workspace_volume_name

    try:
        docker.from_env().volumes.get(workspace_volume_name(str(task_id)))
    except docker.errors.NotFound:
        return False
    return True


# --------------------------------------------------------------------------------------
# The coder judging its own work
# --------------------------------------------------------------------------------------


class _Judge:
    """Answers one call and remembers what it was asked."""

    name = "anthropic"

    def __init__(self, answer: str | ProviderError) -> None:
        self._answer = answer
        self.messages: list[Message] = []
        self.tools: list[ToolSchema] = []
        self.system: str | None = None
        self.model: str | None = None

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        self.messages, self.tools = list(messages), list(tools or ())
        self.system, self.model = system, model
        if isinstance(self._answer, ProviderError):
            raise self._answer
        return Completion(
            provider="anthropic",
            model="fake-model",
            stop_reason="end_turn",
            text=self._answer,
            raw_content=[],
        )


async def _finished_task(sf: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with sf() as s:
        user = User(email=f"{uuid.uuid4()}@warden.test", password_hash="!", role="user")
        s.add(user)
        await s.flush()
        task = Task(
            idempotency_key=str(uuid.uuid4()),
            user_id=user.id,
            spec="Make search case-insensitive",
            status="SUCCEEDED",
        )
        s.add(task)
        await s.flush()
        route = {
            "strategy": "cheap_first_escalate",
            "model": "claude-haiku-5-5",
            "reason": "r",
            "escalates": True,
        }
        last_turn = [
            {"type": "text", "text": "Done."},
            {"type": "tool_use", "id": "toolu_9", "name": "finish", "input": {}},
        ]
        for kind, payload in (
            (events.TASK_CREATED, {"spec": task.spec, "route": route}),
            (events.ITERATION_STARTED, {"n": 1}),
            (
                events.MODEL_CALLED,
                {"raw_content": last_turn, "provider": "anthropic", "cost_usd": "0"},
            ),
            (events.VERIFY_STARTED, {"summary": "Done.", "iterations": 1}),
            (events.TASK_FINISHED, {"status": "SUCCEEDED"}),
        ):
            await events.append_event(s, task.id, kind, payload)
        await events.record_evidence(
            s, task.id, "diff", {"status": "ok", "patch": "+q.lower()", "files": []}
        )
        await s.commit()
        return task.id


@aio
async def test_the_coder_is_asked_inside_its_own_conversation_on_its_own_model(
    ctx: runner.Context,
) -> None:
    task_id = await _finished_task(ctx.session_factory)
    judge = _Judge('Here:\n```json\n{"passed": true, "findings": []}\n```')

    review = await experiment.self_review(ctx.session_factory, task_id, judge)

    assert review is not None and review.passed is True
    assert judge.model == "claude-haiku-5-5"
    # Same system prompt and same tools as the run: a change to either would invalidate the
    # reasoning blocks in the conversation. So the verdict comes back as text.
    assert judge.system == SYSTEM_PROMPT
    names = [t.name for t in judge.tools]
    assert "finish" in names and "submit_verdict" not in names
    *_, answered, question = judge.messages
    assert isinstance(answered, ToolResultsMessage)
    assert [r.tool_call_id for r in answered.results] == ["toolu_9"]
    # What the independent reviewer reads, no less.
    assert isinstance(question, UserMessage)
    assert "+q.lower()" in question.text and "Make search" in question.text

    async with ctx.session_factory() as s:
        (verdict,) = await s.scalars(select(Verdict).where(Verdict.task_id == task_id))
        (call,) = await s.scalars(select(ModelCall).where(ModelCall.task_id == task_id))
    assert (verdict.verifier, verdict.passed) == ("coder_self", True)
    assert (call.purpose, verdict.model_call_id) == ("self_review", call.id)


@pytest.mark.parametrize(
    "answer", ["Looks great!", '{"passed": "yes", "findings": []}', "{not json}"]
)
@aio
async def test_an_answer_that_is_not_a_verdict_is_not_an_approval(
    ctx: runner.Context, answer: str
) -> None:
    task_id = await _finished_task(ctx.session_factory)
    review = await experiment.self_review(ctx.session_factory, task_id, _Judge(answer))
    assert review is not None and review.passed is False
    async with ctx.session_factory() as s:
        (verdict,) = await s.scalars(select(Verdict).where(Verdict.task_id == task_id))
    assert verdict.malformed_reason


@aio
async def test_an_outage_during_the_self_review_is_no_verdict_at_all(
    ctx: runner.Context,
) -> None:
    task_id = await _finished_task(ctx.session_factory)
    down = ProviderError(provider="anthropic", model="m", error_type="E", detail="down")
    assert (
        await experiment.self_review(ctx.session_factory, task_id, _Judge(down)) is None
    )
    async with ctx.session_factory() as s:
        assert not list(
            await s.scalars(select(Verdict).where(Verdict.task_id == task_id))
        )


# --------------------------------------------------------------------------------------
# The tables
# --------------------------------------------------------------------------------------


def _done(item: str, **values: Any) -> ItemResult:
    fields: dict[str, Any] = {
        "status": "SUCCEEDED",
        "success": True,
        "hidden_passed": True,
        "gating_green": True,
        "verdict_passed": True,
        "cost_usd": Decimal("0.20"),
        "review_cost_usd": Decimal("0.05"),
        "latency_s": 10.0,
    }
    return ItemResult(id=item, state="done", **{**fields, **values})


def _table(by_arm: dict[str, list[ItemResult]]) -> str:
    return render_comparison(experiment.compared(by_arm))


def test_only_items_every_strategy_finished_are_compared() -> None:
    lost = {"success": False, "status": "FAILED"}
    table = _table(
        {
            "frontier_always": [_done("a"), _done("b"), _done("c", **lost)],
            "cheap_first_escalate": [
                _done("a", escalated=True),
                _done("b", **lost),
                ItemResult(id="c", state="error"),
            ],
        }
    )
    assert "| `frontier_always` | 2/2 | $0.2000 | $0.2000 | 10.0s | 0% | 25% |" in table
    assert (
        "| `cheap_first_escalate` | 1/2 | $0.2000 | $0.4000 | 10.0s | 50% | 25% |"
        in table
    )
    assert "2 itens" in table and "`c`" in table
    assert "coder_self" not in table


def test_the_two_reviewers_are_scored_on_the_same_changes() -> None:
    wrong = {"hidden_passed": False, "success": False}
    table = _table(
        {
            "frontier_always": [
                # Wrong code: the independent reviewer saw it, the coder did not.
                _done("a", **wrong, verdict_passed=False, self_verdict_passed=True),
                # Right code the independent reviewer refused.
                _done("b", verdict_passed=False, self_verdict_passed=True),
                # A red check already decides: refusing here is nobody's mistake.
                _done(
                    "c",
                    gating_green=False,
                    verdict_passed=False,
                    self_verdict_passed=False,
                ),
                # No answer from one of them, so it is a comparison of nothing.
                _done("d", **wrong, self_verdict_passed=None),
            ]
        }
    )
    assert "| `independent` | 3 | 0 | 1 |" in table
    assert "| `coder_self` | 3 | 1 | 0 |" in table


# --------------------------------------------------------------------------------------
# Publishing what was kept
# --------------------------------------------------------------------------------------

_DOC = f"""# Metrics

before

{experiment.PUBLISHED_BEGIN}
OLD
{experiment.PUBLISHED_END}

after
"""


async def _round(
    ctx: runner.Context,
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    success: bool = True,
    items: tuple[str, ...] = ("issue-01", "issue-02"),
    **spec: Any,
) -> None:
    async def scored(item: Item, *_: Any, **__: Any) -> ItemResult:
        return (
            _done(item.id)
            if success
            else _done(item.id, success=False, status="FAILED")
        )

    monkeypatch.setattr(coding, "run_item", scored)
    await experiment.run(
        _spec(name, **{"provider": "anthropic", **spec}),
        _items(*items),
        ctx,
        ctx.session_factory,
        lambda item: lambda: FakeProvider([]),
    )


@aio
async def test_the_rounds_of_an_experiment_are_published_as_one_table(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    doc = tmp_path / "metrics.md"
    doc.write_text(_DOC, encoding="utf-8")
    name = f"twice-{uuid.uuid4().hex[:8]}"
    await _round(ctx, name, monkeypatch)
    await _round(ctx, name, monkeypatch, success=False)

    await experiment.publish(
        ctx.session_factory, name, _items("issue-01", "issue-02"), doc
    )

    text = doc.read_text(encoding="utf-8")
    assert "OLD" not in text and "before" in text and "after" in text
    assert "| `frontier_always` | 2/4 | $0.2000 | $0.4000 |" in text
    assert "| `frontier_always:medium` | 2/4 |" in text
    assert name in text and "2 rodadas" in text and "fake-model" in text
    assert "4 resultados por braço" in text and "ruído" in text


@aio
async def test_what_is_not_a_whole_measurement_is_not_published(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    doc = tmp_path / "metrics.md"
    doc.write_text(_DOC, encoding="utf-8")
    dataset = _items("issue-01", "issue-02")
    tag = uuid.uuid4().hex[:8]

    await _round(ctx, f"fake-{tag}", monkeypatch, provider="fake")
    await _round(ctx, f"part-{tag}", monkeypatch, items=("issue-01",))
    await _round(ctx, f"died-{tag}", monkeypatch)
    async with ctx.session_factory() as s:
        run = await s.scalar(
            select(EvalRun).where(EvalRun.experiment_id == f"died-{tag}").limit(1)
        )
        assert run is not None
        run.finished_at = None
        await s.commit()

    for name, why in (
        (f"fake-{tag}", "rehearsal"),
        (f"part-{tag}", "issue-02"),
        (f"died-{tag}", "did not finish"),
        (f"none-{tag}", "no experiment"),
    ):
        with pytest.raises(SystemExit, match=why):
            await experiment.publish(ctx.session_factory, name, dataset, doc)
    assert doc.read_text(encoding="utf-8") == _DOC


def test_publishing_needs_no_key(
    ctx: runner.Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite runs with an empty ANTHROPIC_API_KEY, so asking for one would be the refusal."""
    monkeypatch.setenv("DATABASE_URL", ctx.test_db_url)
    coding.get_settings.cache_clear()
    with pytest.raises(SystemExit, match="there is no experiment"):
        experiment.main(["never-ran", "--publish"])


def test_the_document_has_the_place_the_tables_go_to() -> None:
    text = coding.DEFAULT_METRICS.read_text(encoding="utf-8")
    assert text.count(experiment.PUBLISHED_BEGIN) == 1
    assert text.count(experiment.PUBLISHED_END) == 1


# --------------------------------------------------------------------------------------
# The command
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["two words"], "experiment name"),
        (["ok", "--arms", "cheapest_ever"], "cheapest_ever"),
        (["ok", "--arms", "frontier_always:lazy"], "frontier_always:lazy"),
        # `high` is what an arm without an effort runs at, so these are the same arm.
        (["ok", "--arms", "frontier_always,frontier_always:high"], "twice"),
        (["ok", "--only", "issue-99"], "issue-99"),
    ],
)
def test_a_bad_command_is_refused_before_anything_is_touched(
    argv: list[str], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def touched() -> None:
        raise AssertionError("the database was touched")

    monkeypatch.setattr(runner, "prepare_database", touched)
    with pytest.raises(SystemExit) as refused:
        experiment.main([*argv, "--provider", "fake"])
    assert message in str(refused.value)
