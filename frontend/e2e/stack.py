"""Bring up everything the browser tests talk to, on real processes: a fresh database, the
API, a worker replaying `script.yaml`, and a stand-in for GitHub.

Run by Playwright (`frontend/playwright.config.ts`, `webServer`), which waits for the API's
/healthz and kills this process when the run ends. Needs Postgres on DATABASE_URL and a
Docker daemon with the `warden-sandbox:dev` image, like `make test`.

Nothing here is mocked inside the application: the worker really claims the task, runs the
tools in a sandbox container, runs lint, types and tests, and opens the pull request over
HTTP. The only stand-ins are at the two edges the project already fakes in its own tests:
the model (FakeProvider replaying a script) and GitHub (tests/fake_github.py on a socket).
"""

import asyncio
import os
import pathlib
import signal
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
BACKEND = HERE.parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from tests.fake_github import FakeGitHub, FakeGitHubServer  # noqa: E402

from warden.config import get_settings  # noqa: E402
from warden.db import make_engine, make_session_factory, with_database  # noqa: E402
from warden.identity import accounts  # noqa: E402

DATABASE = "warden_e2e"
API_PORT = os.environ.get("WARDEN_E2E_API_PORT", "8020")
# Test-only accounts in a database this script creates and drops. Not secrets.
USERS = [
    ("admin@warden.test", "e2e admin password", "admin"),
    ("operator@warden.test", "e2e operator password", "worker"),
]


async def _fresh_database(base_url: str) -> str:
    """Same recipe as backend/tests/conftest.py: drop, create, run the real migrations."""
    url = with_database(base_url, DATABASE)
    admin = create_async_engine(with_database(base_url, "postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{DATABASE}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{DATABASE}"'))
    await admin.dispose()

    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    # env.py calls asyncio.run, which refuses to nest: give it a thread of its own.
    await asyncio.to_thread(command.upgrade, cfg, "head")

    engine = make_engine(url)
    async with make_session_factory(engine)() as session:
        for email, password, role in USERS:
            await accounts.create_user(
                session, email=email, password=password, role=role, actor="e2e"
            )
        await session.commit()
    await engine.dispose()
    return url


def main() -> int:
    database_url = asyncio.run(_fresh_database(get_settings().database_url))
    github = FakeGitHubServer(FakeGitHub())
    github.start()

    keys = pathlib.Path(tempfile.mkdtemp(prefix="warden-e2e-")) / "jwt-private.pem"
    env = {
        **os.environ,
        "DATABASE_URL": database_url,
        "JWT_PRIVATE_KEY_PATH": str(keys),
        "WARDEN_PROVIDER": "fake",
        # Overridden on purpose, whatever the shell holds: this stack must never be able to
        # reach the real GitHub with a real token.
        "GITHUB_TOKEN": "e2e-not-a-real-token",
        "GITHUB_REPO": "acme/widgets",
        "GITHUB_API_URL": github.url,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    }
    python = [sys.executable, "-m"]
    subprocess.run([*python, "warden.identity.generate_keys"], cwd=BACKEND, env=env, check=True)
    children = [
        subprocess.Popen(
            [*python, "uvicorn", "warden.api.main:app", "--port", API_PORT], cwd=BACKEND, env=env
        ),
        subprocess.Popen(
            [*python, "warden.core.worker", "--script", str(HERE / "script.yaml")],
            cwd=BACKEND,
            env=env,
        ),
    ]

    # Playwright stops this process with SIGTERM; the children must not outlive it, or the
    # next run finds the port taken and a worker still polling a dropped database.
    def stop(*_: object) -> None:
        for child in children:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    codes = [child.wait() for child in children]
    return max(codes, key=abs)


if __name__ == "__main__":
    raise SystemExit(main())
