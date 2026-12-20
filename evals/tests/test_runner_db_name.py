"""The eval database name is spliced into DROP/CREATE DATABASE, so it must be a plain identifier.

A database name is an identifier and cannot be a bound parameter in DDL, so
`prepare_database` interpolates it. What keeps that safe is this check, not a comment.
"""

import pytest

from evals import runner


@pytest.mark.parametrize(
    "name",
    ["warden_evals", "warden_evals_coding", "warden_test_security", "_x1", "a" * 63],
)
def test_a_plain_lowercase_identifier_is_accepted(name: str) -> None:
    assert runner.validated_db_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        'x"; DROP DATABASE postgres; --',
        "Warden",  # uppercase: Postgres would fold or need quoting, never worth guessing
        "1starts_with_digit",
        "has-dash",
        "has space",
        "",
        "a" * 64,  # one over the Postgres identifier limit
    ],
)
def test_anything_else_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="WARDEN_TEST_DB"):
        runner.validated_db_name(name)


@pytest.mark.asyncio
async def test_prepare_database_checks_the_name_before_touching_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # evals/coding.py reassigns runner.TEST_DB after import, so the read-time check alone
    # is not enough: the name is validated again where it is used.
    monkeypatch.setattr(runner, "TEST_DB", 'x"; DROP DATABASE postgres; --')
    with pytest.raises(ValueError, match="WARDEN_TEST_DB"):
        await runner.prepare_database()
