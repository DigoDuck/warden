"""Migration 0010 against a scratch database: the backfill, the default and the way back."""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from alembic import command
from tests import fake_secrets
from tests.conftest import BACKEND, TEST_DB
from tests.logs_support import JsonLogs
from warden.config import get_settings
from warden.db import with_database
from warden.telemetry import is_configured

SCRATCH = f"{TEST_DB}_m0010"


@pytest.fixture
async def scratch() -> AsyncIterator[tuple[Config, AsyncEngine]]:
    base_url = get_settings().database_url
    scratch_url = with_database(base_url, SCRATCH)
    admin = create_async_engine(with_database(base_url, "postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{SCRATCH}"'))
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.set_main_option("sqlalchemy.url", scratch_url)
    engine = create_async_engine(scratch_url)
    try:
        yield cfg, engine
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH}" WITH (FORCE)'))
        await admin.dispose()


async def test_existing_calls_are_dated_by_their_task(
    scratch: tuple[Config, AsyncEngine],
) -> None:
    cfg, engine = scratch
    await asyncio.to_thread(command.upgrade, cfg, "0009_verdicts")
    user_id, task_id, call_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO users (id, email, password_hash, role) "
                "VALUES (:u, :e, 'x', 'submitter')"
            ),
            {"u": user_id, "e": f"{user_id}@warden.test"},
        )
        await conn.execute(
            text(
                "INSERT INTO tasks (id, idempotency_key, user_id, spec, status, budget, spent, "
                "state, started_at) VALUES (:t, :k, :u, 'old task', 'SUCCEEDED', '{}', '{}', '{}', "
                "now() - interval '3 days')"
            ),
            {"t": task_id, "k": str(task_id), "u": user_id},
        )
        await conn.execute(
            text(
                "INSERT INTO model_calls (id, task_id, provider, model, purpose, "
                "tokens_in, tokens_out, cost_usd, retries) "
                "VALUES (:c, :t, 'fake', 'fake-model', 'agent', 0, 0, 0, 0)"
            ),
            {"c": call_id, "t": task_id},
        )

    await asyncio.to_thread(command.upgrade, cfg, "head")

    async with engine.begin() as conn:
        same = await conn.scalar(
            text(
                "SELECT m.created_at = t.started_at FROM model_calls m "
                "JOIN tasks t ON t.id = m.task_id WHERE m.id = :c"
            ),
            {"c": call_id},
        )
        assert same is True
        new_id = uuid.uuid4()
        await conn.execute(
            text(
                "INSERT INTO model_calls (id, task_id, provider, model, purpose, "
                "tokens_in, tokens_out, cost_usd, retries) "
                "VALUES (:c, :t, 'fake', 'fake-model', 'agent', 0, 0, 0, 0)"
            ),
            {"c": new_id, "t": task_id},
        )
        fresh = await conn.scalar(
            text("SELECT created_at = now() FROM model_calls WHERE id = :c"), {"c": new_id}
        )
        assert fresh is True


async def test_the_migration_downgrades_cleanly(scratch: tuple[Config, AsyncEngine]) -> None:
    cfg, engine = scratch
    await asyncio.to_thread(command.upgrade, cfg, "head")
    await asyncio.to_thread(command.downgrade, cfg, "0009_verdicts")

    async with engine.begin() as conn:
        columns = (
            await conn.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'model_calls'"
                )
            )
        ).all()
        constraints = (
            await conn.scalars(
                text("SELECT conname FROM pg_constraint WHERE conname LIKE 'ck_model_calls_%'")
            )
        ).all()
        indexes = (
            await conn.scalars(
                text(
                    "SELECT indexname FROM pg_indexes WHERE indexname = 'ix_model_calls_created_at'"
                )
            )
        ).all()
    assert "created_at" not in columns
    assert list(constraints) == []
    assert list(indexes) == []


async def test_running_migrations_does_not_silence_loggers_that_already_exist(
    scratch: tuple[Config, AsyncEngine],
) -> None:
    """env.py calls logging.fileConfig. Its default disables every logger created before it
    ran, and the eval runner and the tests migrate in process after the application's loggers
    exist: the pricing fallback WARNING (ADR-035) vanished in the coding eval."""
    cfg, _ = scratch
    log = logging.getLogger("warden.tests.logger_created_before_migration")

    await asyncio.to_thread(command.upgrade, cfg, "head")

    assert log.disabled is False
    # Own handler on the logger itself: fileConfig also replaces the root's handlers, caplog's
    # included, so caplog would see nothing whatever happened to the logger.
    seen: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    handler = _Collect()
    log.addHandler(handler)
    try:
        log.warning("still audible")
    finally:
        log.removeHandler(handler)
    assert seen == ["still audible"]


async def test_a_migration_in_this_process_keeps_the_log_pipeline(
    scratch: tuple[Config, AsyncEngine], json_logs: JsonLogs
) -> None:
    """The eval runners migrate in process: fileConfig would swap the redacted JSON handler for
    alembic.ini's plain-text one."""
    cfg, _ = scratch
    planted = fake_secrets.github_pat()

    await asyncio.to_thread(command.upgrade, cfg, "head")

    # Checked before the planted value is logged: with the pipeline gone it would be written raw.
    assert is_configured()
    assert logging.getLogger().level == logging.DEBUG

    logging.getLogger("warden.providers.pricing").warning("token %s", planted)

    lines = [
        line for line in json_logs.lines() if line.get("logger") == "warden.providers.pricing"
    ]
    count = len(lines)
    assert count == 1
    redacted = lines[0]["event"] == "token [redacted]"
    leaks = json_logs.text.count(planted)
    assert redacted
    assert leaks == 0
