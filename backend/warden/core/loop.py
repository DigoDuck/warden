"""The agent loop: decide, execute, record, finish.

Every tool call passes the policy engine first. The model proposes, the control plane
decides, and the decision is deterministic, taken without reading model output as
instruction, and recorded with the hash of the policy that produced it.

Week 3 (ADR-022) adds the third branch a decision can take: REQUIRE_APPROVAL no longer
degrades to a refusal, it pauses the task for a human (WAITING_APPROVAL) and resumes it,
approved or rejected, exactly the way a crash resumes one (core/replay.py's pending calls).
"""

import pathlib
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from warden import audit, identity, telemetry
from warden.core import approvals, cancel, events, queue
from warden.core.replay import ApprovalOutcome, ResumeState
from warden.identity import broker
from warden.identity.jwt import KeyPair
from warden.models import Evidence, ModelCall, Task, TaskEvent, User, Verdict
from warden.plan.planner import Planner, plan_message
from warden.policy.engine import Decision, Effect, Policy, PolicyContext, UserRef, combine
from warden.providers.base import (
    AssistantMessage,
    Completion,
    Message,
    ModelProvider,
    ProviderError,
    ToolCall,
    ToolResult,
    ToolResultsMessage,
    ToolSchema,
    UserMessage,
)
from warden.providers.router import Route
from warden.tools import gateway
from warden.tools.registry import ToolError, ToolRegistry
from warden.tools.workspace import normalize_path
from warden.verify.reviewer import Resolution, Reviewer, decide, verdict_row_fields
from warden.verify.runner import LINT_COMMANDS, TYPES_COMMANDS, EvidenceCollector

FINISH_TOOL = "finish"

# ADR-025: minted right before the call it authorises and spent (tools/gateway.py verifies
# it) a moment later in the same coroutine, so its live window only has to cover one tool
# call, never a whole run. Well under identity.jwt.AGENT_TTL_CAP_SECONDS (900s): a cap this
# far below the ceiling is what makes a token that somehow leaked (a bug in redaction, a
# provider logging its own request) worthless within seconds, not minutes.
PER_CALL_TOKEN_TTL_SECONDS = 120

# Built from the commands verification really runs, so the two cannot drift apart (ADR-043).
_CHECKS = "\n".join(f"    {' '.join(argv)}" for argv in (*LINT_COMMANDS, *TYPES_COMMANDS))

SYSTEM_PROMPT = f"""You are a software agent working on a repository through tools.

Read what you need with the tools available, do what the task asks, then call `finish` with a
summary of what you did and found. Call `finish` exactly once, as your last action. Do not
guess at file contents you have not read.

After you finish, the control plane runs the test suite and these commands on the whole
repository. If any of them fails, the task fails, even when the code works:

{_CHECKS}

If you changed files, run them yourself before `finish`, with `run_command` and `run_tests`,
and fix what they report. `ruff format` on the files you changed fixes their formatting.

Some actions are refused by policy. A refusal is final: do not repeat the call or try to get
around the rule. Do the rest of the task, and say in the summary what was refused. A call that
failed for another reason, such as a malformed patch, is not a refusal: correct it and try
again."""


@dataclass(frozen=True)
class Budget:
    """What stops a run that will not stop itself."""

    max_iterations: int = 10
    max_usd: Decimal = Decimal("0.25")
    # Wall clock, not CPU or model time: None means no deadline, same as today. Measured
    # from `task.started_at`, which a resume never resets (queue.claim only COALESCEs it),
    # so a task that crashes and comes back does not get a fresh clock along with it.
    max_seconds: float | None = None


@dataclass
class RunResult:
    status: str
    iterations: int
    cost_usd: Decimal
    summary: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class _Publication:
    """What the publication phase (ADR-028) needs, bundled so `_verify_and_finish` does not
    grow eight parameters. `call` and `result` are what a resume found already on record."""

    registry: ToolRegistry
    policy: Policy
    user: UserRef
    keys: KeyPair
    approval_decisions: dict[str, ApprovalOutcome]
    call: ToolCall | None = None
    result: dict[str, Any] | None = None


def _now() -> datetime:
    """The one clock the loop reads from. A thin wrapper so a test can freeze or fast
    forward time with `monkeypatch.setattr`, instead of a real `asyncio.sleep` making the
    max_seconds tests slow and, on a loaded CI box, flaky in the other direction."""
    return datetime.now(UTC)


def _model_attributes(completion: Completion, cost: Decimal, latency_ms: int) -> dict[str, object]:
    """What a span may say about a model call: who answered, what it used and cost, why it
    stopped. Shared by the agent, the planner and the reviewer so all three report alike. The
    prompt and `raw_content` are not here and cannot be: they are not on the allow-list."""
    return {
        "warden.provider": completion.provider,
        "warden.model": completion.model,
        "warden.stop_reason": completion.stop_reason,
        "warden.tokens_in": completion.usage.input_tokens,
        "warden.tokens_out": completion.usage.output_tokens,
        "warden.cost_usd": cost,
        "warden.latency_ms": latency_ms,
    }


def _answered_by(completion: Completion) -> dict[str, str]:
    """The event fields that say who answered. `provider` is not only for display: replay gives
    it back to the assistant turn, which is what keeps a resumed conversation where it started
    (ADR-011)."""
    who = {"provider": completion.provider, "model": completion.model}
    if completion.fallback is not None:
        who["fallback_from"] = completion.fallback.provider
        who["fallback_reason"] = completion.fallback.reason
    return who


class _RunStopped(Exception):
    """Ends a run early with a specific terminal status.

    Raised from deep inside a checkpoint or a tool execution (`_check_stoppable`,
    `_run_tools`), where returning a sentinel up through every intermediate caller would be
    noisier than raising once and catching it where the run actually ends, in `run_task`.
    Two independent stop conditions share this one shape, cancellation and the max_seconds
    deadline, because both have to win against "keep going" at exactly the same two points:
    before the next model call, and before the next tool.
    """

    # Read by `telemetry.span`: a task parking for approval, or being cancelled, is not an
    # error in its trace, so the spans it passes through must not be marked as one.
    trace_expected = True

    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(f"{status}: {reason}")


PROVIDER_ERROR_REASON_PREFIX = "provider error in the "
INTERNAL_ERROR_REASON_PREFIX = "internal error: "
MAX_REASON_CHARS = 500


def provider_failure_reason(purpose: str, error: ProviderError) -> str:
    """The reason a task ended FAILED because of a provider error (ADR-035 D5). The error text
    is the provider's, so it is untrusted: redacted, then bounded. `audit.append` does not
    redact its details and the reason lands there verbatim, so this is the only gate."""
    text = f"{PROVIDER_ERROR_REASON_PREFIX}{purpose} call: {error}"
    if error.fallback is not None:
        # Both, because the first one is the outage and the last one is only its consequence.
        text += f" (asked after {error.fallback.provider} failed: {error.fallback.reason})"
    return broker.redact(text)[:MAX_REASON_CHARS]


class ModelCallFailed(Exception):
    """Ends a run FAILED after a provider error (ADR-035). Deliberately NOT trace_expected: the
    spans it crosses are marked ERROR, unlike _RunStopped's control flow."""

    def __init__(self, purpose: str, error: ProviderError, cost: Decimal) -> None:
        self.purpose, self.error, self.cost = purpose, error, cost
        self.reason = provider_failure_reason(purpose, error)
        super().__init__(self.reason)


async def _model_call_failed(
    session: AsyncSession,
    task_id: UUID,
    error: ProviderError,
    *,
    purpose: str,
    started: float,
) -> ModelCallFailed:
    """Record a failed model call and return the exception that ends the run FAILED (ADR-035).

    Shared by the three call sites (agent turn, planner, reviewer): one rule, "FAILED at once,
    no retry and no re-queue by the control plane", because the provider's client already
    retried (`ANTHROPIC_MAX_RETRIES`) and a re-queue without a counter could repeat paid calls.

    The order matters. The `model_calls` row comes first (it carries the latency and, when a
    response arrived but was unusable, the tokens that were billed), then the `model.failed`
    event, so the timeline shows the failure like any other step. Neither is committed here:
    every call site checkpoints right before the call, so the session holds nothing but these
    two rows when `run_task`'s `except ModelCallFailed` hands it to `_finish`, which commits
    them together with `task.finished`, the audit entry and the revoked tokens, under the lease
    fence. All or nothing: a crash in between leaves no trace of the failure, and the task is
    simply retried by the resume, which is the pre-ADR-035 behaviour and never worse.
    """
    latency_ms = int((time.monotonic() - started) * 1000)
    row = await events.add_failed_model_call(
        session, task_id, error, purpose=purpose, latency_ms=latency_ms
    )
    await events.append_event(
        session,
        task_id,
        events.MODEL_FAILED,
        {
            "purpose": purpose,
            "provider": error.provider,
            "model": row.model,
            "error_type": error.error_type,
            "status_code": error.status_code,
            "detail": error.detail,
            "latency_ms": latency_ms,
            "cost_usd": str(row.cost_usd),
        },
    )
    return ModelCallFailed(purpose, error, row.cost_usd)


async def _db_clock_offset(session: AsyncSession) -> timedelta:
    """How far the database's clock leads this process's clock, sampled once per `run_task`
    call (not on every `_check_stoppable`, which would mean a query per iteration and per
    tool for no benefit: the skew is a fixed property of the machine for the run's whole
    lifetime, not something that drifts second to second).

    `task.started_at` is always a database timestamp now (`queue.claim`'s own
    `COALESCE(started_at, now())`, or `run_task`'s fallback below for a caller that skips
    the queue), so comparing it against `_now()` (this process's clock) in
    `_check_stoppable` would otherwise inherit whatever skew exists between the two, a few
    seconds in practice on Docker Desktop, where the database's VM clock runs behind the
    host's. Adding this offset to `_now()` converts it into the database's frame first.
    """
    db_now = await session.scalar(select(func.now()))
    assert db_now is not None
    return db_now - _now()


async def _check_stoppable(
    session: AsyncSession, task: Task, budget: Budget, clock_offset: timedelta
) -> None:
    """Cooperative cancellation (briefing §16) and the wall-clock half of the timeout.

    Cancellation is read fresh from the database on every call: the request lands in
    another session entirely (another API request, another worker's heartbeat task), and
    the only way this run finds out is by asking. The deadline needs no such query;
    `task.started_at` was set once and never mutated afterwards, so comparing it against
    `_now()` is pure Python, `clock_offset` and all.
    """
    if await cancel.is_requested(session, task.id):
        raise _RunStopped("CANCELLED", "cancel requested")
    if budget.max_seconds is not None and task.started_at is not None:
        # `_now() + clock_offset` is `_now()` expressed in the database's clock frame, the
        # same one `task.started_at` is in (see `_db_clock_offset`): comparing like with
        # like is what keeps this deadline accurate regardless of any skew between the two.
        elapsed = (_now() + clock_offset - task.started_at).total_seconds()
        if elapsed > budget.max_seconds:
            raise _RunStopped(
                "TIMED_OUT", f"reached max_seconds ({budget.max_seconds}) after {elapsed:.0f}s"
            )


def _refusal_message(decision: Decision) -> str:
    """What the model is told when the control plane denies a call outright.

    Only ever called for a DENY (`_run_tools`'s REQUIRE_APPROVAL branch returns before
    reaching this, ADR-022: that one pauses the task instead of answering the model at
    all). Names the rules that matched, because a refusal the model cannot understand is a
    refusal it retries verbatim, burning iterations and money.
    """
    if decision.unreadable:
        # Nothing was forbidden, so "do not retry" would be wrong: a model that believes it
        # gives up on a patch it only had to write again (ADR-043).
        return (
            f"The call did not run: {decision.reason}. This is not a policy refusal: correct "
            f"the arguments and call again, or use another tool."
        )
    rules = ", ".join(decision.matched_rules) or "none"
    return (
        f"Refused by policy: {decision.reason}. Matched rules: {rules}. "
        f"Do not retry this call; take a different approach."
    )


def _finish_schema() -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "What you did and what you found."}
        },
        "required": ["summary"],
    }


def agent_tools(registry: ToolRegistry) -> list[ToolSchema]:
    """Everything the agent is offered. `finish` is described to the model but never dispatched to
    the registry: section 15 puts its executor in `core`, because it ends the task instead of
    producing a result."""
    return [
        *registry.schemas(),
        ToolSchema(
            name=FINISH_TOOL,
            description="Finish the task and report what you found.",
            input_schema=_finish_schema(),
        ),
    ]


async def _checkpoint(session: AsyncSession, task_id: UUID, holder: str | None) -> None:
    """Commit one durable step (ADR-019).

    Everything flushed since the last checkpoint becomes visible to any other worker, and
    survives a crash, at this instant. `holder` fences it: with one set, the same
    transaction that is about to become durable first re-locks the task row and re-checks
    who holds the lease (`queue.verify_holder`). A worker that lost its lease mid-run gets
    `LeaseLost` instead of a commit, so nothing it wrote after losing the lease reaches the
    database and interleaves with whatever the new owner is writing. `holder=None` (a plain
    `run_task` call with no worker behind it, as demo.py and the loop-level tests make) skips
    the fence and just commits: there is no lease to lose.
    """
    if holder is not None and not await queue.verify_holder(session, task_id, holder):
        await session.rollback()
        raise queue.LeaseLost(f"worker {holder!r} no longer holds the lease for task {task_id}")
    await session.commit()


async def _request_tools(
    session: AsyncSession, task_id: UUID, calls: Sequence[ToolCall], holder: str | None
) -> None:
    """Record every tool call a turn asked for, then checkpoint the whole batch together.

    Emitting all of a turn's `tool.requested` events before any of them runs, in the same
    commit as the `model.called` that produced them, is what makes the paid model call
    durable at the same instant its tool calls are. One event per call as each is decided
    (the pre-ADR-019 shape) opens a window instead: a crash after the first tool has
    executed and before the second's request is even written leaves `core/replay.py` unable
    to tell "never asked for" apart from "asked for but not run yet", and the next model
    call would go out with a `tool_use` block the second tool's absence never answered.
    """
    for call in calls:
        await events.append_event(
            session,
            task_id,
            events.TOOL_REQUESTED,
            {"tool": call.name, "id": call.id, "arguments": call.arguments},
        )
    await _checkpoint(session, task_id, holder)


async def run_task(
    session: AsyncSession,
    task: Task,
    provider: ModelProvider,
    registry: ToolRegistry,
    policy: Policy,
    *,
    keys: KeyPair,
    workspace: pathlib.Path,
    budget: Budget | None = None,
    resume: ResumeState | None = None,
    holder: str | None = None,
    verifier: EvidenceCollector | None = None,
    reviewer: Reviewer | None = None,
    publisher: ToolRegistry | None = None,
    planner: Planner | None = None,
    route: Route | None = None,
) -> RunResult:
    """Run (or resume) a task until it ends.

    `verifier` is the control plane's own check of the finished work (ADR-026). The worker
    and the demo always pass one, bound to the task's sandbox. None skips verification and
    finishes the moment the agent does, which is what the loop-level tests use: they run
    fake tools with no container to verify against.

    `reviewer` (ADR-010) asks an independent model for a verdict once the checks are on record.
    It goes wherever a verifier goes: a verifier without a reviewer is refused, because that
    combination would be a way to reach SUCCEEDED without a verdict.

    `publisher` (ADR-028) is the control plane's own registry, holding the one tool the model
    never sees: `github.open_pr`. After an approving verdict the loop proposes a pull request
    with it. It needs a verifier, because what gets published is the diff that was verified.

    `route` is the model choice already made for this task (ADR-041): recorded here with its
    reason, and asked, when verification fails, whether the strong model gets a turn. The
    provider already carries the chosen model.
    """
    if verifier is not None and reviewer is None:
        raise ValueError(
            "a verifier needs a reviewer: there is no path to SUCCEEDED without a verdict"
        )
    if publisher is not None and verifier is None:
        raise ValueError("a publisher needs a verifier: only a verified diff may be published")
    budget = budget or Budget()
    spent = resume.spent if resume else Decimal("0")
    if resume and resume.paused_seconds and budget.max_seconds is not None:
        # The deadline is measured from `task.started_at`, which spans every pause. Time
        # parked in WAITING_APPROVAL is the reviewer's, not the agent's (ADR-022), so the
        # budget grows by exactly that much instead of the clock learning about pauses.
        budget = replace(budget, max_seconds=budget.max_seconds + resume.paused_seconds)

    # Sampled once, not on every `_check_stoppable` (see its own docstring). Skipped
    # entirely when there is no deadline to check against: a query this run will never use.
    clock_offset = (
        await _db_clock_offset(session) if budget.max_seconds is not None else timedelta(0)
    )

    user = await session.get(User, task.user_id)
    user_ref = UserRef(id=task.user_id, role=user.role if user else "worker")
    publication = (
        _Publication(
            registry=publisher,
            policy=policy,
            user=user_ref,
            keys=keys,
            approval_decisions=resume.approval_decisions if resume else {},
        )
        if publisher is not None
        else None
    )

    escalation_budget = budget if route is not None and route.escalates else None

    tool_schemas = agent_tools(registry)

    task.status = "RUNNING"

    if resume is None:
        messages: list[Message] = [UserMessage(text=task.spec)]
        first_iteration = 1
        if task.started_at is None:
            # `queue.claim()` already stamps this with the database's own clock
            # (`COALESCE(started_at, now())`) before `run_task` ever sees a claimed task.
            # This branch only fires for a caller that skips the queue (demo.py, a
            # loop-level test calling `run_task` directly): it still has to be the
            # database's clock, not `_now()`, so `_check_stoppable` is comparing like with
            # like (the two-clocks bug this fixes).
            task.started_at = await session.scalar(select(func.now()))
        await events.append_event(
            session,
            task.id,
            events.TASK_CREATED,
            {
                "spec": task.spec,
                "policy_hash": policy.policy_hash[:12],
                **({"route": route.model_dump()} if route is not None else {}),
            },
        )
        # Checkpoint (a). Also the point where the row lock this UPDATE just took gets
        # released: without it held open for the rest of the run, `_beat`'s heartbeat on a
        # second connection has a window to get through long before the lease expires.
        await _checkpoint(session, task.id, holder)
    else:
        messages = list(resume.messages)
        first_iteration = resume.next_iteration

    # Tracks which iteration to blame in the report if `_RunStopped` cuts the run short
    # (cancellation, or the max_seconds deadline) before the for-loop below ever assigns its
    # own `iteration`, which happens whenever the interrupted resume block right below is
    # itself what gets stopped.
    current_iteration = first_iteration

    try:
        if planner is not None and _needs_plan(resume):
            planned = await _plan(session, task, planner, holder)
            if planned.message is not None:
                messages.append(planned.message)
            spent += planned.cost

        if resume is not None and resume.verification is not None:
            # The agent already finished before the interruption (ADR-026). Its conversation
            # is over and must not be continued: no model call, no tool, only the checks
            # that were not recorded yet.
            current_iteration = resume.verification.iterations
            return await _verify_and_finish(
                session,
                task,
                resume.verification.iterations,
                spent,
                holder,
                summary=resume.verification.summary,
                verifier=verifier,
                reviewer=reviewer,
                recorded=resume.verification.recorded,
                verdict_recorded=resume.verification.verdict_recorded,
                already_started=True,
                publication=replace(
                    publication,
                    call=resume.verification.publish_call,
                    result=resume.verification.publish_result,
                )
                if publication is not None
                else None,
                escalation_budget=escalation_budget,
            )

        if resume is not None and resume.is_mid_iteration:
            # The interrupted iteration is finished, not restarted: its assistant turn is
            # already in the messages and its tool_use blocks are still unanswered. Running
            # only the calls that never executed is what keeps "no tool runs twice" true.
            #
            # The pending calls are NOT requested again. Their `tool.requested` events are
            # already durable, that is how replay found them, and a second copy is a second
            # execution waiting for the next crash: replay builds "pending" from those
            # events. What this does need is the fence, before anything touches the
            # sandbox: a resumed worker proves it holds the lease first.
            await _checkpoint(session, task.id, holder)
            with telemetry.span("agent.iteration", {"warden.iteration": first_iteration}):
                fresh = await _run_tools(
                    session,
                    task.id,
                    first_iteration,
                    resume.pending_tool_calls,
                    registry,
                    policy,
                    user_ref,
                    workspace,
                    holder,
                    task,
                    budget,
                    keys,
                    clock_offset,
                    # The one pending call (at most: `approvals`' partial unique index allows
                    # only one open question per task) a human has since decided, if any.
                    # Everything else in `resume.pending_tool_calls` is decided normally,
                    # exactly as `_run_tools` would decide a call it had never seen before.
                    approval_decisions=resume.approval_decisions,
                )
            # Results already obtained travel with the new ones: the API wants every
            # tool_use from a turn answered in a single message.
            messages.append(ToolResultsMessage(results=[*resume.partial_results, *fresh]))
            first_iteration += 1
            current_iteration = first_iteration

        for iteration in range(first_iteration, budget.max_iterations + 1):
            current_iteration = iteration
            with telemetry.span("agent.iteration", {"warden.iteration": iteration}):
                # Cooperative cancellation and the wall-clock deadline (briefing §16), both
                # checked here at the top of every iteration and again inside `_run_tools`
                # before every tool: a cancelled or expired run must not start another model
                # call, which is exactly what stopping *here*, before `provider.generate`,
                # guarantees.
                await _check_stoppable(session, task, budget, clock_offset)
                await events.append_event(
                    session, task.id, events.ITERATION_STARTED, {"n": iteration}
                )
                # No transaction is held across a model call. An uncommitted `task_events` row
                # holds a key-share lock on its task through the foreign key, and `claim()`
                # skips locked rows, so a worker hung inside a provider call that never returns
                # would keep its task unclaimable long after the lease expired: the lease would
                # only protect against workers that die, not against ones that hang, which is
                # the likelier failure for a network call. Committing here leaves nothing open
                # while the process waits.
                await _checkpoint(session, task.id, holder)

                # The span holds the billing write too, a few milliseconds next to the call, so the
                # cost it reports is the one the database holds. `latency_ms` is the call alone.
                with telemetry.span(
                    "model.generate", {"warden.iteration": iteration}
                ) as model_span:
                    called = time.monotonic()
                    try:
                        completion = await provider.generate(
                            messages, tools=tool_schemas, system=SYSTEM_PROMPT
                        )
                    except ProviderError as exc:
                        # FAILED at once (ADR-035), recorded by `_model_call_failed`. Raised
                        # inside the span on purpose, so the span is marked ERROR.
                        raise await _model_call_failed(
                            session, task.id, exc, purpose="agent", started=called
                        ) from exc
                    latency_ms = int((time.monotonic() - called) * 1000)
                    cost = await events.record_model_call(
                        session, task.id, completion, latency_ms=latency_ms
                    )
                    model_span.set(_model_attributes(completion, cost, latency_ms))
                spent += cost
                await events.append_event(
                    session,
                    task.id,
                    events.MODEL_CALLED,
                    {
                        **_answered_by(completion),
                        "stop_reason": completion.stop_reason,
                        "tokens_in": completion.usage.input_tokens,
                        "tokens_out": completion.usage.output_tokens,
                        "cost_usd": str(cost),
                        # Verbatim, because ADR-016 says the assistant turn goes back to the
                        # provider exactly as it came. This is the field that makes replay
                        # possible at all, and without it the conversation cannot be rebuilt
                        # after a crash.
                        "raw_content": completion.raw_content,
                    },
                )

                # Checked straight after billing, so an expensive turn cannot be followed by
                # another one. Stopping before the next model call is the whole point. Every
                # branch below that ends the run goes through `_finish`, which is checkpoint
                # (e) and covers this `model.called` too: nothing about ending a run needs its
                # own separate commit.
                if spent > budget.max_usd:
                    return await _finish(
                        session,
                        task,
                        "BUDGET_EXCEEDED",
                        iteration,
                        spent,
                        holder,
                        reason=f"spent {spent} over the {budget.max_usd} ceiling",
                    )

                if completion.stop_reason == "refusal":
                    detail = completion.refusal.explanation if completion.refusal else None
                    return await _finish(
                        session,
                        task,
                        "FAILED",
                        iteration,
                        spent,
                        holder,
                        reason=f"model refused: {detail}",
                    )

                if completion.stop_reason not in ("tool_use", "pause_turn", "end_turn"):
                    # max_tokens, stop_sequence and model_context_window_exceeded all mean the
                    # turn cannot be continued as it is. Failing names which one, rather than
                    # looping.
                    return await _finish(
                        session,
                        task,
                        "FAILED",
                        iteration,
                        spent,
                        holder,
                        reason=f"unusable stop_reason: {completion.stop_reason}",
                    )

                messages.append(
                    AssistantMessage(
                        raw_content=completion.raw_content, provider=completion.provider
                    )
                )

                if completion.stop_reason == "pause_turn":
                    # The model paused mid-turn; resending the history continues it. The turn
                    # was paid for like any other, so it is made durable like any other: left
                    # to ride along with the next checkpoint, a crash during the following
                    # model call would buy this one again.
                    await _checkpoint(session, task.id, holder)
                    continue

                if completion.stop_reason == "end_turn":
                    # The model stopped talking without calling `finish`. The summary is
                    # whatever it said, and the task is done rather than stuck. Verified all the
                    # same: how the agent said it was done does not change what gets checked.
                    return await _verify_and_finish(
                        session,
                        task,
                        iteration,
                        spent,
                        holder,
                        summary=completion.text,
                        verifier=verifier,
                        reviewer=reviewer,
                        publication=publication,
                        escalation_budget=escalation_budget,
                    )

                finish_call = next(
                    (call for call in completion.tool_calls if call.name == FINISH_TOOL), None
                )
                if finish_call is not None:
                    # Handled by core rather than dispatched, so it carries no policy decision,
                    # and deliberately no `tool.requested`/`tool.executed` event either: replay
                    # derives "still pending" as requested-minus-executed, and `finish` is
                    # never registered in the tool registry, so a `tool.requested` for it with
                    # no matching `tool.executed` would make a resumed run try to dispatch a
                    # tool that does not exist. The `tool_calls` row still exists for the audit
                    # trail; only the event-log/replay side treats it as nothing rather than as
                    # pending.
                    await events.record_tool_call(
                        session, task.id, iteration, finish_call, decision="allow"
                    )
                    summary = str(finish_call.arguments.get("summary", "")) or completion.text
                    return await _verify_and_finish(
                        session,
                        task,
                        iteration,
                        spent,
                        holder,
                        summary=summary,
                        verifier=verifier,
                        reviewer=reviewer,
                        publication=publication,
                        escalation_budget=escalation_budget,
                    )

                # Checkpoint (b): every tool.requested for this turn, committed together with
                # the model.called above.
                await _request_tools(session, task.id, completion.tool_calls, holder)
                results = await _run_tools(
                    session,
                    task.id,
                    iteration,
                    completion.tool_calls,
                    registry,
                    policy,
                    user_ref,
                    workspace,
                    holder,
                    task,
                    budget,
                    keys,
                    clock_offset,
                )
                messages.append(ToolResultsMessage(results=results))
    except _RunStopped as stopped:
        if stopped.status == "WAITING_APPROVAL":
            # Not a finish (ADR-022): `_pause_for_approval` already did everything a
            # terminal status would (task row, event, checkpoint), except the two things
            # that make WAITING_APPROVAL not terminal, `task.finished` and `finished_at`.
            # Going through `_finish` here would write both, and worker.py would then have
            # no reason to keep the workspace volume around for the resume that is coming.
            return RunResult(
                status=stopped.status,
                iterations=current_iteration,
                cost_usd=spent,
                reason=stopped.reason,
            )
        return await _finish(
            session, task, stopped.status, current_iteration, spent, holder, reason=stopped.reason
        )
    except ModelCallFailed as failed:
        # A provider error (ADR-035): FAILED at once, through the same terminal path as every
        # other end. Safe to finish here because every call site checkpoints right before its
        # call, so the session holds only the failed `model_calls` row and the `model.failed`
        # event, and `_finish` commits them with `task.finished` under the lease fence. The
        # failed call's own cost joins `spent`: when the response arrived but could not be used
        # it was billed, and the 24 h cap must see it. A planner failure happens before any
        # iteration started, so it reports the iterations before the first one.
        iterations = first_iteration - 1 if failed.purpose == "planner" else current_iteration
        return await _finish(
            session, task, "FAILED", iterations, spent + failed.cost, holder, reason=failed.reason
        )

    return await _finish(
        session,
        task,
        "TIMED_OUT",
        budget.max_iterations,
        spent,
        holder,
        reason=f"reached max_iterations ({budget.max_iterations}) without finishing",
    )


async def _decide(
    call: ToolCall, registry: ToolRegistry, policy: Policy, user: UserRef, task_id: UUID
) -> tuple[Decision, list[str | None]]:
    """`_judge`, inside a `policy.evaluate` span: which tool, what was decided, by which rules,
    and how long the decision took. Never the arguments or the paths (ADR-033)."""
    started = time.perf_counter()
    with telemetry.span("policy.evaluate", {"warden.tool": call.name}) as policy_span:
        decision, paths = await _judge(call, registry, policy, user, task_id)
        policy_span.set(
            {
                "warden.effect": decision.effect.value,
                "warden.rules": ",".join(decision.matched_rules),
                "warden.duration_us": int((time.perf_counter() - started) * 1_000_000),
            }
        )
    return decision, paths


async def _judge(
    call: ToolCall, registry: ToolRegistry, policy: Policy, user: UserRef, task_id: UUID
) -> tuple[Decision, list[str | None]]:
    """Judge one call: find what it would touch, normalise each path, decide, combine.

    Normalising here, once, is why policy and tool judge the same string: the policy rules
    on the normalised string, deterministically and without touching a disk, so the
    decision is reproducible from the event log. The tool resolves each path again inside
    the container when it opens the file, which is the only place a symlink the agent
    created is visible. Neither layer alone covers both cases.

    A call can touch more than one path (`apply_patch` on a diff that renames a file into
    a denied tree is one call, two paths), so this evaluates the policy once per path and
    folds the results with `combine()` rather than picking just one. Finding those paths
    means running `apply_patch`'s inspector, which stages the diff and asks git what it
    would touch *before* this decision exists: a deliberate trade-off, not an oversight.
    The command is fixed and read-only, the container has no network and no capabilities,
    and the alternative, deciding without knowing what a multi-file patch touches, is
    worse: either every apply_patch call gets refused on principle, or the policy ends up
    judging arguments instead of paths.

    Not knowing what a call would touch is itself a reason to refuse it. A patch the
    inspector cannot even parse gets a synthesised deny rather than a guess, and it is
    recorded exactly like any other decision, just with no rule and no path behind it: the
    tool never ran, so there is nothing for `matched_rules` to point at.

    The same goes for a tool this registry does not hold (ADR-028). `touched_paths` answers
    `[None]` for a name it does not know, so without this guard a rule written for the tool
    (`open-pr-needs-human` matches `github.open_pr` by name alone) would match a call the
    registry cannot run, and the task would park for a human to approve nothing. What the agent
    was never given is refused, not escalated.
    """
    if not registry.has(call.name):
        return (
            Decision(
                effect=Effect.DENY,
                matched_rules=[],
                reason=f"unknown tool {call.name!r}: it is not offered to this agent",
                policy_hash=policy.policy_hash,
            ),
            [],
        )
    try:
        raw_paths = await registry.touched_paths(call.name, call.arguments)
    except ToolError as exc:
        return (
            Decision(
                effect=Effect.DENY,
                matched_rules=[],
                reason=f"the paths this call would touch could not be determined: {exc}",
                policy_hash=policy.policy_hash,
                unreadable=True,
            ),
            [],
        )

    # None when a path escapes: no allow rule can match an unset path, so the default deny
    # applies before the container is ever asked to resolve it for real.
    paths = [normalize_path(raw) if isinstance(raw, str) else None for raw in raw_paths]
    if not paths:
        # An inspector that reports no paths at all is not a case any current tool
        # produces, but `combine()` is a pure function that refuses empty input by
        # contract; judging "no path" once is the correct fallback, not a crash.
        paths = [None]

    decisions = [
        policy.evaluate(
            PolicyContext(
                tool=call.name, args=call.arguments, path=path, user=user, task_id=task_id
            )
        )
        for path in paths
    ]
    return combine(decisions), paths


async def _pause_for_approval(
    session: AsyncSession, task: Task, call: ToolCall, decision: Decision, holder: str | None
) -> None:
    """Park the task for a human instead of running or refusing this call (ADR-022).

    Everything a terminal status would checkpoint, minus `task.finished`/`finished_at`:
    those two are what "terminal" means to `worker.py::TERMINAL_STATUSES`, and
    WAITING_APPROVAL is deliberately not one, so the workspace volume survives for the
    resume this is setting up. The lease is released here, not merely left to expire, so a
    worker sitting idle can pick up something else immediately instead of waiting out a
    lease nobody is renewing.

    A cancel can commit after `_run_tools`' last `_check_stoppable` and before this pause
    does. On a RUNNING task it only sets the marker (MARKED: "the loop will stop"), so parking
    the task anyway would strand the marker on a task nothing runs, and make every later
    decision fail `ck_tasks_cancel_requested_only_after_claim` on its way back to QUEUED. So
    the task row is locked first (the same lock every event append takes) and the marker
    read under it: a cancel that committed before is seen here and wins; one that arrives
    after waits on this lock, then finds WAITING_APPROVAL and takes its own immediate path.
    """
    await session.execute(
        text("SELECT 1 FROM tasks WHERE id = :task_id FOR NO KEY UPDATE"), {"task_id": task.id}
    )
    if await cancel.is_requested(session, task.id):
        raise _RunStopped("CANCELLED", "cancel requested before the task could pause")

    approval = await approvals.request_approval(session, task, call, decision)
    await events.append_event(
        session,
        task.id,
        events.APPROVAL_REQUESTED,
        {"approval_id": str(approval.id), "tool": call.name, "id": call.id},
    )
    await audit.append(
        session,
        actor_type="system",
        actor_id="loop",
        action="approval.requested",
        target_type="approval",
        target_id=str(approval.id),
        details={
            "task_id": str(task.id),
            "tool": call.name,
            "matched_rules": decision.matched_rules,
            "reason": decision.reason,
        },
    )
    task.status = "WAITING_APPROVAL"
    task.claimed_by = None
    task.claimed_until = None
    await _checkpoint(session, task.id, holder)


async def _record_policy_decision(
    session: AsyncSession,
    task_id: UUID,
    call: ToolCall,
    decision: Decision,
    judged_paths: list[str | None],
    outcome: ApprovalOutcome | None,
) -> None:
    """`policy.decided` for one call, plus the audit row when it is a deny. Shared by the
    agent's calls (`_run_tools`) and the control plane's own publication (`_publish`), so both
    leave the same trail."""
    await events.append_event(
        session,
        task_id,
        events.POLICY_DECIDED,
        {
            "tool": call.name,
            "id": call.id,
            "effect": decision.effect.value,
            "matched_rules": decision.matched_rules,
            "policy_hash": decision.policy_hash[:12],
            # Every path judged, in the order they were evaluated. One entry for a
            # single-path tool, several for a multi-path one, so a reader of the audit
            # trail does not have to guess which of a patch's files decided the call.
            "paths": judged_paths,
            **({"approval_id": outcome.approval_id} if outcome is not None else {}),
        },
    )
    if decision.effect is Effect.DENY:
        await audit.append(
            session,
            actor_type="system",
            actor_id="loop",
            action="policy.deny",
            target_type="task",
            target_id=str(task_id),
            details={
                "tool": call.name,
                "matched_rules": decision.matched_rules,
                "reason": decision.reason,
            },
        )


async def _record_execution(
    session: AsyncSession,
    task_id: UUID,
    iteration: int,
    call: ToolCall,
    decision: Decision,
    output: str,
    error: str | None,
    duration_ms: int,
) -> None:
    """The `tool_calls` and `policy_decisions` rows and the `tool.executed` event of a call
    that ran (or was refused). The caller checkpoints: row and event commit together, so a
    completed call is never mistaken for one still pending."""
    row = await events.record_tool_call(
        session,
        task_id,
        iteration,
        call,
        decision=decision.effect.value,
        result_summary=output[:500],
        error=error,
        duration_ms=duration_ms,
    )
    await events.record_policy_decision(session, row.id, decision)
    await events.append_event(
        session,
        task_id,
        events.TOOL_EXECUTED,
        {
            "tool": call.name,
            "id": call.id,
            "ok": error is None,
            "effect": decision.effect.value,
            "duration_ms": duration_ms,
            # The full output, not the 500-character summary in `tool_calls`. That one
            # is for a human reading the timeline; this one has to rebuild the exact
            # tool_result the model already saw.
            "output": output,
            "is_error": error is not None,
        },
    )


async def _record_rejection(
    session: AsyncSession,
    task_id: UUID,
    iteration: int,
    call: ToolCall,
    outcome: ApprovalOutcome,
    output: str,
) -> None:
    """A human said no to this call: the rows and the `tool.executed` event that say so, so a
    later resume never finds the call pending again. No policy decision row: rejecting is a
    human decision, not a policy one. The caller checkpoints."""
    await events.record_tool_call(
        session,
        task_id,
        iteration,
        call,
        decision="rejected",
        result_summary=output[:500],
        error=output,
        duration_ms=0,
    )
    await events.append_event(
        session,
        task_id,
        events.TOOL_EXECUTED,
        {
            "tool": call.name,
            "id": call.id,
            "ok": False,
            "effect": "rejected",
            "duration_ms": 0,
            "output": output,
            "is_error": True,
            "approval_id": outcome.approval_id,
        },
    )


async def _run_tools(
    session: AsyncSession,
    task_id: UUID,
    iteration: int,
    calls: Sequence[ToolCall],
    registry: ToolRegistry,
    policy: Policy,
    user: UserRef,
    workspace: pathlib.Path,
    holder: str | None,
    task: Task,
    budget: Budget,
    keys: KeyPair,
    clock_offset: timedelta,
    approval_decisions: dict[str, ApprovalOutcome] | None = None,
) -> list[ToolResult]:
    """Decide on every call, execute the allowed ones, and answer all of them.

    A refused tool still gets a result with `is_error`. Dropping it would leave a `tool_use`
    block unanswered, which the API rejects, and it would hide the refusal from the model.

    `tool.requested` for every call in `calls` is already committed by the caller
    (`_request_tools`) before this runs. From here each call gets its own pair of
    checkpoints: `policy.decided`, checkpoint (c), before anything touches the sandbox, so a
    deny is on record even if the process dies next; then execution; then `tool.executed`
    together with its `tool_calls`/`policy_decisions` rows, checkpoint (d), so a completed
    tool is never mistaken for one still pending.

    `approval_decisions` (ADR-022) is only ever non-empty on a resume: it names the one
    pending call, if any, a human has since approved or rejected (`core/replay.py`). A
    rejected call is answered without ever reaching the policy engine again, its decision
    already made. An approved one still goes through `_decide()`: `matched_rules`,
    `policy_hash` and the rest of the record have to reflect the policy actually in force
    now, not the one in force when the approval was requested, and a fresh DENY still wins
    (an approval never overrides a deny, ADR-003's own ordering). Only ALLOW and an
    unchanged REQUIRE_APPROVAL are satisfied by the approval, the second because that is
    exactly the question it already answered.

    Two more checks bracket each call's execution, both raising `_RunStopped` straight out
    of this function rather than returning a partial result for `run_task` to notice: a call
    already mid-batch here can be the last one `_request_tools` requested, so there is no
    "next call" left for a caller-side check to run before.

    - Before deciding: cancellation and the max_seconds deadline (`_check_stoppable`), so a
      call that has not started yet never does.
    - After executing: cancellation only, in case the call now running is the one a cancel
      arrives *during*. `worker.py`'s cancel watcher kills the sandbox out from under it to
      make that fast, and this is what notices the kill was for a cancellation rather than
      a genuine failure and stops the batch instead of feeding a next tool a dead container.
    """
    approval_decisions = approval_decisions or {}
    results: list[ToolResult] = []
    for call in calls:
        await _check_stoppable(session, task, budget, clock_offset)

        outcome = approval_decisions.get(call.id)

        if outcome is not None and outcome.status == "rejected":
            # A human already answered this one. No policy re-check (nothing to re-check;
            # rejecting is a human decision, not a policy one) and no execution, just the
            # tool_result the turn needs, carrying the reviewer's note so the model can try
            # a different approach. `tool.executed` still has to be written, or a third
            # resume would find this call pending all over again.
            output = f"Rejected by a human reviewer: {outcome.note}"
            await _record_rejection(session, task_id, iteration, call, outcome, output)
            await _checkpoint(session, task_id, holder)
            results.append(ToolResult(tool_call_id=call.id, content=output, is_error=True))
            if await cancel.is_requested(session, task_id):
                raise _RunStopped("CANCELLED", "cancel requested while a tool was running")
            continue

        decision, judged_paths = await _decide(call, registry, policy, user, task_id)

        if (
            outcome is not None
            and outcome.status == "approved"
            and decision.effect is not Effect.DENY
        ):
            decision = decision.model_copy(
                update={
                    "effect": Effect.ALLOW,
                    "reason": f"approved by a human reviewer (approval {outcome.approval_id})",
                }
            )

        await _record_policy_decision(session, task_id, call, decision, judged_paths, outcome)

        # ADR-025: a per-call agent token, minted only for a call that is actually about to
        # run (ALLOW, whether from a fresh decision or from an approval that just overrode
        # one), inside the same short transaction as checkpoint (c) below. `decision.scopes`
        # is empty for a rule that names none (`_allow_all()`-shaped policies, most of the
        # test suite): `tool:<name>` is the fallback, narrow enough to say what the token is
        # for without inventing a scope the policy never granted. tools/gateway.py verifies
        # this exact token, a moment later, before the call is allowed to reach the registry.
        token: str | None = None
        if decision.effect is Effect.ALLOW:
            token = await identity.issue_agent_token(
                session,
                keys,
                task_id=task_id,
                scopes=decision.scopes or [f"tool:{call.name}"],
                ttl_seconds=PER_CALL_TOKEN_TTL_SECONDS,
            )
        await _checkpoint(session, task_id, holder)

        if decision.effect is Effect.REQUIRE_APPROVAL:
            await _pause_for_approval(session, task, call, decision, holder)
            raise _RunStopped("WAITING_APPROVAL", decision.reason)

        started = time.monotonic()
        if decision.effect is Effect.ALLOW:
            assert token is not None
            try:
                output = await gateway.execute(
                    session,
                    keys,
                    registry,
                    call.name,
                    call.arguments,
                    token=token,
                    task_id=task_id,
                    # Fenced, like every other commit in this loop: a worker that lost its
                    # lease must not commit a credential grant either.
                    checkpoint=lambda: _checkpoint(session, task_id, holder),
                )
                error = None
            except ToolError as exc:
                # Bad arguments and tool-level refusals are normal in an agent loop: the
                # model sees the message and corrects itself on the next turn.
                output = str(exc)
                error = str(exc)
            except Exception:
                # Nothing about a normal tool failure reaches here; `ToolError` already
                # caught that. The only thing that kills a sandbox out from under an
                # in-flight call is `worker.py`'s cancel watcher, so confirm that is really
                # what happened before trusting it: anything else raising through this path
                # is a genuine bug and has to surface as one, not get silently relabelled.
                if not await cancel.is_requested(session, task_id):
                    raise
                output = "cancelled: the sandbox was killed to satisfy a cancel request"
                error = output
        else:
            # DENY. The only other Effect, REQUIRE_APPROVAL, returned above.
            output = _refusal_message(decision)
            error = output

        duration_ms = int((time.monotonic() - started) * 1000)
        await _record_execution(
            session, task_id, iteration, call, decision, output, error, duration_ms
        )
        await _checkpoint(session, task_id, holder)

        results.append(ToolResult(tool_call_id=call.id, content=output, is_error=error is not None))

        # Whatever this call's outcome was, clean, refused, errored or force-killed, a
        # cancel that landed while it ran must not let the batch move on to another tool or
        # hand this turn's results back for one more model call.
        if await cancel.is_requested(session, task_id):
            raise _RunStopped("CANCELLED", "cancel requested while a tool was running")
    return results


def _needs_plan(resume: ResumeState | None) -> bool:
    """Plan a fresh run, or a resumed one whose worker died before `plan.recorded` landed.

    Planning only ever happens before the coder's first model call. A resumed run that already
    has an assistant turn (or is past the agent entirely) began without a plan, whether before
    planning existed or with no planner configured, and growing one halfway would put advice
    in the middle of a conversation that was never shaped by it.
    """
    if resume is None:
        return True
    return (
        not resume.plan_recorded
        and resume.verification is None
        and not any(isinstance(message, AssistantMessage) for message in resume.messages)
    )


@dataclass(frozen=True)
class _Planned:
    message: UserMessage | None
    cost: Decimal


async def _plan(
    session: AsyncSession, task: Task, planner: Planner, holder: str | None
) -> _Planned:
    """Ask the planner for advice and record it (ADR-031).

    Same durability shape as the independent review (ADR-010): everything is committed BEFORE
    the call so no transaction is open while the process waits on the network (ADR-019), and
    the `model_calls` row and the `plan.recorded` event commit together AFTER it. A worker that
    dies in between leaves no trace of the call, so the resume asks again and `plan.recorded`
    is written exactly once; once it is on record the resume replays it (`core/replay.py`).

    A malformed plan is recorded and the coder carries on without one: the plan is advice, and
    advice the model garbled is not a reason to fail a task whose checks and reviewer still
    decide the outcome.
    """
    await _checkpoint(session, task.id, holder)

    with telemetry.span("planner.plan") as plan_span:
        asked = time.monotonic()
        try:
            result = await planner.plan(task.spec)
        except ProviderError as exc:
            # Same rule as the agent's call (ADR-035, see `_model_call_failed`): the plan is
            # advice, but a provider error is not about the advice, and the coder's call would
            # go to the same provider seconds later.
            raise await _model_call_failed(
                session, task.id, exc, purpose="planner", started=asked
            ) from exc
        latency_ms = int((time.monotonic() - asked) * 1000)
        call = await events.add_model_call(
            session, task.id, result.completion, purpose="planner", latency_ms=latency_ms
        )
        plan_span.set(_model_attributes(result.completion, call.cost_usd, latency_ms))
    payload: dict[str, Any] = {
        "cost_usd": str(call.cost_usd),
        **_answered_by(result.completion),
    }
    message: UserMessage | None = None
    if result.plan is not None:
        payload["plan"] = result.plan.model_dump()
        message = UserMessage(text=plan_message(payload["plan"]))
    else:
        payload["malformed_reason"] = result.malformed_reason
    await events.append_event(session, task.id, events.PLAN_RECORDED, payload)
    await _checkpoint(session, task.id, holder)
    return _Planned(message, call.cost_usd)


async def _recorded_plan(session: AsyncSession, task_id: UUID) -> dict[str, Any] | None:
    """The plan on record, or None when there is none (no planner, or a malformed answer)."""
    payload = await session.scalar(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.type == events.PLAN_RECORDED)
        .limit(1)
    )
    plan = (payload or {}).get("plan")
    return dict(plan) if plan else None


async def _recorded_evidence(session: AsyncSession, task_id: UUID) -> dict[str, dict[str, Any]]:
    """The evidence on record, by kind. Read back from the database rather than carried in
    memory: after a resume the earlier checks were recorded by a worker that no longer exists."""
    rows = await session.scalars(select(Evidence).where(Evidence.task_id == task_id))
    return {row.kind: dict(row.payload) for row in rows}


async def _escalate(
    session: AsyncSession, task: Task, budget: Budget, spent: Decimal
) -> str | None:
    """Queue the strong model's attempt at a task whose cheaper attempt failed verification, and
    return its id. None when the money is gone.

    A new task and not a second round of this one: it starts from a clean workspace, and the
    event log, the evidence and the verdict of each attempt stay their own, which is what replay
    and their unique constraints already assume. Nothing is committed here. It rides in the
    commit that ends this task (`_finish`), so a worker that dies or loses the lease in between
    leaves neither an orphan attempt nor a finished task that forgot to queue it.

    Only the money is carried over: both attempts together stay under the ceiling one task has.
    Iterations and the deadline describe how a single attempt runs, so they start over.
    """
    left = budget.max_usd - spent
    if left <= 0:
        return None
    attempt = await queue.enqueue(
        session,
        user_id=task.user_id,
        spec=task.spec,
        idempotency_key=str(uuid4()),
        target_repo=task.target_repo,
        budget={**task.budget, "max_usd": str(left)},
        routing_strategy=task.routing_strategy,
        experiment_id=task.experiment_id,
        escalated_from=task.id,
    )
    await audit.append(
        session,
        actor_type="system",
        actor_id="loop",
        action="task.escalated",
        target_type="task",
        target_id=str(task.id),
        details={"to": str(attempt.id), "budget_usd": str(left)},
    )
    return str(attempt.id)


async def _verify_and_finish(
    session: AsyncSession,
    task: Task,
    iterations: int,
    spent: Decimal,
    holder: str | None,
    *,
    summary: str | None,
    verifier: EvidenceCollector | None,
    reviewer: Reviewer | None,
    recorded: frozenset[str] = frozenset(),
    verdict_recorded: bool = False,
    already_started: bool = False,
    publication: _Publication | None = None,
    escalation_budget: Budget | None = None,
) -> RunResult:
    """RUNNING -> VERIFYING -> SUCCEEDED | FAILED (briefing §16, ADR-026, ADR-010).

    The agent's `finish` is a claim, not a result. Before the task ends, the control plane
    runs its own fixed checks and records each one as `evidence`, then asks an independent
    reviewer for a verdict that never sees the agent's summary. The final status is
    `verify.reviewer.decide`'s: SUCCEEDED only if the verdict is well formed and approving AND
    every gating check passed. The status is decided in that one place, here only applied.

    Durability has the same shape as the agent loop's. `verify.started` is committed first,
    carrying the summary and iteration count, so a worker that dies from here on resumes
    straight into verification and never pays for another agent call (`core/replay.py`).
    Then one checkpoint per check: its `evidence` row and its `verify.recorded` event commit
    together, so a check is either on record or not run yet, never half of each. The
    `UNIQUE(task_id, kind)` constraint makes "never recorded twice" the database's promise,
    not only this loop's.

    The review call follows the same rule as the agent's model call: everything is committed
    BEFORE it, so no transaction is open while the process waits on the network (ADR-019). The
    verdict row, its `model_calls` row and the `verify.verdict` event commit together AFTER
    it. A worker that dies between the two leaves no trace of the call, so the resume makes it
    again: the lost call is paid for twice, and recording it once is what the database
    enforces (`UNIQUE(task_id, verifier)`). Once the verdict is on record the resume skips the
    call entirely and goes straight to the final status.

    Only cancellation stops verification, not the max_seconds deadline or max_usd: those are
    the agent's budget, and a task whose agent finished at 299 of 300 seconds must not be
    marked TIMED_OUT because the control plane's own checks and review took time. Each check
    carries its own fixed `kill_after` instead, so none of them can hang the task. The
    reviewer's cost is recorded and counted in the task's cost, just never enforced.

    When the verdict approves and a `publication` is given, the control plane then proposes the
    verified diff as a pull request before the task ends (`_publish`, ADR-028).
    """
    if verifier is None:
        return await _finish(session, task, "SUCCEEDED", iterations, spent, holder, summary=summary)
    assert reviewer is not None  # run_task refuses a verifier without one

    task.status = "VERIFYING"
    if not already_started:
        await events.append_event(
            session,
            task.id,
            events.VERIFY_STARTED,
            {"summary": summary, "iterations": iterations},
        )
    await _checkpoint(session, task.id, holder)

    for kind in verifier.kinds:
        if kind in recorded:
            continue
        if await cancel.is_requested(session, task.id):
            raise _RunStopped("CANCELLED", "cancel requested during verification")

        with telemetry.span("verify.run", {"warden.kind": kind}) as check_span:
            payload = await verifier.check(kind)
            check_span.set({"warden.status": payload.get("status")})

        # Same reasoning as the check after every tool in `_run_tools`: `worker.py`'s cancel
        # watcher kills the container out from under a running check, and the collector
        # reports that as an ordinary "error". Recording it would put evidence of a kill on
        # file as if it were evidence about the work.
        if await cancel.is_requested(session, task.id):
            raise _RunStopped("CANCELLED", "cancel requested during verification")

        await events.record_evidence(session, task.id, kind, payload)
        await events.append_event(
            session,
            task.id,
            events.VERIFY_RECORDED,
            {"kind": kind, "status": payload.get("status")},
        )
        await _checkpoint(session, task.id, holder)

    if not verdict_recorded:
        if await cancel.is_requested(session, task.id):
            raise _RunStopped("CANCELLED", "cancel requested during verification")

        # The reviewer is given the evidence as the database holds it, plus the spec. The
        # summary is a local variable of this function and is deliberately not passed: the
        # `Reviewer` protocol has no parameter that could carry it.
        evidence = await _recorded_evidence(session, task.id)
        # Commit first (ADR-019): the read above began a transaction, and none may be open
        # while the reviewer waits on a model.
        await _checkpoint(session, task.id, holder)

        with telemetry.span("review") as review_span:
            asked = time.monotonic()
            try:
                review = await reviewer.review(task.spec, evidence)
            except ProviderError as exc:
                # No verdict row and no `verify.verdict`: a verdict says what a reviewer
                # concluded and none did. FAILED is the safe default ADR-010 asks for (see
                # `_model_call_failed`).
                raise await _model_call_failed(
                    session, task.id, exc, purpose="reviewer", started=asked
                ) from exc
            latency_ms = int((time.monotonic() - asked) * 1000)
            call = await events.add_model_call(
                session, task.id, review.completion, purpose="reviewer", latency_ms=latency_ms
            )
            fields = verdict_row_fields(review)
            review_span.set(
                {
                    **_model_attributes(review.completion, call.cost_usd, latency_ms),
                    "warden.passed": fields["passed"],
                }
            )
        await events.record_verdict(session, task.id, model_call_id=call.id, **fields)
        await events.append_event(
            session,
            task.id,
            events.VERIFY_VERDICT,
            {
                "passed": fields["passed"],
                "malformed": review.malformed_reason is not None,
                "cost_usd": str(call.cost_usd),
                **_answered_by(review.completion),
            },
        )
        spent += call.cost_usd
        await _checkpoint(session, task.id, holder)

    verdict = await session.scalar(
        select(Verdict).where(Verdict.task_id == task.id, Verdict.verifier == "independent")
    )
    assert verdict is not None
    evidence = await _recorded_evidence(session, task.id)
    resolution = decide(verdict.passed, verdict.malformed_reason, evidence)
    escalated_to: str | None = None
    # Here and nowhere else: a provider that is down, a cancellation or a rejected pull request
    # say nothing about whether the cheaper model could do the work.
    if resolution.status != "SUCCEEDED" and escalation_budget is not None:
        escalated_to = await _escalate(session, task, escalation_budget, spent)
        if escalated_to is None:
            resolution = replace(
                resolution, reason=f"{resolution.reason}; not escalated: the budget is spent"
            )
    if resolution.status == "SUCCEEDED" and publication is not None:
        assert verifier is not None  # run_task refuses a publisher without one
        with telemetry.span("publish"):
            resolution = await _publish(
                session,
                task,
                publication,
                verifier=verifier,
                evidence=evidence,
                verdict=verdict,
                summary=summary,
                spent=spent,
                iterations=iterations,
                holder=holder,
            )
    return await _finish(
        session,
        task,
        resolution.status,
        iterations,
        spent,
        holder,
        summary=summary,
        reason=resolution.reason,
        escalated_to=escalated_to,
    )


# ---------------------------------------------------------------------------------------
# The publication phase (ADR-028)
# ---------------------------------------------------------------------------------------


def _publish_title(spec: str) -> str:
    """First non-blank line of the spec, the way a commit subject is the first line."""
    lines = [line.strip() for line in spec.splitlines() if line.strip()]
    return (lines[0] if lines else "Warden changes")[:100]


def _publish_slug(title: str) -> str:
    """`OpenPrArgs.branch_slug` is `^[a-z0-9][a-z0-9-]{0,40}$`: lowercase, hyphenated, 41 at
    most, and it must not end up empty or starting with a hyphen after the cut."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:41].strip("-")
    return slug or "changes"


def _publish_report(
    evidence: Mapping[str, Mapping[str, Any]],
    verdict: Verdict,
    summary: str | None,
    spent: Decimal,
    plan: Mapping[str, Any] | None = None,
) -> str:
    """The body a human reads in the pull request: what the control plane measured, what the
    independent reviewer said, what it cost, and, last and labelled, what the agent claims.
    `tools/github.py::_pr_report` puts the task id and the file list in front of it."""
    diff = evidence.get("diff", {})
    rows = [
        f"| diff | {diff.get('files_changed', 0)} file(s), "
        f"+{diff.get('additions', 0)} -{diff.get('deletions', 0)} |"
    ]
    rows += [
        f"| {kind} | {evidence.get(kind, {}).get('status', 'missing')} |"
        for kind in ("lint", "types", "tests")
    ]
    findings = "".join(f"\n- {finding}" for finding in verdict.findings)
    claimed = "\n".join(f"> {line}" for line in (summary or "(none)").strip().splitlines())
    return (
        "**Verification** (run by the control plane, not by the agent)\n\n"
        "| Check | Result |\n|---|---|\n" + "\n".join(rows) + "\n\n"
        f"**Independent verdict:** approved{findings}\n\n"
        f"**Cost:** ${spent}\n\n"
        # Both model-written sections come after what the control plane measured, and each
        # says who wrote it: the plan is what the planner intended, the summary what the
        # coder claims.
        + (f"{_plan_report(plan)}\n\n" if plan else "")
        + f"**Agent summary** (generated by the agent, not verified):\n\n{claimed}"
    )


def _plan_report(plan: Mapping[str, Any]) -> str:
    """The planner's advice as a pull request section, labelled as generated (ADR-031)."""
    parts = ["**Plan** (generated by the planner, not verified):"]
    for title, key in (
        ("Steps", "steps"),
        ("Likely files", "likely_files"),
        ("Risks", "risks"),
        ("Tests to add", "tests_to_add"),
    ):
        if items := plan.get(key):
            parts.append(f"*{title}:*\n" + "\n".join(f"- {item}" for item in items))
    return "\n\n".join(parts)


def _file_signature(diff: Mapping[str, Any]) -> list[tuple[Any, Any, Any]]:
    """What identifies a diff for the tamper check: each file's path, kind of change and
    final-content digest, in the diff's own (sorted) order."""
    return [(f["path"], f["change"], f.get("sha256")) for f in diff.get("files", [])]


def _publication_outcome(result: Mapping[str, Any]) -> Resolution:
    """The task's end, derived from the publish call's recorded `tool.executed`. One mapping
    for both the live run and a resume that finds the call already finished: a worker that
    died between writing the result and writing `task.finished` ends the task the same way."""
    output = str(result.get("output", ""))
    if result.get("effect") == "rejected":
        return Resolution("CANCELLED", output)
    if result.get("is_error"):
        return Resolution("FAILED", output)
    return Resolution("SUCCEEDED", None)


async def _publish(
    session: AsyncSession,
    task: Task,
    publication: _Publication,
    *,
    verifier: EvidenceCollector,
    evidence: Mapping[str, Mapping[str, Any]],
    verdict: Verdict,
    summary: str | None,
    spent: Decimal,
    iterations: int,
    holder: str | None,
) -> Resolution:
    """After an approving verdict, propose the verified diff as a pull request (ADR-028).

    The model never asks for this: the agent's registry has no `github.open_pr`. The control
    plane builds the call itself, from the diff evidence and the verdict, and judges it like
    any other call: the real policy by path, then a human (`open-pr-needs-human`). This reuses
    the pieces `_run_tools` is made of, not `_run_tools`, because two things it does are wrong
    here: it enforces `max_seconds` (the agent's budget, not the publication's, the same
    reasoning as ADR-026) and it answers a rejection to a model, when there is no agent turn
    left to read it. A rejection here ends the task CANCELLED instead.

    Returns the task's final resolution. Raises `_RunStopped("WAITING_APPROVAL")` to park the
    task for a human, like an agent call does (`run_task` handles it the same way).
    """
    call = publication.call
    if call is None:
        diff = evidence.get("diff", {})
        files = diff.get("files", [])
        if diff.get("status") != "ok":
            return await _skip_publication(session, task.id, "the diff evidence is unavailable")
        if not files:
            return Resolution("SUCCEEDED", None)  # nothing changed, nothing to publish
        # ponytail: `github.open_pr` creates UTF-8 blobs only. A deletion would need a tree
        # entry with `sha: null`, and a binary file a base64 blob; until that exists a change
        # it cannot carry in full is not published in part (a partial PR is a wrong PR).
        unsupported = [f["path"] for f in files if f["change"] == "removed" or f["binary"]]
        if unsupported:
            return await _skip_publication(
                session,
                task.id,
                "open_pr cannot publish removed or binary files: " + ", ".join(unsupported),
            )

        title = _publish_title(task.spec)
        call = ToolCall(
            # Deterministic, not random: it is the key of `uq_approvals_task_tool_call` and
            # of the resume, so the same task always asks the same question under one id.
            id=f"publish-{task.id}",
            name="github.open_pr",
            arguments={
                "title": title,
                "branch_slug": _publish_slug(title),
                "paths": [f["path"] for f in files],
                "body": _publish_report(
                    evidence, verdict, summary, spent, await _recorded_plan(session, task.id)
                ),
            },
        )
        # Committed before it is decided: a resume replays this event (`core/replay.py`) and
        # reuses these exact arguments, so the question a human was asked never changes under
        # them, whatever the spend or the clock did in between.
        await events.append_event(
            session,
            task.id,
            events.PUBLISH_REQUESTED,
            {"id": call.id, "tool": call.name, "arguments": call.arguments},
        )
        await _checkpoint(session, task.id, holder)

    if publication.result is not None:
        return _publication_outcome(publication.result)

    # Cancel is the only stop that applies here, checked before deciding and again before
    # executing; `max_seconds` and `max_usd` are the agent's (ADR-026).
    if await cancel.is_requested(session, task.id):
        raise _RunStopped("CANCELLED", "cancel requested before the publication was decided")

    outcome = publication.approval_decisions.get(call.id)
    if outcome is not None and outcome.status == "rejected":
        output = f"publication rejected by a human reviewer: {outcome.note}"
        await _record_rejection(session, task.id, iterations, call, outcome, output)
        await _checkpoint(session, task.id, holder)
        return Resolution("CANCELLED", output)

    decision, judged_paths = await _decide(
        call, publication.registry, publication.policy, publication.user, task.id
    )
    if outcome is not None and outcome.status == "approved" and decision.effect is not Effect.DENY:
        # Same rule as an agent call: an approval satisfies ALLOW and an unchanged
        # REQUIRE_APPROVAL, never a DENY the policy added since.
        decision = decision.model_copy(
            update={
                "effect": Effect.ALLOW,
                "reason": f"approved by a human reviewer (approval {outcome.approval_id})",
            }
        )
    await _record_policy_decision(session, task.id, call, decision, judged_paths, outcome)

    if decision.effect is Effect.DENY:
        output = (
            f"the policy refused to publish the verified change: {decision.reason} "
            f"(matched rules: {', '.join(decision.matched_rules) or 'none'})"
        )
        await _record_execution(session, task.id, iterations, call, decision, output, output, 0)
        await _checkpoint(session, task.id, holder)
        return Resolution("FAILED", output)

    if decision.effect is Effect.REQUIRE_APPROVAL:
        await _checkpoint(session, task.id, holder)
        await _pause_for_approval(session, task, call, decision, holder)
        raise _RunStopped("WAITING_APPROVAL", decision.reason)

    # ALLOW, by policy or by a human. Before anything is sent, prove the workspace still holds
    # what was verified: the volume survives the pause, and `pytest` ran the agent's code after
    # the diff was taken, so a test could have rewritten a file since. Exporting again is the
    # same read the verifier does (no code runs in the container), and the digests make "the
    # same files" a comparison instead of a hope. Nothing executes in the container between
    # this and `open_pr` reading the files.
    current = await verifier.check("diff")
    if await cancel.is_requested(session, task.id):
        # A cancel kills the container mid-export and the collector reports that as an error:
        # a kill, not a tampering.
        raise _RunStopped("CANCELLED", "cancel requested before the publication ran")
    if current.get("status") != "ok" or _file_signature(current) != _file_signature(
        evidence.get("diff", {})
    ):
        output = (
            "the workspace changed after verification: refusing to publish what was not verified"
        )
        await audit.append(
            session,
            actor_type="system",
            actor_id="loop",
            action="publish.workspace_changed",
            target_type="task",
            target_id=str(task.id),
            details={"tool": call.name, "reason": output},
        )
        await _checkpoint(session, task.id, holder)
        return Resolution("FAILED", output)

    # Same mint-and-spend shape as an agent call (ADR-025): a token scoped by the decision,
    # live for one call, spent at the gateway a moment later.
    token = await identity.issue_agent_token(
        session,
        publication.keys,
        task_id=task.id,
        scopes=decision.scopes or [f"tool:{call.name}"],
        ttl_seconds=PER_CALL_TOKEN_TTL_SECONDS,
    )
    await _checkpoint(session, task.id, holder)

    started = time.monotonic()
    error: str | None = None
    try:
        output = await gateway.execute(
            session,
            publication.keys,
            publication.registry,
            call.name,
            call.arguments,
            token=token,
            task_id=task.id,
            checkpoint=lambda: _checkpoint(session, task.id, holder),
        )
    except ToolError as exc:
        # GitHub refused or was unreachable. No retry: backoff is week 8's. The task fails
        # with the message, and a replay of the same call is safe anyway (idempotent branch).
        output = error = str(exc)
    except Exception:
        # Only a cancel kills the sandbox under a running call; anything else is a bug.
        if not await cancel.is_requested(session, task.id):
            raise
        raise _RunStopped("CANCELLED", "cancel requested while the pull request was opened")  # noqa: B904

    await _record_execution(
        session,
        task.id,
        iterations,
        call,
        decision,
        output,
        error,
        int((time.monotonic() - started) * 1000),
    )
    await _checkpoint(session, task.id, holder)
    return Resolution("FAILED", error) if error is not None else Resolution("SUCCEEDED", None)


async def _skip_publication(session: AsyncSession, task_id: UUID, why: str) -> Resolution:
    """The verified work is fine, there is just no pull request to open for it. Appended, not
    checkpointed: `_finish` commits it in the same transaction as `task.finished`, so a crash
    leaves both or neither and a resume simply decides again."""
    await events.append_event(session, task_id, events.PUBLISH_SKIPPED, {"reason": why})
    return Resolution("SUCCEEDED", f"no pull request: {why}")


async def _finish(
    session: AsyncSession,
    task: Task,
    status: str,
    iterations: int,
    spent: Decimal,
    holder: str | None,
    *,
    summary: str | None = None,
    reason: str | None = None,
    escalated_to: str | None = None,
) -> RunResult:
    task.status = status
    task.spent = {"usd": str(spent)}
    # Database clock, not `_now()` (the two-clocks bug): see `_db_clock_offset`'s docstring.
    task.finished_at = await session.scalar(select(func.now()))
    # ADR-025: every token this task ever minted stops working the instant the run ends,
    # whatever it ends with. A revoked token cannot be replayed against the gateway even if
    # something outside the run's own transaction (a slow retry, a bug) still holds it.
    await identity.revoke_all_for_task(session, task.id)
    await events.append_event(
        session,
        task.id,
        events.TASK_FINISHED,
        {
            "status": status,
            "iterations": iterations,
            "cost_usd": str(spent),
            "reason": reason,
            **({"escalated_to": escalated_to} if escalated_to is not None else {}),
        },
    )
    await audit.append(
        session,
        actor_type="system",
        actor_id="loop",
        action="task.finished",
        target_type="task",
        target_id=str(task.id),
        details={"status": status, "reason": reason},
    )
    # Checkpoint (e).
    await _checkpoint(session, task.id, holder)
    return RunResult(
        status=status, iterations=iterations, cost_usd=spent, summary=summary, reason=reason
    )


async def fail_after_internal_error(
    session: AsyncSession, task_id: UUID, holder: str, *, reason: str
) -> RunResult | None:
    """Close a task whose run raised something the loop does not handle (ADR-035).

    The caller is the worker's last-resort guard, and it has no `run_task` state left (that
    frame is gone), so everything is read back from what was committed: the task row, the
    cost of its `model_calls`, and the highest iteration it started. Only a task that is still
    RUNNING or VERIFYING is closed. A terminal task is already decided, and a task parked in
    WAITING_APPROVAL belongs to a human; either way this returns None and touches nothing.

    It never swallows anything. `_finish` fences its commit with the lease, so a worker that
    lost the task gets `queue.LeaseLost`, and a database that is down raises its own error.
    Both reach the caller, which is what lets the worker die instead of reclaiming the task
    after the lease and repeating a call that was already paid for.
    """
    # populate_existing: a stale identity-map copy must not hide a status that changed.
    task = await session.get(Task, task_id, populate_existing=True)
    if task is None or task.status not in ("RUNNING", "VERIFYING"):
        return None
    spent = await session.scalar(
        select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(ModelCall.task_id == task_id)
    )
    # The highest `n`, not a count: a resume after a hard death re-appends iteration.started
    # with the same n, so counting the events would report one iteration more than the loop did.
    iterations = await session.scalar(
        select(func.max(TaskEvent.payload["n"].as_integer())).where(
            TaskEvent.task_id == task_id, TaskEvent.type == events.ITERATION_STARTED
        )
    )
    return await _finish(
        session,
        task,
        "FAILED",
        int(iterations or 0),
        Decimal(spent or 0),
        holder,
        reason=reason,
    )
