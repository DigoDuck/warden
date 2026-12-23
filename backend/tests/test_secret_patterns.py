"""identity/broker.py::redact finds credentials by shape, not only by configured value.

Until now `redact` replaced the one configured GitHub token and nothing else, so a token the
agent read out of a file, or one a tool echoed back, went into events, `args_safe`, evidence
and now span attributes untouched. These pin the shapes that matter for the secrets this
project handles or that an agent is likely to run into, and the text that must survive.
"""

import time

import pytest

from tests import fake_secrets
from warden.config import Settings
from warden.identity import broker

# No configured secret: every case below must be caught by shape alone.
_NOTHING_CONFIGURED = Settings(github_token="")  # type: ignore[arg-type]

_SHAPES = {
    "github classic token": fake_secrets.github_pat(),
    "github fine-grained token": fake_secrets.github_fine_grained(),
    "anthropic key": fake_secrets.anthropic_key(),
    "aws access key id": fake_secrets.aws_access_key(),
    "jwt": fake_secrets.jwt(),
    "pem private key": fake_secrets.pem_private_key(),
}


@pytest.mark.parametrize("secret", _SHAPES.values(), ids=_SHAPES.keys())
def test_redact_replaces_a_credential_by_its_shape(secret: str) -> None:
    text = f"before {secret} after"

    result = broker.redact(text, settings=_NOTHING_CONFIGURED)

    assert result == "before [redacted] after"


# What can sit immediately left of a credential by the time the text reaches `redact`. An
# escape is the literal characters a `repr` or a URL encoder wrote, so "\\n" is a backslash and
# an `n`, not a newline: every one of these ends in a letter or a digit, which is what a
# word-boundary guard mistakes for the middle of a word.
_ESCAPES = {
    "repr newline": "\\n",
    "repr tab": "\\t",
    "repr carriage return": "\\r",
    "json backspace": "\\b",
    "json form feed": "\\f",
    "repr hex escape": "\\x1b",
    "repr unicode escape": "\\u003d",
    "percent-encoded space": "%20",
    "percent-encoded equals": "%3D",
    "ansi colour reset": "\x1b[0m",
    "ansi colour with parameters": "\x1b[1;31m",
    "ansi reset without parameters": "\x1b[m",
    # What GNU `grep --color` writes around a match: a colour, then "erase to end of line".
    "ansi erase line after a colour": "\x1b[01;31m\x1b[K",
}
_GLUED = {"underscore": "TOKEN_", "letter": "x", "digit": "7"}


@pytest.mark.parametrize("secret", _SHAPES.values(), ids=_SHAPES.keys())
@pytest.mark.parametrize("left", (_ESCAPES | _GLUED).values(), ids=(_ESCAPES | _GLUED).keys())
def test_redact_finds_a_distinctive_shape_whatever_sits_left_of_it(left: str, secret: str) -> None:
    """A stack trace quotes a message with `%r`, uvicorn logs a query string as it arrived, a
    tool colours its output: none of that may hide a token. These prefixes followed by their
    minimum length are rare enough in ordinary text that the rules look at nothing on the
    left."""
    result = broker.redact(f"before{left}{secret} after", settings=_NOTHING_CONFIGURED)

    assert result == f"before{left}[redacted] after"


@pytest.mark.parametrize("left", _ESCAPES.values(), ids=_ESCAPES.keys())
def test_redact_finds_a_plain_sk_key_right_after_an_escape(left: str) -> None:
    """`sk-` alone is the one prefix that ordinary words contain (`task-`, `disk-`), so its rule
    keeps a left guard. The guard must still see through an escape: the `n` of a `\\n` is the
    end of an escape sequence, not the middle of a word."""
    key = fake_secrets.openai_style_key()

    result = broker.redact(f"before{left}{key} after", settings=_NOTHING_CONFIGURED)

    assert result == f"before{left}[redacted] after"


def test_redact_replaces_a_pem_block_that_was_cut_short() -> None:
    """Output is truncated before it is stored, so the END line is often missing. Leaving the
    body because the footer is gone would defeat the detector on exactly the long outputs."""
    cut = fake_secrets.pem_private_key().split("-----END")[0] + "MIIEvQIBADAN"

    result = broker.redact(f"cat key.pem:\n{cut}", settings=_NOTHING_CONFIGURED)

    assert "MIIEvQIBADAN" not in result
    assert result.startswith("cat key.pem:\n")


def test_redact_finds_a_jwt_whose_header_embeds_a_certificate() -> None:
    """The JWT rule caps the header so a run with no dot cannot stall it (next test). The cap
    must stay above a real header: one with an `x5c` certificate runs to several thousand
    characters, and a token the rule gives up on goes through whole, signature included."""
    header, payload, signature = fake_secrets.jwt().split(".")
    token = f"{header}{'A' * 6000}.{payload}.{signature}"

    result = broker.redact(f"before {token} after", settings=_NOTHING_CONFIGURED)

    assert result == "before [redacted] after"


@pytest.mark.parametrize("unit", ["eyJ", "eyJ-"])
def test_redact_stays_fast_on_a_long_run_that_only_looks_like_a_jwt(unit: str) -> None:
    """The agent chooses the text of a file it writes, and `redact` runs on the worker's event
    loop: a pattern that goes quadratic there stalls the heartbeat until the lease is lost.
    300 000 characters with no dot is not a JWT; a rule that rescans the whole run from every
    `eyJ` takes tens of seconds on it, a bounded one a fraction of a second. The limit is loose
    on purpose, it separates the two by an order of magnitude on any machine."""
    text = (unit * 100_000)[:300_000]

    start = time.perf_counter()
    result = broker.redact(text, settings=_NOTHING_CONFIGURED)
    elapsed = time.perf_counter() - start

    assert result == text
    assert elapsed < 5.0


@pytest.mark.parametrize(
    "text",
    [
        "pytest -k test_login src/app.py",
        "disk-usage-statistics-for-the-whole-workspace is a path-like word",
        "task-5f0e9c1a-77aa-4c7e-9a0e-3d2f4b1c9e55",
        "AKIA is a prefix, AKIAshort is not a key id",
        "ghp_short",
        "eyJ is how base64 JSON starts",
        "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
        # Words that end in `sk`, including right after an escape: the guard on the plain `sk-`
        # rule may learn what an escape is, it may not stop telling a word from a key.
        "flask-sqlalchemy-migrations-helper-package",
        "ask-me-anything-about-this-topic-today",
        "first line\\ntask-5f0e9c1a-77aa-4c7e-9a0e-3d2f4b1c9e55",
        "see%20disk-usage-statistics-for-the-whole-workspace",
        # `\a` is not an escape that repr or JSON writes; it is how a Windows path enters a
        # folder whose name starts with `a`.
        "C:\\repos\\ask-me-anything-about-this-topic",
        # `sk-ant-` alone is not an Anthropic key: Ant Design is a library people name things
        # after. Only the full `sk-ant-<type><version>-` form goes unguarded.
        "feat/task-ant-design-table-migration",
        # Unguarded prefixes inside ordinary names, each short of its rule's minimum length.
        "laughs_" + "a1" * 14 + "a",
        "github_pat_token_name",
        "sk-ant-api03-tooshort",
        "eyJhbGci.eyJzdWIi.c2lnbmF0dXJl",
        # Each JWT minimum alone: a short header, a short payload, a short signature.
        "eyJhbGci." + "eyJ" + "a" * 20 + ".c2lnbmF0dXJl",
        "eyJ" + "a" * 20 + ".eyJzdWIi.c2lnbmF0dXJl",
        "eyJ" + "a" * 20 + ".eyJ" + "b" * 20 + ".c2ln",
        # An `m` or a `K` is the end of an ANSI sequence only in its place: `m` after `[` or a
        # digit, `K` after `[`. A screen size and a word are neither.
        "4Ksk-panel-replacement-parts-list",
        "programsk-usage-statistics-of-the-week",
        # Exactly 16 characters after the AWS prefix: a longer upper-case run is something else.
        fake_secrets.aws_access_key() + "EXTRA",
    ],
)
def test_redact_leaves_ordinary_text_alone(text: str) -> None:
    assert broker.redact(text, settings=_NOTHING_CONFIGURED) == text
