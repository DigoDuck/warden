"""Everything the loop writes down about a task.

Briefing section 12: the task is an event log. `tasks` holds the current snapshot,
`task_events` holds what happened, in order, append-only. Week 2 rebuilds the conversation
from these rows to resume after a crash, which is why the ordering guarantee lives in the
database rather than in this module.
"""

import hashlib
import json
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from warden.identity import broker
from warden.models import Evidence, ModelCall, PolicyDecision, TaskEvent, ToolCall, Verdict
from warden.policy.engine import Decision
from warden.providers.base import Completion, Fallback, ProviderError
from warden.providers.base import ToolCall as ProviderToolCall
from warden.providers.pricing import billed_model, cost_usd

# The week 1 subset of the event types in briefing section 13. Policy, approval and
# checkpoint events arrive with the modules that emit them.
TASK_CREATED = "task.created"
ITERATION_STARTED = "iteration.started"
MODEL_CALLED = "model.called"
TOOL_REQUESTED = "tool.requested"
POLICY_DECIDED = "policy.decided"
TOOL_EXECUTED = "tool.executed"
TASK_FINISHED = "task.finished"
CANCEL_REQUESTED = "cancel.requested"
# Week 3 (ADR-022): a REQUIRE_APPROVAL decision pauses the task instead of refusing the
# call, and the decision it is waiting on is recorded as its own event so replay can rebuild
# the outcome without querying the `approvals` table (this module stays pure, see
# core/replay.py's own docstring).
APPROVAL_REQUESTED = "approval.requested"
APPROVAL_GRANTED = "approval.granted"
APPROVAL_REJECTED = "approval.rejected"
# ADR-026: the control plane's own checks after the agent finishes. `verify.started` carries
# the agent's summary and iteration count, because a worker that resumes in the middle of
# verification has to finish the task with them and never calls the model again to get them.
# One `verify.recorded` per check, committed with its `evidence` row, so replay knows which
# checks are already done.
VERIFY_STARTED = "verify.started"
VERIFY_RECORDED = "verify.recorded"
# ADR-010: the independent reviewer's verdict, committed together with its `verdicts` and
# `model_calls` rows. Replay reads it to know the (paid) review call must not be made again.
VERIFY_VERDICT = "verify.verdict"
# ADR-028: the control plane's own publication phase after the verdict. `publish.requested` is
# the pull request the control plane (not the model) proposes, committed before it is decided;
# it is its own event type, never `tool.requested`, because replay builds the agent's pending
# calls from that one. `publish.skipped` records why a verified change was not published.
PUBLISH_REQUESTED = "publish.requested"
PUBLISH_SKIPPED = "publish.skipped"
# ADR-031: the planner's advice, recorded before the coder's first iteration. Carries either the
# validated `plan` or a `malformed_reason`, plus the call's `cost_usd`, which replay adds back
# to the task's spend. Committed together with the planner's `model_calls` row.
PLAN_RECORDED = "plan.recorded"
# ADR-035: a model call that failed (a ProviderError after the provider client's own retries).
# Committed with its `model_calls` row and `task.finished` by the loop's terminal checkpoint.
MODEL_FAILED = "model.failed"

_SENSITIVE_KEY_PARTS = ("token", "key", "secret", "password", "credential", "authorization")
_MAX_ARG_CHARS = 2_000


def redact_args(arguments: dict[str, Any]) -> dict[str, Any]:
    """Make tool arguments safe to store and to ship to telemetry.

    The column is called `args_safe`, so writing raw arguments into it would be a quiet lie.
    Two complementary rules: a key with a sensitive NAME is masked outright, and every other
    value is scanned by SHAPE (`broker.redact`, which knows configured secrets and credential
    patterns), nested values included, then bounded. The scan comes before the cut: truncating
    first could split a token in half and hide it from the pattern.
    """
    safe: dict[str, Any] = {}
    for key, value in arguments.items():
        if any(part in key.lower() for part in _SENSITIVE_KEY_PARTS):
            safe[key] = "[redacted]"
            continue
        value = _redact_value(value)
        if isinstance(value, str) and len(value) > _MAX_ARG_CHARS:
            value = value[:_MAX_ARG_CHARS] + f"[truncated: {len(value)} chars]"
        safe[key] = value
    return safe


def args_hash(arguments: dict[str, Any]) -> str:
    """Identify a call by its arguments without carrying them.

    The hash of the REDACTED arguments, the one stored in `tool_calls.args_hash`: enough to tell
    two calls apart (the "no tool ran twice" assertion in the resume tests) without keeping a
    second copy of the arguments around. Spans carry it too, which is why it has one definition.
    """
    return hashlib.sha256(
        json.dumps(redact_args(arguments), sort_keys=True, default=str).encode()
    ).hexdigest()


def _redact_value(value: Any) -> Any:
    """Walk a JSON-shaped value (what a `task_events.payload`/tool output always is) and run
    every string leaf through `broker.redact()`, whatever shape it is nested in: a bare
    string (`tool.executed`'s `output`), a list of strings (`policy.decided`'s `paths`), or a
    dict (`tool.requested`'s `arguments`, already covered by `redact_args` for the *key*-based
    case, but a value can also just happen to contain a secret verbatim, which is what this
    catches). `redact_args`'s key-name rule and this value-scan are complementary, not
    redundant: a `github_token` argument is masked outright by the first before this ever
    runs, while a tool whose *output* echoes a token back under an innocuous key name
    (`{"body": "used <token>"}`) is only caught by this one.
    """
    if isinstance(value, str):
        return broker.redact(value)
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


async def append_event(
    session: AsyncSession, task_id: UUID, event_type: str, payload: dict[str, Any] | None = None
) -> TaskEvent:
    """Append one event, allocating the next `seq` for this task.

    `seq` is max(seq)+1, allocated under a lock on the task's row. The lock is what makes
    that safe with more than one writer per task, which ADR-021 introduced: a cancel request
    appends `cancel.requested` from its own session while the worker is mid-run. Unlocked,
    both read the same max from their snapshots and pick the same `seq`; the second then
    waits on the unique index for the first's transaction, and when the first is a worker
    about to fence its checkpoint (`queue.verify_holder`'s `FOR UPDATE`, which waits on the
    cancel's row lock), Postgres breaks the cycle by killing one of them as a deadlock.
    Taking the row lock *first* orders every writer on the same lock before anyone touches
    the index, and the max below is read by a fresh statement after the wait, so it sees
    whatever the previous holder committed. `NO KEY UPDATE` rather than `UPDATE`: enough to
    serialise writers, while still letting other tables' foreign-key checks through.
    """
    await session.execute(
        text("SELECT 1 FROM tasks WHERE id = :task_id FOR NO KEY UPDATE"), {"task_id": task_id}
    )
    highest = await session.scalar(
        select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task_id)
    )
    event = TaskEvent(
        task_id=task_id,
        seq=(highest or 0) + 1,
        type=event_type,
        # The event log's one choke point for a secret in tool output (ADR-025, deliverable
        # 4): whatever wrote this payload, nothing reaches the database before this.
        payload=_redact_value(payload or {}),
    )
    session.add(event)
    await session.flush()
    return event


async def read_events(session: AsyncSession, task_id: UUID) -> list[TaskEvent]:
    result = await session.scalars(
        select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq)
    )
    return list(result)


async def add_model_call(
    session: AsyncSession,
    task_id: UUID,
    completion: Completion,
    *,
    purpose: str = "agent",
    latency_ms: int,
) -> ModelCall:
    """Persist one model call. Cost is computed here, next to the tokens that produced it,
    so the number in the database and the number the loop bills are the same number.

    A call answered by the fallback (ADR-011) is two calls, and each gets its row and its own
    latency. The first one's cost is not in the returned row and does not have to be: a call only
    falls back when no response arrived, and that is recorded as costing 0."""
    fallback = await _add_skipped_call(session, task_id, completion.fallback, purpose=purpose)
    row = ModelCall(
        task_id=task_id,
        provider=completion.provider,
        model=completion.model,
        purpose=purpose,
        tokens_in=completion.usage.input_tokens,
        tokens_out=completion.usage.output_tokens,
        cost_usd=cost_usd(
            billed_model(completion.model, completion.requested_model), completion.usage
        ),
        latency_ms=latency_ms - (fallback.latency_ms if fallback else 0),
        retries=completion.retries,
        fallback_from=fallback.provider if fallback else None,
        error=completion.refusal.explanation if completion.refusal else None,
    )
    session.add(row)
    await session.flush()
    return row


async def _add_skipped_call(
    session: AsyncSession, task_id: UUID, fallback: Fallback | None, *, purpose: str
) -> Fallback | None:
    """Record the attempt a fallback came after, if there was one: with the circuit open the
    provider was never asked. Returns `fallback` so the two callers read as one step."""
    if fallback is not None and fallback.error is not None:
        await add_failed_model_call(
            session, task_id, fallback.error, purpose=purpose, latency_ms=fallback.latency_ms
        )
    return fallback


async def add_failed_model_call(
    session: AsyncSession,
    task_id: UUID,
    error: ProviderError,
    *,
    purpose: str,
    latency_ms: int,
) -> ModelCall:
    """A call that failed (ADR-035). Flushed, not committed: the loop's terminal checkpoint
    commits it with `model.failed` and `task.finished`, so a failed call is on record or not at
    all, never half.

    A row exists even though there is no Completion, because it is the table every cost and
    latency number comes from. A call that took 600 s, or whose response arrived but could not
    be mapped, must be visible there. The tokens and the price come from `error.usage`, which
    only a response that really arrived carries (that call was billed); every other failure
    costs 0 here, which is the best that can be recorded without a response (ADR-035 residual
    risk: a timeout may still be billed). `error` is redacted: it is the provider's text.
    """
    fallback = await _add_skipped_call(session, task_id, error.fallback, purpose=purpose)
    cost = Decimal(0)
    if error.usage is not None:
        # Same price rule as any call (D7): the response's model when priced, else the requested
        # one. A response that named no model leaves only the requested one.
        cost = cost_usd(billed_model(error.response_model or error.model, error.model), error.usage)
    row = ModelCall(
        task_id=task_id,
        provider=error.provider,
        model=error.response_model or error.model,
        purpose=purpose,
        tokens_in=error.usage.input_tokens if error.usage else 0,
        tokens_out=error.usage.output_tokens if error.usage else 0,
        cost_usd=cost,
        latency_ms=latency_ms - (fallback.latency_ms if fallback else 0),
        retries=error.retries,
        fallback_from=fallback.provider if fallback else None,
        error=broker.redact(str(error)),
    )
    session.add(row)
    await session.flush()
    return row


async def record_model_call(
    session: AsyncSession,
    task_id: UUID,
    completion: Completion,
    *,
    purpose: str = "agent",
    latency_ms: int,
) -> Decimal:
    """`add_model_call`, returning only what it cost (what the agent loop bills against)."""
    row = await add_model_call(session, task_id, completion, purpose=purpose, latency_ms=latency_ms)
    return row.cost_usd


async def record_tool_call(
    session: AsyncSession,
    task_id: UUID,
    iteration: int,
    call: ProviderToolCall,
    *,
    decision: str,
    result_summary: str | None = None,
    error: str | None = None,
    duration_ms: int | None = None,
) -> ToolCall:
    safe = redact_args(call.arguments)
    session.add(
        row := ToolCall(
            task_id=task_id,
            iteration=iteration,
            tool_name=call.name,
            args_safe=safe,
            # Hash of the redacted arguments: enough to tell two calls apart for the
            # "no tool ran twice" assertion in the week 2 resume tests, without keeping a
            # second copy of the arguments around.
            args_hash=args_hash(call.arguments),
            decision=decision,
            # Same choke point as `append_event`'s payload: the tool's own text, not just
            # its arguments, can echo a secret back.
            result_summary=_redact_value(result_summary),
            error=_redact_value(error),
            duration_ms=duration_ms,
        )
    )
    await session.flush()
    return row


async def record_policy_decision(
    session: AsyncSession, tool_call_id: UUID, decision: Decision
) -> PolicyDecision:
    """Persist why a tool call was allowed, refused or escalated.

    Kept next to the tool call rather than only in the event log, because this is the row an
    auditor filters on months later: which rules matched, and under which policy hash.
    """
    session.add(
        row := PolicyDecision(
            tool_call_id=tool_call_id,
            effect=decision.effect.value,
            matched_rules=decision.matched_rules,
            reason=decision.reason,
            policy_hash=decision.policy_hash,
        )
    )
    await session.flush()
    return row


async def record_evidence(
    session: AsyncSession, task_id: UUID, kind: str, payload: dict[str, Any]
) -> Evidence:
    """Persist one check's result (ADR-026).

    The payload holds output of code the agent wrote (a test that prints, a diff of files it
    edited), so it goes through the same redaction as every event payload before it reaches
    the database.
    """
    session.add(row := Evidence(task_id=task_id, kind=kind, payload=_redact_value(payload)))
    await session.flush()
    return row


async def record_verdict(
    session: AsyncSession,
    task_id: UUID,
    *,
    passed: bool,
    findings: list[str],
    malformed_reason: str | None,
    model_call_id: UUID,
    verifier: str = "independent",
) -> Verdict:
    """Persist a verdict: the independent reviewer's (ADR-010) unless told otherwise.

    The findings are model text written after reading evidence that came out of the agent's
    own code, so they pass through the same redaction as every other payload that reaches the
    database.
    """
    session.add(
        row := Verdict(
            task_id=task_id,
            verifier=verifier,
            passed=passed,
            findings=_redact_value(findings),
            malformed_reason=_redact_value(malformed_reason),
            model_call_id=model_call_id,
        )
    )
    await session.flush()
    return row
