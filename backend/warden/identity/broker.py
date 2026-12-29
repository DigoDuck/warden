"""Secret Broker: hands a third-party credential to a verified agent, never to the model.

See docs/adr/ADR-006-secret-broker.md for why a proven `Claims` object is required instead of
trusting a task id, why the secret lives in the control plane's environment instead of the
database, and what this does not protect against.

Scope note (briefing §10): `identity` brokers secrets but never stores one in text in the DB.
This module does not decide *whether* a scope belongs on a token in the first place, that
happens upstream when the token is issued (`identity.issue_agent_token`, on the policy engine's
`allow` path); it only answers "does this already-proven identity, with this already-proven
scope, get this one credential".
"""

import re
from datetime import UTC, datetime

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from warden import audit
from warden.config import Settings, get_settings
from warden.identity.jwt import Claims
from warden.models import IssuedToken

# The entire authorization surface for third-party credentials, in one place a reviewer can
# read in a glance rather than trace through code. Each scope names exactly one setting on
# `Settings`; adding a second GitHub-shaped secret (or a second provider) means one more row
# here, not a new code path.
_SCOPE_TO_SETTING: dict[str, str] = {
    "github:pr:open": "github_token",
    "github:repo:read": "github_token",
}

# Below this length a "secret" is either unset (`""`) or too short to be a real credential.
# redact() skips values shorter than this: replacing an empty or one-character string would
# otherwise mangle almost every string it is run on instead of hiding a real token.
_MIN_REDACTABLE_LENGTH = 8


# Shapes of credentials that are secret wherever they show up, configured or not.
#
# `redact` used to know exactly one value, the configured GitHub token. A token the agent read
# out of a file, or that a tool echoed back, passed straight through into events, `args_safe`,
# evidence and span attributes. This is the second line: recognise the SHAPE. It is a heuristic
# with a known ceiling (a secret with no recognisable prefix is not found), which is why the
# first line stays: nothing the model sees contains a credential in the first place (ADR-006),
# and span attributes are an allow-list of keys on top of this (telemetry/tracing.py).
#
# The left guard of the plain `sk-` rule: "not in the middle of a word". The first alternative is
# the whole idea; the others are what makes it true on escaped text, where the letter or digit
# left of the key is the tail of an escape sequence and not part of a word. One lookbehind per
# escape syntax because Python's `re` only accepts a fixed width inside each one.
#
# It is a list of known cases and it is the weaker half of this module: a key glued to a letter
# by plain concatenation, or behind an escape syntax missing here, still passes (ADR-037).
_NOT_MID_WORD = (
    r"(?:(?<![A-Za-z0-9])"  # start of text, space, punctuation
    # The one-letter escapes repr and JSON write: \n \r \t (both), \b \f (JSON). Not \a or \v:
    # neither writes them, and `C:\repos\ask-...` is an ordinary Windows path.
    r"|(?<=\\[bfnrt])"
    r"|(?<=\\x[0-9A-Fa-f]{2})"  # \x1b
    r"|(?<=\\u[0-9A-Fa-f]{4})"  # \u003d
    r"|(?<=%[0-9A-Fa-f]{2})"  # percent-encoding in a URL: %20, %3D
    # The end of an ANSI sequence: the `m` of a colour (ESC[m, ESC[0m, ESC[1;31m), and the
    # ESC[K that GNU `grep --color` writes after every colour change. `K` only after `[`:
    # grep never puts a digit there, and `4K` is a screen size.
    r"|(?<=[\[0-9]m)"
    r"|(?<=\[K))"
)

# Each pattern is anchored on a distinctive prefix plus a minimum length, so ordinary words and
# ids rarely match.
#
# None of them looks at what sits LEFT of the prefix, with one exception below. A left guard
# (`\b`, a lookbehind) is not part of a credential's shape, it is a false-positive filter, and
# it fails open: the text reaching `redact` is often escaped, and an escape ends in a letter or a
# digit (`\n` from a `%r`, `%20` from a URL, the `m` that closes a colour code), which a
# word-based guard reads as "middle of a word" and skips the token. So the guard stays only
# where a real false positive needs it (ADR-037).
SECRET_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        # GitHub: classic/OAuth/user/server/refresh tokens, then fine-grained personal tokens.
        r"gh[pousr]_[A-Za-z0-9]{30,}",
        r"github_pat_[A-Za-z0-9_]{40,}",
        # Anthropic, in its full form only: a type and a two-digit version, as in
        # `sk-ant-api03-`. That form is distinctive; bare `sk-ant-` is not
        # (`task-ant-design-...`), so anything else starting with it falls to the next rule.
        r"sk-ant-[a-z]+[0-9]{2}-[A-Za-z0-9_-]{20,}",
        # Every other `sk-...` key (OpenAI-style). The one guarded rule: its alphabet includes
        # the hyphen, so `disk-usage-...`, `task-<uuid>` and any kebab-case name with a word
        # ending in `sk` are `sk-` followed by twenty characters of it.
        _NOT_MID_WORD + r"sk-[A-Za-z0-9_-]{20,}",
        # AWS access key id: fixed prefix, then exactly 16 upper-case alphanumerics.
        r"(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        # A JWT: header and payload are base64url JSON, which always starts with `eyJ` ("{\"").
        # The only rule whose prefix can repeat inside its own run while something is still
        # required after the run (the dot), so the only one that can go quadratic: on text with
        # no dot, every `eyJ` would rescan to the end of the run. The header is capped (8192
        # characters: room for one embedded certificate, not for a long chain) so each attempt
        # is bounded, and both runs are possessive (`+` after the braces): a dot is not in the
        # class, so backing off inside a run can never find one.
        r"eyJ[A-Za-z0-9_-]{10,8192}+\.eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{8,}",
        # A PEM private key, up to its END line or, when the text was truncated before it
        # (stored output is capped), to the end of the string: a cut footer must not save the body.
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    )
)


class UnknownScope(ValueError):
    """`scope` has no secret mapped to it. A caller bug, not a security event: whoever picked
    this scope name is not asking for a credential that exists.
    """


class CredentialDenied(PermissionError):
    """The claims proved fine but do not authorize this credential: not an agent token, no
    task bound to it, or the token's own scopes do not include the one requested. Same family
    as `identity.InsufficientScope`, kept separate because this is a different resource
    (a third-party secret, not the API itself).
    """


class SecretNotConfigured(RuntimeError):
    """The scope is real and the claims are good, but the control plane has no value for the
    secret it maps to. The message names the scope, never the (nonexistent) value, so it gives
    an attacker nothing to distinguish "not configured" from "configured but wrong".
    """


class Credential:
    """A secret value whose repr/str never show it.

    Wraps `SecretStr` rather than a bare string so the masking is pydantic's, not
    hand-rolled. `.reveal()` is the only way to read the raw value, chosen so every real use
    site (the one place that must eventually call requests/httpx with this value) is
    greppable, the same reasoning as `identity.jwt`'s rule that a token itself never appears
    in a log line or an audit row.
    """

    __slots__ = ("_secret",)

    def __init__(self, value: str) -> None:
        self._secret = SecretStr(value)

    def reveal(self) -> str:
        return self._secret.get_secret_value()

    def __repr__(self) -> str:
        return "Credential(**********)"

    __str__ = __repr__


async def get_credential(
    session: AsyncSession,
    claims: Claims,
    scope: str,
    *,
    settings: Settings | None = None,
) -> Credential:
    """Hand out the secret mapped to `scope`, but only to claims that are a task-bound agent
    token and already carry that scope. `settings` is injectable the same way
    `identity.jwt.load_keys(settings=None)` is, so a test can pass a `Settings` built in memory
    instead of monkeypatching the `lru_cache`d `get_settings()` or touching a real `.env`.

    Every path, grant or refusal, appends exactly one audit row before returning or raising.
    None of them, and no exception message raised here, ever contains the secret value: the
    refusal reason is always one of a small fixed set of strings, never anything derived from
    the credential itself. The row is only flushed, into the caller's transaction: a caller
    that lets a refusal exception roll that transaction back also rolls back the record of the
    refusal, so catch it, commit, then answer 403.

    Same short-transaction rule as `identity.jwt._issue()`: `audit.append()` holds a
    transaction-scoped advisory lock until *this session's* transaction commits, so call this
    from a short transaction and commit promptly, not from inside a long-running one.
    """
    resolved_settings = settings or get_settings()
    task_id = str(claims.task_id) if claims.task_id is not None else None

    async def deny(reason: str) -> None:
        await audit.append(
            session,
            actor_type="system",
            actor_id="broker",
            action="credential.denied",
            target_type="issued_token",
            target_id=str(claims.jti),
            details={"task_id": task_id, "jti": str(claims.jti), "scope": scope, "reason": reason},
        )

    # "Task-bound agent token", not just `typ == "agent"`: a hand-built Claims with the right
    # typ but no task_id is not something `identity.issue_agent_token` could ever produce (it
    # requires task_id), so seeing one here means whatever called this skipped verify().
    if claims.typ != "agent" or task_id is None:
        await deny("not a task-bound agent token")
        raise CredentialDenied("credential broker only serves task-bound agent claims")

    # `Claims` is a plain dataclass: anyone can build one, and one that `verify()` really did
    # produce keeps living in memory after its token is revoked or expires. So the broker asks
    # the `issued_tokens` row again, the same way `verify()` does, instead of trusting the
    # object it was handed. Without this, incident containment (`revoke_all_for_task`) would
    # not stop grants until the holder dropped its `Claims`, and a hand-built one with scopes
    # pasted on would pass every check above and below. populate_existing: same identity-map
    # trap `verify()` documents, a revoke committed on another connection must be seen here.
    row = await session.get(IssuedToken, claims.jti, populate_existing=True)
    if row is None or row.revoked_at is not None or row.expires_at <= datetime.now(UTC):
        await deny("token is not live")
        raise CredentialDenied("token is unknown, revoked or expired")
    # A row's subject, task and scopes never change after `_issue()`, so any difference here
    # means these claims did not come from `verify()`.
    if (row.subject, row.task_id, tuple(row.scopes)) != (claims.sub, claims.task_id, claims.scopes):
        await deny("claims do not match the issued token")
        raise CredentialDenied("claims do not match the issued token")

    if scope not in claims.scopes:
        await deny("scope not granted to this token")
        raise CredentialDenied(f"token lacks scope {scope!r}")

    setting_name = _SCOPE_TO_SETTING.get(scope)
    if setting_name is None:
        await deny("unknown scope")
        raise UnknownScope(f"no secret is mapped to scope {scope!r}")

    value: SecretStr = getattr(resolved_settings, setting_name)
    revealed = value.get_secret_value()
    if not revealed:
        await deny("secret not configured")
        raise SecretNotConfigured(f"scope {scope!r} has no secret configured")

    await audit.append(
        session,
        actor_type="system",
        actor_id="broker",
        action="credential.granted",
        target_type="issued_token",
        target_id=str(claims.jti),
        details={"task_id": task_id, "jti": str(claims.jti), "scope": scope},
    )
    return Credential(revealed)


def _configured_secrets(settings: Settings) -> list[str]:
    """Every secret value `redact()` should scrub. Grows by one line, not a new mechanism,
    each time another secret (a provider key, a token) is configured.
    """
    return [
        settings.github_token.get_secret_value(),
        settings.anthropic_api_key.get_secret_value(),
        settings.openai_api_key.get_secret_value(),
    ]


def redact(text: str, *, settings: Settings | None = None) -> str:
    """Replace every occurrence of a configured secret value in `text` with "[redacted]".

    Plain substring replacement, not a regex built from the secret: a token can contain
    characters (`+`, `.`, `*`) that mean something else in a regex, and there is no reason to
    parse the input as anything other than literal text. This is what the week-3 checklist item
    "grep em logs e em task_events não encontra o token do GitHub" will run once the GitHub
    tools exist (wave 4 wires this into events/logging); this wave only provides and tests it.
    """
    resolved_settings = settings or get_settings()
    for value in _configured_secrets(resolved_settings):
        if len(value) >= _MIN_REDACTABLE_LENGTH:
            text = text.replace(value, "[redacted]")
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text
