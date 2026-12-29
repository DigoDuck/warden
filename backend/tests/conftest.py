import asyncio
import io
import logging
import os
import pathlib
import sys
import threading
from collections.abc import AsyncIterator, Iterator

import pytest
from _pytest.logging import LogCaptureHandler
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from tests.logs_support import JsonLogs
from warden.config import get_settings
from warden.db import make_engine, make_session_factory, with_database
from warden.identity.jwt import KeyPair, _kid_for
from warden.telemetry import configure_logging

BACKEND = pathlib.Path(__file__).resolve().parents[1]
# Overridable so two checkouts can run the suite against one Postgres at the same time.
# The fixture below drops and recreates this database, so with a shared name one run
# would destroy the other's. CI and a single checkout keep the default.
TEST_DB = os.environ.get("WARDEN_TEST_DB", "warden_test")


@pytest.fixture(scope="session")
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Create the test database from scratch and migrate it once per session.

    This runs the real migration instead of `metadata.create_all`, so what the tests
    exercise is the schema that ships, not a parallel one generated from the models.
    """
    base_url = get_settings().database_url
    test_url = with_database(base_url, TEST_DB)

    # CREATE/DROP DATABASE cannot run inside a transaction, hence AUTOCOMMIT. FORCE
    # kills connections left behind by an earlier run that died halfway through.
    admin = create_async_engine(with_database(base_url, "postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{TEST_DB}"'))
    await admin.dispose()

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.set_main_option("sqlalchemy.url", test_url)
    # Alembic's env.py calls asyncio.run, which raises inside an already running loop.
    # to_thread hands it a thread with a loop of its own.
    await asyncio.to_thread(command.upgrade, cfg, "head")

    engine = make_engine(test_url)
    yield make_session_factory(engine)
    await engine.dispose()


@pytest.fixture
async def session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """One session per test, rolled back at the end.

    The rollback only isolates a test that never commits. Since ADR-019 the loop commits at
    every step, so any test that drives `run_task` leaves rows behind regardless, and so
    does any test that commits on purpose. Those clean up after themselves with a TRUNCATE
    in an autouse fixture (see test_queue.py, test_resume.py, test_audit.py). A test whose
    assertions count rows must scope them by an id it created, never assume an empty table.
    """
    async with session_factory() as s:
        yield s
        await s.rollback()


@pytest.fixture(scope="session")
def keys() -> KeyPair:
    """An ephemeral RSA pair, shared by every test that signs or verifies a token.

    Never `identity.load_keys()` reading a file: neither this suite nor CI needs a key on
    disk. Session-scoped because generating a 2048-bit RSA key costs real time, and every
    test signing with it wants the same key `run_task`'s `keys` parameter can be pointed at.
    """
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    return KeyPair(private_key=private_key, public_key=public_key, kid=_kid_for(public_key))


@pytest.fixture
def json_logs() -> Iterator[JsonLogs]:
    """The real log pipeline writing to memory, and the process-wide state put back afterwards.

    pytest's own log capture is muted while this fixture is active, so `caplog` stays empty:
    never combine the two.
    """
    root = logging.getLogger()
    # pytest's capture handlers are per phase and pytest removes them itself: restoring the ones
    # seen at setup would leave them on the root for the rest of the session.
    handlers = [h for h in root.handlers if not isinstance(h, LogCaptureHandler)]
    level = root.level
    uvicorn = [logging.getLogger(n) for n in ("uvicorn", "uvicorn.error", "uvicorn.access")]
    uvicorn_state = [(logger, logger.handlers[:], logger.propagate) for logger in uvicorn]
    hooks = sys.excepthook, threading.excepthook, sys.unraisablehook

    buffer = io.StringIO()
    try:
        # Inside the `try`: a failure halfway through it must still put the state back.
        configure_logging(level="DEBUG", stream=buffer)
        # pytest prints what its capture handlers got when a test fails, and foreign records
        # reach them unredacted: mute them while a test may be logging planted values.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(LogCaptureHandler, "emit", lambda self, record: None)
            yield JsonLogs(buffer)
    finally:
        captured = [h for h in root.handlers if isinstance(h, LogCaptureHandler)]
        root.handlers = [*handlers, *captured]
        root.setLevel(level)
        for logger, own, propagate in uvicorn_state:
            logger.handlers, logger.propagate = own, propagate
        sys.excepthook, threading.excepthook, sys.unraisablehook = hooks
        logging.captureWarnings(False)


def pytest_configure(config: pytest.Config) -> None:
    # The .env file holds the owner's real provider and key. Environment variables beat .env in
    # pydantic-settings, and every subprocess worker a test starts inherits os.environ, so pinning
    # them here keeps the whole suite on the free provider: `make test` can never start a paid
    # worker. The cap is pinned high because tests commit priced rows and the cap is not what
    # those tests are about; tests of the cap pass explicit values.
    os.environ["WARDEN_PROVIDER"] = "fake"
    os.environ["ANTHROPIC_API_KEY"] = ""
    os.environ["OPENAI_API_KEY"] = ""
    os.environ["WARDEN_FALLBACK_PROVIDER"] = ""
    os.environ["WARDEN_CHEAP_MODEL"] = ""
    os.environ["WARDEN_DAILY_SPEND_CAP_USD"] = "1000000"
    # Same reason: a per-task ceiling the owner lowered in .env would end the priced stub
    # tasks of unrelated tests BUDGET_EXCEEDED. Tests of the ceiling pass explicit values.
    os.environ["WARDEN_TASK_MAX_USD"] = "1.00"
    get_settings.cache_clear()
