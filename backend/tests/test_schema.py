"""This repository puts guarantees in the database before rules in application code.

A constraint without a test is only an intention: these tests exist so that one fails
visibly if someone changes the migration.
"""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from warden.models import EvalResult, EvalRun, Evidence, Task, TaskEvent, User, Verdict

EXPECTED_TABLES = {
    "users",
    "tasks",
    "task_events",
    "tool_calls",
    "model_calls",
    "alembic_version",
}


async def _a_user(session: AsyncSession) -> User:
    user = User(
        email=f"{uuid.uuid4()}@warden.test",
        password_hash="not-a-real-hash",
        role="user",
    )
    session.add(user)
    await session.flush()
    return user


async def test_migration_creates_expected_tables(session: AsyncSession) -> None:
    rows = await session.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    )
    assert {row[0] for row in rows} >= EXPECTED_TABLES


async def test_idempotency_key_rejects_duplicate(session: AsyncSession) -> None:
    """Two POST /tasks with the same Idempotency-Key must not become two runs."""
    user = await _a_user(session)
    session.add(Task(idempotency_key="same-key", user_id=user.id, spec="read the repo"))
    await session.flush()

    session.add(Task(idempotency_key="same-key", user_id=user.id, spec="read it again"))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_task_event_seq_is_unique_per_task(session: AsyncSession) -> None:
    """Two workers never write the same step. This is what makes resume safe."""
    user = await _a_user(session)
    task = Task(idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="anything")
    session.add(task)
    await session.flush()

    session.add(TaskEvent(task_id=task.id, seq=1, type="task.created"))
    await session.flush()

    session.add(TaskEvent(task_id=task.id, seq=1, type="task.created"))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_status_check_rejects_unknown_state(session: AsyncSession) -> None:
    """Week 2's core/ will not be able to invent a state outside the machine."""
    user = await _a_user(session)
    session.add(
        Task(
            idempotency_key=str(uuid.uuid4()),
            user_id=user.id,
            spec="anything",
            status="ALMOST_DONE",
        )
    )
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_evidence_is_unique_per_task_and_kind(session: AsyncSession) -> None:
    """ADR-026: a resumed verification can never record the same check twice."""
    user = await _a_user(session)
    task = Task(idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="anything")
    session.add(task)
    await session.flush()

    session.add(Evidence(task_id=task.id, kind="tests", payload={"passed": True}))
    await session.flush()

    session.add(Evidence(task_id=task.id, kind="tests", payload={"passed": False}))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_evidence_kind_check_rejects_unknown_kind(session: AsyncSession) -> None:
    user = await _a_user(session)
    task = Task(idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="anything")
    session.add(task)
    await session.flush()

    session.add(Evidence(task_id=task.id, kind="vibes", payload={}))
    with pytest.raises(IntegrityError):
        await session.flush()


async def _a_task(session: AsyncSession) -> Task:
    user = await _a_user(session)
    task = Task(idempotency_key=str(uuid.uuid4()), user_id=user.id, spec="anything")
    session.add(task)
    await session.flush()
    return task


async def test_a_task_has_one_independent_verdict(session: AsyncSession) -> None:
    """ADR-010: a resumed verification can never record the verdict twice."""
    task = await _a_task(session)
    session.add(Verdict(task_id=task.id, verifier="independent", passed=True, findings=[]))
    await session.flush()

    session.add(Verdict(task_id=task.id, verifier="independent", passed=False, findings=["x"]))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_the_coder_may_judge_itself_beside_the_independent_reviewer(
    session: AsyncSession,
) -> None:
    """Two judges of the same change, one row each (ADR-042). Nobody else is a judge."""
    task = await _a_task(session)
    for verifier in ("independent", "coder_self"):
        session.add(Verdict(task_id=task.id, verifier=verifier, passed=True, findings=[]))
    await session.flush()

    session.add(Verdict(task_id=task.id, verifier="the_intern", passed=True, findings=[]))
    with pytest.raises(IntegrityError, match="ck_verdicts_verifier"):
        await session.flush()


def _eval_run(**values: str) -> EvalRun:
    fields = {
        "experiment_id": "e",
        "dataset": "coding_v1",
        "strategy": "frontier_always",
        "provider": "fake",
        "strong_model": "fake-model",
        "effort": "high",
        "git_sha": "abc1234",
    }
    return EvalRun(**{**fields, **values})


async def test_an_eval_run_has_one_result_per_item(session: AsyncSession) -> None:
    session.add(run := _eval_run())
    await session.flush()
    session.add(EvalResult(run_id=run.id, item="issue-01", state="done"))
    await session.flush()
    session.add(EvalResult(run_id=run.id, item="issue-01", state="error"))
    with pytest.raises(IntegrityError, match="uq_eval_results_run_item"):
        await session.flush()


@pytest.mark.parametrize(("column", "value"), [("strategy", "cheapest_ever"), ("effort", "lazy")])
async def test_an_eval_run_is_of_a_known_strategy_and_effort(
    session: AsyncSession, column: str, value: str
) -> None:
    session.add(_eval_run(**{column: value}))
    with pytest.raises(IntegrityError, match=f"ck_eval_runs_{column}"):
        await session.flush()


async def test_a_verdict_must_say_passed_or_failed(session: AsyncSession) -> None:
    """NULL is not "approved": the column refuses to be empty, so no reader can mistake a
    missing answer for a yes."""
    task = await _a_task(session)

    session.add(Verdict(task_id=task.id, verifier="independent", passed=None, findings=[]))
    with pytest.raises(IntegrityError):
        await session.flush()
