"""Production entry point: `uvicorn warden.api.main:app` (the `make api` target).

Wires the two things `create_app` takes as arguments in tests: the real signing key from
disk (`identity.load_keys()`, refuses to start without one, run `make keys`) and a session
factory over the configured database.
"""

from warden.api.app import create_app
from warden.config import get_settings
from warden.db import make_engine, make_session_factory
from warden.identity import load_keys
from warden.policy.engine import DEFAULT_POLICY_FILE, load_policy
from warden.telemetry import configure_logging, setup_tracing

# At import, and before anything that can fail or log: uvicorn installed its own plain-text
# handlers before it imported this module, and this takes its lines (access lines carry query
# strings) back into the redacted JSON pipeline, key errors included. A settings error is raised
# by `configure_logging()` itself, before anything is installed, and ends as pydantic's plain text.
configure_logging()

_settings = get_settings()
# Nothing to shut down by hand: the provider flushes itself when the process exits.
setup_tracing("warden-api")

app = create_app(
    session_factory=make_session_factory(make_engine(_settings.database_url)),
    keys=load_keys(_settings),
    daily_spend_cap_usd=_settings.warden_daily_spend_cap_usd,
    # Loaded once, like the worker does: a policy edit takes effect on restart, in both.
    policy=load_policy(DEFAULT_POLICY_FILE),
)
