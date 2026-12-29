"""Password hashing with scrypt from the standard library (ADR-039).

A stored value is `scrypt$<n>$<r>$<p>$<salt>$<hash>`: the cost parameters travel with each
hash, so they can be raised later without a migration and old hashes keep verifying with
the parameters they were made with.
"""

import base64
import hashlib
import hmac
import secrets
from functools import cache

# OWASP's scrypt setting for when 128 MiB per hash (n=2**17) is too much: n=2**15, r=8, p=3,
# about 32 MiB and 0.2 s per attempt. Memory is what bounds how many logins one small VPS
# can verify at once, so the cheaper-in-memory setting is the deliberate one here.
_N, _R, _P = 2**15, 8, 3
_DKLEN = 32
# hashlib refuses n=2**15, r=8 under its default 32 MiB limit; the real need is just above it.
_MAXMEM = 2**26
_PREFIX = "scrypt"


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=_MAXMEM, dklen=_DKLEN
    )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    encode = lambda raw: base64.b64encode(raw).decode("ascii")  # noqa: E731
    digest = _derive(password, salt, _N, _R, _P)
    return f"{_PREFIX}${_N}${_R}${_P}${encode(salt)}${encode(digest)}"


def is_hash(stored: str) -> bool:
    return stored.startswith(f"{_PREFIX}$")


def verify_password(password: str, stored: str) -> bool:
    """False for anything that is not one of our hashes, never an exception: `stored` may be
    the "!" of a token-only account or a leftover from before passwords existed."""
    try:
        prefix, n, r, p, salt, digest = stored.split("$")
        if prefix != _PREFIX:
            return False
        expected = base64.b64decode(digest, validate=True)
        actual = _derive(password, base64.b64decode(salt, validate=True), int(n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    # Constant-time: a plain == stops at the first differing byte and leaks how many matched.
    return hmac.compare_digest(actual, expected)


@cache
def _dummy_hash() -> str:
    """A hash nobody knows the password of. Verifying against it costs exactly what a real
    verification costs, which is what login does for an email with no usable password."""
    return hash_password(secrets.token_urlsafe(32))
