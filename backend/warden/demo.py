"""Runs one task end to end and prints the events the database recorded.

Two providers, one code path. `--provider fake` replays a script and costs nothing;
`--provider anthropic` calls the real API and spends money, which is why the budget
ceiling below is low and explicit.

Without `--provider` the provider comes from `WARDEN_PROVIDER` (default fake); the Makefile
targets pass it explicitly.

Week 1 runs the loop in this process. Week 2 moves it behind the queue and a worker.
"""

import argparse
import asyncio
import pathlib
import sys
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from warden.config import get_settings
from warden.core import events
from warden.core.loop import Budget, run_task
from warden.db import make_engine, make_session_factory
from warden.identity import broker
from warden.identity.jwt import load_keys
from warden.models import Evidence, User, Verdict
from warden.models import Task as TaskRow
from warden.plan.planner import ProviderPlanner
from warden.policy.engine import load_policy, never_readable
from warden.providers.factory import ProviderConfigError, build_provider_factory
from warden.sandbox.docker import Sandbox, SandboxProfile, discard_workspace_volume
from warden.telemetry import configure_logging
from warden.tools.sandboxed import build_publish_registry, build_registry
from warden.verify.reviewer import ProviderReviewer
from warden.verify.runner import Verifier

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKSPACE = REPO_ROOT / "examples" / "target-repo"
FAKE_SCRIPT = REPO_ROOT / "examples" / "demo-script.yaml"
POLICY = REPO_ROOT / "policies" / "default.yaml"

SPEC = "List the files in this repository and summarise what the project does."

# Deliberately low. The first real run of this task (2026-12-23, claude-opus-5-5 at effort
# `high`: planner, three agent calls, reviewer) cost $0.10; if a run gets near this ceiling
# something is wrong, and the ceiling is what turns that into a visible failure rather than an
# invoice.
DEMO_BUDGET = Budget(max_iterations=8, max_usd=Decimal("0.25"))


async def main(kind: str | None) -> int:
    settings = get_settings()
    if kind is not None:
        # The Makefile targets are explicit (demo-fake, demo); no flag means WARDEN_PROVIDER.
        settings = settings.model_copy(
            update={"warden_provider": kind, "warden_fallback_provider": ""}
        )
    try:
        provider = build_provider_factory(settings, fake_script=FAKE_SCRIPT)()
    except ProviderConfigError as exc:
        raise SystemExit(str(exc)) from None
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)

    async with session_factory() as session:
        # A demo user per run keeps the unique email constraint honest without needing
        # fixtures or a login flow, neither of which exists yet.
        user = User(email=f"demo-{uuid4()}@warden.local", password_hash="demo", role="user")
        session.add(user)
        await session.flush()

        task = TaskRow(
            idempotency_key=f"demo-{uuid4()}",
            user_id=user.id,
            spec=SPEC,
            target_repo=str(WORKSPACE),
        )
        session.add(task)
        await session.flush()

        policy = load_policy(POLICY)
        # Same requirement as the worker (ADR-025): the loop mints a per-call agent token
        # for every allowed tool call, so it needs a real signing key even for a one-off
        # demo run. Fails fast with `load_keys`'s own "run make keys" message if none exists.
        keys = load_keys()
        print(f"task {task.id}  provider={provider.name}  workspace={WORKSPACE}")
        print(f"policy {POLICY.name}  hash={policy.policy_hash[:12]}")

        # The same path the worker takes. A demo running tools on the host while the real
        # thing sandboxes them would be demonstrating something that does not ship.
        sandbox = await Sandbox.create(
            SandboxProfile(), WORKSPACE, task_id=str(task.id), exclude=never_readable(policy)
        )
        print(f"sandbox {sandbox.id[:12]}  image={SandboxProfile().image}\n")
        try:
            result = await run_task(
                session,
                task,
                provider,
                build_registry(sandbox),
                policy,
                keys=keys,
                workspace=WORKSPACE,
                budget=DEMO_BUDGET,
                verifier=Verifier(sandbox, WORKSPACE, exclude=never_readable(policy)),
                reviewer=ProviderReviewer(provider),
                planner=ProviderPlanner(provider),
                publisher=build_publish_registry(sandbox),
            )
            await session.commit()
        finally:
            await sandbox.destroy()
            await asyncio.to_thread(discard_workspace_volume, str(task.id))

        # Read back from the database rather than from memory: the point of the demo is
        # showing that the event log is what happened, not that the loop says so.
        recorded = await events.read_events(session, task.id)
        print("events recorded in the database:")
        for event in recorded:
            print(f"  {event.seq:>3}  {event.type:<20} {event.payload}")

        # The control plane's own checks (ADR-026), read back like the events above.
        evidence = await session.scalars(select(Evidence).where(Evidence.task_id == task.id))
        print("\nevidence collected by the verifier:")
        for row in evidence:
            print(f"  {row.kind:<6} {row.payload.get('status')}")

        # The independent reviewer's verdict (ADR-010): what a model said, not what the
        # control plane decided. The status below is the control plane's.
        verdict = await session.scalar(select(Verdict).where(Verdict.task_id == task.id))
        if verdict is not None:
            note = f" malformed: {verdict.malformed_reason}" if verdict.malformed_reason else ""
            print(f"\nreviewer   passed={verdict.passed} findings={verdict.findings}{note}")

        print(f"\nstatus     {result.status}")
        print(f"iterations {result.iterations}")
        print(f"cost       ${result.cost_usd}")
        if result.summary:
            # Model text. Redacted before the cut: a cut token no longer matches its pattern.
            print(f"summary    {broker.redact(result.summary.strip())[:500]}")
        if result.reason:
            print(f"reason     {broker.redact(result.reason)}")

    await engine.dispose()
    return 0 if result.status == "SUCCEEDED" else 1


if __name__ == "__main__":
    # stderr: stdout is the program's result. Here and not in main(), so importing it and
    # calling main() never rewires the caller's logging.
    configure_logging(stream=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["fake", "anthropic"], default=None)
    sys.exit(asyncio.run(main(parser.parse_args().provider)))
