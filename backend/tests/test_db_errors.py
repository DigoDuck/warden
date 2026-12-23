"""What a database error says about the statement that caused it."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import TEST_DB
from warden.config import get_settings
from warden.db import make_engine, with_database


async def test_db_errors_never_carry_bound_parameters(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # `session_factory` is requested only so that the test database exists.
    marker = "bound-" + uuid4().hex
    engine = make_engine(with_database(get_settings().database_url, TEST_DB))
    try:
        with pytest.raises(DBAPIError) as raised:
            async with engine.connect() as conn:
                # Not an integer cast: Postgres would quote the bad value in its own message,
                # which no SQLAlchemy option can hide.
                await conn.execute(text("SELECT CAST(:marker AS text), 1/0"), {"marker": marker})
    finally:
        await engine.dispose()

    message = str(raised.value)
    mentions_the_division = "division by zero" in message
    occurrences = message.count(marker)
    assert mentions_the_division
    assert occurrences == 0
