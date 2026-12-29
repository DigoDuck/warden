"""A process that claims tasks and runs them.

Separate from the API on purpose: a long agent run must not hold a request open, and the
two scale for different reasons. Several workers can run at once, and `FOR UPDATE SKIP
LOCKED` in `queue.py` is what keeps them from fighting over the same row.

Crash recovery has no special path. A worker that dies simply stops extending its lease;
when the lease expires another worker claims the task and rebuilds the conversation from
the event log. Recovery is the normal claim path meeting a task that already has history.
"""

import argparse
import asyncio
import contextlib
import math
import os
import pathlib
import signal
import socket
import uuid
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import structlog
from docker.errors import DockerException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from warden import telemetry
from warden.config import Settings, get_settings
from warden.core import cancel, events, queue, spend
from warden.core.loop import (
    INTERNAL_ERROR_REASON_PREFIX,
    Budget,
    RunResult,
    fail_after_internal_error,
    run_task,
)
from warden.core.replay import ResumeState, rebuild
from warden.db import make_engine, make_session_factory
from warden.identity.jwt import KeyPair, load_keys
from warden.models import Task, TaskEvent
from warden.plan.planner import Planner, ProviderPlanner
from warden.policy.engine import DEFAULT_POLICY_FILE, Policy, load_policy, never_readable
from warden.providers.base import ModelProvider
from warden.providers.factory import (
    ProviderConfigError,
    build_provider_factory,
    model_tiers,
)
from warden.providers.router import (
    ModelTiers,
    Route,
    RoutedProvider,
    RoutingStrategy,
    choose_route,
)
from warden.sandbox.docker import (
    Sandbox,
    SandboxProfile,
    discard_workspace_volume,
    list_task_ids_with_workspace_volumes,
)
from warden.telemetry import configure_logging, get_logger
from warden.tools.registry import ToolRegistry
from warden.tools.sandboxed import build_publish_registry, build_registry
from warden.verify.reviewer import ProviderReviewer, Reviewer
from warden.verify.runner import EvidenceCollector, Verifier

# Named by hand: this module is the process entry point, so under `python -m` its
# `__name__` is "__main__", and one event would have two logger names.
log = get_logger("warden.core.worker")

# Where the first claim of a task keeps the id of its root span, next to `tasks.trace_id`
# (ADR-033). A later claim hangs its own `task.run` under it, which is how one task stays one trace.
ROOT_SPAN_KEY = "root_span_id"

HEARTBEAT_FRACTION = 0.4
IDLE_POLL_SECONDS = 1.0
# Fast on purpose, unlike the heartbeat: a lease is minutes long, but a cancelled task has
# to stop within a few seconds of the request, not within a fraction of the lease.
CANCEL_POLL_SECONDS = 1.0
# What a single poll from `_beat` or `_watch_cancel` may hit and survive: the connection
# dropping (OSError) or the database refusing one statement (SQLAlchemyError wraps asyncpg).
# Anything else is a bug and still propagates.
_TRANSIENT_DB_ERRORS = (OSError, SQLAlchemyError)

# States a task does not come back from. Only then is its workspace thrown away: a task
# merely between workers still needs whatever it changed before it was interrupted.
TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "BUDGET_EXCEEDED"})

# How often run_forever sweeps for orphaned workspace volumes, on top of the one sweep at
# worker start. Modest on purpose: an orphaned volume costs disk, not correctness (nothing
# reads it, nothing depends on it disappearing quickly), so there is no reason to check more
# often than a claim's own idle poll.
JANITOR_INTERVAL_SECONDS = 300.0
# The janitor's Docker calls can fail one more way: docker-py raises a bare DockerException,
# not an OSError, when the daemon cannot be reached at all (Docker Desktop restarting).
_JANITOR_TRANSIENT_ERRORS = (*_TRANSIENT_DB_ERRORS, DockerException)

# Resolved at import: touching the filesystem inside the async entry point would block the
# event loop, and these never change while the process runs.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
WORKSPACE = REPO_ROOT / "examples" / "target-repo"
POLICY_FILE = DEFAULT_POLICY_FILE
DEMO_SCRIPT = REPO_ROOT / "examples" / "demo-script.yaml"


# How many runs in a row may end in the last-resort guard before the worker stops claiming
# (ADR-035 D10). Three is a judgment call: one crash can be one task's own bad input, two can
# be a coincidence, three with no run ending normally in between is the same bug every time.
# ponytail: the count is per process and forgotten on restart; upgrade it when several
# workers or a supervisor exist.
MAX_CONSECUTIVE_CRASHES = 3


class CrashLoop(RuntimeError):
    """The worker's last-resort guard fired `MAX_CONSECUTIVE_CRASHES` times in a row.

    Raised by `Worker.run_once` instead of claiming a task: fail closed, so no caller that
    loops on `run_once` can keep spending on a bug that is already known to repeat.
    """


def worker_id() -> str:
    """Identifies the holder of a lease. Host and pid make a dead one recognisable."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _tightened_int(ceiling: int, value: Any) -> int:
    """`min(ceiling, value)`, but only when `value` is actually a usable positive int.
    Anything else keeps `ceiling`: a task-level budget only ever narrows a limit, never
    invents one out of garbage."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return ceiling
    return min(ceiling, value)


def _tightened_decimal(ceiling: Decimal, value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        return ceiling
    try:
        # str(value) first: Decimal(0.1) carries float's own binary imprecision
        # (0.1000000000000000055511151231257827021181583404541015625); Decimal(str(0.1))
        # does not. Cheap and exact for the int/str cases too.
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation:
        return ceiling
    if not parsed.is_finite() or parsed <= 0:
        return ceiling
    return min(ceiling, parsed)


def _tightened_seconds(ceiling: float | None, value: Any) -> float | None:
    """Like the other two, except `ceiling=None` means "unbounded", not "zero": a task
    deadline still tightens it, it just has nothing to be compared against."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ceiling
    try:
        parsed = float(value)
    except OverflowError:
        # An int too large for a float (JSONB keeps any numeric): no real deadline anyway.
        return ceiling
    if not math.isfinite(parsed) or parsed <= 0:
        return ceiling
    return parsed if ceiling is None else min(ceiling, parsed)


def ceiling_from_settings(settings: Settings) -> Budget:
    """The per-task ceiling of a worker started from the command line (ADR-038).

    Only `max_usd` comes from the environment (`WARDEN_TASK_MAX_USD`); iterations and the
    deadline keep the loop's own defaults, on purpose. A task's budget is merged into this
    one per claim (`merge_budget`) and can only narrow it.
    """
    return Budget(max_usd=settings.warden_task_max_usd)


def merge_budget(worker_ceiling: Budget, task_budget: object) -> Budget:
    """Tighten `worker_ceiling` with the per-task limits stored in `tasks.budget`.

    SECURITY RULE: `task_budget` reflects a value an API caller chose. `api.schemas
    .BudgetIn` validates it on the way in, but the column is JSONB and nothing at the
    database level stops other code from writing something else into it later, so this
    function is the one place that value gets to change what a run is allowed to spend.
    It therefore only ever narrows a field (`min()` of the two, or the worker's own value
    when the task did not set one), never widens one, and a value that fails to parse as a
    positive, finite number of the right shape is treated exactly like "the task did not
    set this field" instead of raising: a foreign write to this column, or a bug upstream,
    degrades to "no extra limit from the task" rather than taking the whole run down. The
    alternative (fail the task on a bad value) was rejected for the same reason `api`
    already returns 422 instead of 500 on a malformed body elsewhere in this project: a
    caller-shaped problem should not read as a control-plane crash. See ADR-021's addendum.
    """
    if not isinstance(task_budget, dict):
        return worker_ceiling

    return Budget(
        max_iterations=_tightened_int(
            worker_ceiling.max_iterations, task_budget.get("max_iterations")
        ),
        max_usd=_tightened_decimal(worker_ceiling.max_usd, task_budget.get("max_usd")),
        max_seconds=_tightened_seconds(worker_ceiling.max_seconds, task_budget.get("max_seconds")),
    )


async def _beat(
    session_factory: async_sessionmaker[AsyncSession],
    task_id: uuid.UUID,
    holder: str,
    lease_seconds: int,
) -> None:
    """Extend the lease while the task runs.

    On its own session: the run's transaction can stay open for a long time, and a
    heartbeat that could not commit until the run finished would defeat the point.
    """
    interval = max(1.0, lease_seconds * HEARTBEAT_FRACTION)
    while True:
        await asyncio.sleep(interval)
        try:
            async with session_factory() as session:
                alive = await queue.heartbeat(session, task_id, holder, lease_seconds=lease_seconds)
                await session.commit()
        except _TRANSIENT_DB_ERRORS as exc:
            log.warning("worker.heartbeat_failed", error_type=type(exc).__name__, error=str(exc))
            # One failed beat costs one interval; the lease is several intervals long. Dying
            # here instead would let `_run_once`'s `finally` re-raise the error, skip
            # `sandbox.destroy()` and take `run_forever` down over a blip.
            continue
        if not alive:
            # The task was reclaimed by someone else. Stop beating; the run will finish and
            # find it no longer owns the row.
            return


async def _watch_cancel(
    session_factory: async_sessionmaker[AsyncSession], task_id: uuid.UUID, sandbox: Sandbox
) -> None:
    """Kill the sandbox the moment a cancel is requested, instead of waiting for whatever
    deadline the in-flight command was given.

    A sibling to `_beat`, not folded into it, for the same reason it polls faster: the two
    exist to answer different questions on different clocks. `_beat` extends a lease that is
    minutes long; this has to notice within a few seconds. `core/loop.py::_check_stoppable`
    is what actually ends the *task* once it notices the marker; this only makes sure a long
    `run_command`/`run_tests` already in flight does not sit there until its own timeout
    before the loop gets a turn to check anything. Cancelled the same way `_beat` is, from
    `_run_once`'s `finally`, once the task has actually finished.
    """
    while True:
        await asyncio.sleep(CANCEL_POLL_SECONDS)
        try:
            async with session_factory() as session:
                requested = await cancel.is_requested(session, task_id)
        except _TRANSIENT_DB_ERRORS as exc:
            log.warning("worker.cancel_poll_failed", error_type=type(exc).__name__, error=str(exc))
            # Same reasoning as `_beat`: one bad poll costs one poll. A watcher that died
            # here would stop killing the sandbox for the rest of the run.
            continue
        if requested:
            await sandbox.kill_for_cancel()
            return


async def route_for(session: AsyncSession, task: Task, tiers: ModelTiers) -> Route | None:
    """The model choice for this claim (ADR-041). None when the task asked for no strategy.

    Decided by the first claim only. Every later one reads back what the first recorded, even
    when that is "no route": the conversation already belongs to the model that started it.
    """
    if task.routing_strategy is None:
        return None
    created = await session.scalar(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task.id, TaskEvent.type == events.TASK_CREATED)
        .limit(1)
    )
    if created is not None:
        recorded = created.get("route")
        return Route.model_validate(recorded) if recorded is not None else None
    return choose_route(
        # The CHECK on the column is what makes this cast true.
        cast(RoutingStrategy, task.routing_strategy),
        task.spec,
        tiers,
        escalation=task.escalated_from is not None,
    )


async def run_claimed_task(
    session: AsyncSession,
    task: Task,
    provider: ModelProvider,
    policy: Policy,
    workspace: pathlib.Path,
    registry: ToolRegistry,
    *,
    keys: KeyPair,
    budget: Budget | None = None,
    holder: str | None = None,
    verifier: EvidenceCollector | None = None,
    reviewer: Reviewer | None = None,
    publisher: ToolRegistry | None = None,
    planner: Planner | None = None,
    route: Route | None = None,
) -> RunResult:
    """Run a task from wherever it left off.

    A task with no prior events starts fresh; one with history resumes. The caller does not
    have to know which, and neither does the loop. `holder` fences every checkpoint the run
    makes (ADR-019): the `Worker` below passes its own id, so a run that outlives its lease
    stops with `LeaseLost` instead of writing over the next owner. `keys` signs the per-call
    agent tokens `core/loop.py` mints for every allowed tool call (ADR-025).
    """
    history = await events.read_events(session, task.id)
    resume: ResumeState | None = None
    if history:
        resume = rebuild(history)

    # One task, one trace (ADR-033), although a task is claimed more than once (after an
    # approval, after a crash) and each claim re-enters here. The first claim starts the trace
    # and records its ids on the task; every later claim opens a new `task.run` as a child of
    # that first root, so Jaeger shows the claims side by side in one trace.
    parent = telemetry.remote_parent(task.trace_id, task.state.get(ROOT_SPAN_KEY))
    with telemetry.span(
        "task.run",
        {"warden.task_id": str(task.id), "warden.resumed": resume is not None},
        context=parent,
    ) as run_span:
        ids = run_span.ids()
        if task.trace_id is None and ids is not None:
            # Committed by the run's first checkpoint, with everything else the claim wrote.
            # A claim that dies before it leaves no trace id, and the next one starts the trace.
            # A new dict, not an in-place edit: SQLAlchemy does not see a mutated JSONB value.
            task.trace_id = ids[0]
            task.state = {**task.state, ROOT_SPAN_KEY: ids[1]}
        log.info("task.started", resumed=resume is not None)

        result = await run_task(
            session,
            task,
            provider,
            registry,
            policy,
            keys=keys,
            workspace=workspace,
            budget=budget,
            resume=resume,
            holder=holder,
            verifier=verifier,
            reviewer=reviewer,
            publisher=publisher,
            planner=planner,
            route=route,
        )
        run_span.set(
            {
                "warden.status": result.status,
                "warden.iterations": result.iterations,
                "warden.cost_usd": result.cost_usd,
            }
        )
        log.info(
            "task.finished" if result.status in TERMINAL_STATUSES else "task.paused",
            status=result.status,
            iterations=result.iterations,
            cost_usd=str(result.cost_usd),
            reason=result.reason,
        )
        return result


async def discard_orphaned_workspace_volumes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Throw away every task-scoped workspace volume nothing will ever resume onto again.

    ADR-022's open item: cancelling a WAITING_APPROVAL task marks it CANCELLED with no
    worker behind it to run `Worker._run_once`'s own `finally`, so that task's volume is
    never discarded there. This is the only other place that ever calls
    `discard_workspace_volume`.

    Race safety: every candidate task's status is read in ONE query, up front, before this
    discards anything, and a task is only ever discarded if that single read already found it
    terminal (`TERMINAL_STATUSES`); a task with no row is left alone (see the loop below).
    Nothing in this state machine
    ever moves a task's status *out of* a terminal one (`core/queue.py`, `core/cancel.py` and
    `core/approvals.py` only ever move a row *into* one), so whatever this reads as terminal
    stays terminal forever — there is no later moment at which a volume this call decided to
    discard could still belong to a task that resumes onto it. A task read as QUEUED, RUNNING
    or WAITING_APPROVAL is left alone unconditionally: even a stale read only costs one more
    sweep before an already-terminal task's volume is noticed, never a live task's volume
    disappearing under it.
    """
    try:
        task_ids = await asyncio.to_thread(list_task_ids_with_workspace_volumes)
    except _JANITOR_TRANSIENT_ERRORS as exc:
        log.warning(
            "worker.janitor_failed",
            stage="list_volumes",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return
    if not task_ids:
        return

    uuids = []
    for task_id in task_ids:
        # Only Warden writes this label, but a hand-made volume must not take the worker down.
        try:
            uuids.append(uuid.UUID(task_id))
        except ValueError:
            log.debug("worker.janitor_foreign_volume", label=task_id)
    if not uuids:
        return

    try:
        async with session_factory() as session:
            rows = (
                await session.execute(select(Task.id, Task.status).where(Task.id.in_(uuids)))
            ).all()
    except _TRANSIENT_DB_ERRORS as exc:
        log.warning(
            "worker.janitor_failed",
            stage="read_statuses",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return

    status_by_id = {str(task_id): status for task_id, status in rows}
    for task_id in task_ids:
        # Only what this database itself sees as terminal. No row here is not "gone": one
        # Docker daemon serves every database on the machine (dev, each WARDEN_TEST_DB), so a
        # missing row is most likely another database's task, possibly paused and about to
        # resume onto this volume. Leaking the volume of a task deleted from this database
        # (nothing in Warden deletes tasks) is the cheaper mistake.
        if status_by_id.get(task_id) not in TERMINAL_STATUSES:
            continue
        try:
            await asyncio.to_thread(discard_workspace_volume, task_id)
        except _JANITOR_TRANSIENT_ERRORS as exc:
            log.warning(
                "worker.janitor_failed",
                stage="discard",
                error_type=type(exc).__name__,
                error=str(exc),
                # Not `task_id`: the janitor runs outside any task.
                volume_task_id=task_id,
            )


class Worker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        provider_factory: Callable[[], ModelProvider],
        policy: Policy,
        workspace: pathlib.Path,
        keys: KeyPair,
        *,
        lease_seconds: int = queue.DEFAULT_LEASE_SECONDS,
        budget: Budget | None = None,
        profile: SandboxProfile | None = None,
        keep_workspaces: bool = False,
        daily_spend_cap_usd: Decimal | None = None,
        tiers: ModelTiers | None = None,
    ) -> None:
        self._tiers = tiers or ModelTiers()
        self._daily_spend_cap_usd = daily_spend_cap_usd
        self._capped = False
        self._sessions = session_factory
        self._provider_factory = provider_factory
        self._policy = policy
        self._workspace = workspace
        # No `keys=None` bypass: every task this worker runs mints a per-call agent token
        # (ADR-025), so a worker with no signing key cannot exist, only one that fails to
        # start (`main()`'s `identity.load_keys()`, which already fails fast with a
        # "run make keys" message).
        self._keys = keys
        self._lease_seconds = lease_seconds
        self._budget = budget
        self._profile = profile or SandboxProfile()
        # Only the capability evals set this (evals/coding.py): the hidden acceptance test has
        # to run against the agent's final workspace, which this worker would otherwise throw
        # away the moment the task is terminal. Whoever sets it owns the volume and must
        # discard it; the janitor (`discard_orphaned_workspace_volumes`) is the backstop.
        self._keep_workspaces = keep_workspaces
        self.id = worker_id()
        self._stopping = asyncio.Event()
        self._consecutive_crashes = 0

    def _note_cap(self, capped: bool, spent: Decimal | None) -> None:
        """Say so once when the worker enters the capped state and once when it leaves it.

        Only on a transition: run_forever polls every second, and a line per poll would bury
        the log. This is where the user learns why queued tasks are not starting.
        """
        cap = self._daily_spend_cap_usd
        if capped and not self._capped:
            log.warning("worker.spend_cap_reached", spent_usd=str(spent), cap_usd=str(cap))
        elif not capped and self._capped:
            log.info("worker.spend_cap_cleared")
        self._capped = capped

    def stop(self) -> None:
        """Ask the worker to finish the current task and then exit."""
        self._stopping.set()

    async def run_once(self) -> RunResult | None:
        """Claim one task and run it. None means the queue was empty, the spend cap held the
        claim back, the database was briefly unreachable while claiming (see the `except` in
        `_run_once`), or the task is no longer ours: the lease was lost, or the guard found the
        task already terminal or parked. `run_forever` treats all of them the same way, an idle
        poll's worth of backoff before trying again, which is what turns a downed database (seen
        for real when Docker Desktop restarts) into a worker that keeps polling instead of one
        that dies.
        """
        # Bound here too, not only in main(): the evals and the tests drive run_once directly.
        with structlog.contextvars.bound_contextvars(worker_id=self.id):
            try:
                return await self._run_once()
            finally:
                # _run_once binds task_id after a claim; the next poll must not inherit it.
                structlog.contextvars.unbind_contextvars("task_id")

    async def _run_once(self) -> RunResult | None:
        # Fail closed (ADR-035 D10): checked before the claim, so the task after the third crash
        # is never touched and stays QUEUED for a human to look at. Here and not in
        # `run_forever` so that no caller looping on `run_once` can walk around it. The count
        # is never reset after a trip: only a new process starts from zero.
        if self._consecutive_crashes >= MAX_CONSECUTIVE_CRASHES:
            raise CrashLoop(
                f"the last {self._consecutive_crashes} runs in a row crashed; this worker is "
                "not claiming any more tasks and the queued ones stay queued; the "
                "tracebacks are above in this log"
            )
        try:
            async with self._sessions() as session:
                task = await queue.claim(
                    session,
                    self.id,
                    lease_seconds=self._lease_seconds,
                    daily_spend_cap_usd=self._daily_spend_cap_usd,
                )
                spent: Decimal | None = None
                # claim returns None both for an empty queue and for a capped one. Reading the
                # total again (same session, same window SQL) tells them apart for the log.
                if task is None and self._daily_spend_cap_usd is not None:
                    spent = await spend.spent_in_window(session)
                await session.commit()
        except _TRANSIENT_DB_ERRORS as exc:
            log.warning("worker.claim_failed", error_type=type(exc).__name__, error=str(exc))
            return None
        if self._daily_spend_cap_usd is not None:
            # A claim that returned a task counts as "not capped".
            self._note_cap(
                spent is not None and spend.cap_reached(spent, self._daily_spend_cap_usd), spent
            )
        if task is None:
            return None
        task_id = task.id
        # Before create_task: an asyncio task copies the context when it is created, so this
        # order is what gives the heartbeat's and the cancel poll's lines their task_id.
        structlog.contextvars.bind_contextvars(task_id=str(task_id))

        beat = asyncio.create_task(_beat(self._sessions, task_id, self.id, self._lease_seconds))
        # The workspace volume is named after the task, so a sandbox created here attaches
        # to whatever a previous worker left behind rather than starting from a fresh copy.
        # `Sandbox.create` also force-removes any container still labelled for this task
        # (sandbox/docker.py): a worker that was killed outright never runs this `finally`
        # block, so its container could otherwise sit there orphaned, possibly still running
        # a command against the volume this one is about to attach to.
        sandbox = await Sandbox.create(
            self._profile,
            self._workspace,
            task_id=str(task_id),
            # What a deny rule names never enters the container (ADR-018).
            exclude=never_readable(self._policy),
        )
        watcher = asyncio.create_task(_watch_cancel(self._sessions, task_id, sandbox))
        lease_lost = False
        try:
            async with self._sessions() as session:
                claimed = await session.get(Task, task_id)
                assert claimed is not None
                # `self._budget` is this worker's own ceiling (`None` means `run_task`'s
                # default, `Budget()`); `claimed.budget` is whatever the API caller asked
                # for on this one task. `merge_budget` decides which of the two wins per
                # field, and only ever in the caller's favour when it is stricter.
                budget = merge_budget(self._budget or Budget(), claimed.budget)
                # One provider for the task, built once: the agent's calls and the reviewer's
                # go through the same instance, which is also what keeps a scripted
                # FakeProvider's position consistent between the two (ADR-010).
                provider = self._provider_factory()
                try:
                    route = await route_for(session, claimed, self._tiers)
                    routed: ModelProvider = (
                        RoutedProvider(provider, route.model)
                        if route is not None and route.model is not None
                        else provider
                    )
                    result = await run_claimed_task(
                        session,
                        claimed,
                        routed,
                        self._policy,
                        self._workspace,
                        build_registry(sandbox),
                        keys=self._keys,
                        budget=budget,
                        holder=self.id,
                        # Seeded from the same directory and with the same exclusions as the
                        # sandbox itself, so the diff compares like with like (ADR-026).
                        verifier=Verifier(
                            sandbox, self._workspace, exclude=never_readable(self._policy)
                        ),
                        # Never the routed model: a cheaper judge would make a strategy look
                        # better than it is (ADR-041).
                        reviewer=ProviderReviewer(provider),
                        # The planner (ADR-031) works for the agent, so it runs on its model.
                        planner=ProviderPlanner(routed),
                        route=route,
                        # None when GitHub is not configured: no publication phase then.
                        publisher=build_publish_registry(sandbox),
                    )
                except queue.LeaseLost:
                    # Another worker already reclaimed this task. Every checkpoint fences
                    # its own commit (ADR-019), so nothing this run wrote after losing the
                    # lease survived; stop quietly rather than keep spending on a task that
                    # is no longer ours to finish, and let the `finally` below leave the
                    # workspace alone for whoever owns it now.
                    lease_lost = True
                    log.warning("task.lease_lost")
                    return None
                except Exception as exc:
                    # Last resort (ADR-035). Anything that escapes the loop and is not a
                    # lease loss (a bug, ScriptExhausted, an unpriced model, a database error)
                    # used to kill this process and leave the task RUNNING: once its lease
                    # expired the next worker reclaimed it and repeated a call that was
                    # already paid for. So close the task instead of dying.
                    #
                    # Why `Exception` and so broad: the point is every bug that fires after
                    # a paid call, which cannot be listed in advance. It stays loud, never
                    # silent: the traceback goes to the log, the reason names the exception
                    # type, the audit log and a FAILED task in the metrics keep it.
                    # Why only the type name in the reason: the message of an arbitrary
                    # exception can quote a path, a statement or tool output, and the reason
                    # is stored and shown; the full traceback is in the worker log.
                    # Why the rollback: the run's session holds half a step that was never
                    # checkpointed (ADR-034 residual 2); it must not ride along with the
                    # terminal state written by a fresh session.
                    # The re-raise rule: if closing the task fails with anything but
                    # LeaseLost, that error escapes this clause and the worker dies as it
                    # always did. A live worker that could not record the failure would
                    # reclaim the task after the lease and loop on a paid call.
                    log.error("task.crashed", error_type=type(exc).__name__, exc_info=True)
                    await session.rollback()
                    failed = await self._fail_after_crash(task_id, exc)
                    # Counted whether or not this worker still owned the task: a crash is a
                    # crash. Only a run that returns normally (below) clears the count, so
                    # crashes with a normal run in between never add up to a trip.
                    self._consecutive_crashes += 1
                    if failed is None:
                        # Someone else owns the task, or it is parked or already terminal:
                        # leave the workspace alone (a terminal task's volume is swept by
                        # the janitor, `discard_orphaned_workspace_volumes`).
                        lease_lost = True
                    return failed
                await session.commit()
                # Whatever the final status, the run reached its own end without an unhandled
                # exception: that is what breaks a streak of crashes.
                self._consecutive_crashes = 0
                return result
        finally:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            # The container always goes. The workspace only goes when the task is over: a
            # task between workers still needs what it changed before it was interrupted.
            await sandbox.destroy()
            if not lease_lost and not self._keep_workspaces:
                async with self._sessions() as session:
                    finished = await session.get(Task, task_id)
                    if finished is not None and finished.status in TERMINAL_STATUSES:
                        await asyncio.to_thread(discard_workspace_volume, str(task_id))

    async def _fail_after_crash(self, task_id: uuid.UUID, exc: Exception) -> RunResult | None:
        """Close a task whose run crashed, in a session of its own (the run's is unusable).
        None means it could not or should not be closed because the lease is gone. Every other
        error propagates on purpose: see the re-raise rule in `_run_once`."""
        reason = f"{INTERNAL_ERROR_REASON_PREFIX}{type(exc).__name__}; see the worker log"
        async with self._sessions() as session:
            try:
                return await fail_after_internal_error(session, task_id, self.id, reason=reason)
            except queue.LeaseLost:
                log.warning("task.lease_lost")
                return None

    async def run_forever(self) -> None:
        # Once at start (an orphan from before this process existed has been waiting
        # regardless), then every JANITOR_INTERVAL_SECONDS. A monotonic clock, not
        # wall-clock: immune to the system clock stepping backward or forward mid-run.
        await discard_orphaned_workspace_volumes(self._sessions)
        next_sweep = asyncio.get_running_loop().time() + JANITOR_INTERVAL_SECONDS

        while not self._stopping.is_set():
            result = await self.run_once()
            if result is None:
                # Polling, not LISTEN/NOTIFY. ponytail: a one second poll on a queue this
                # size costs nothing measurable; swap for LISTEN/NOTIFY if latency between
                # submission and pickup ever shows up in the metrics.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=IDLE_POLL_SECONDS)
            if asyncio.get_running_loop().time() >= next_sweep:
                await discard_orphaned_workspace_volumes(self._sessions)
                next_sweep = asyncio.get_running_loop().time() + JANITOR_INTERVAL_SECONDS


async def main() -> int:  # pragma: no cover - process entry point
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--script",
        type=pathlib.Path,
        default=None,
        help="Replays a FakeProvider YAML script instead of the demo one; "
        "only with WARDEN_PROVIDER=fake.",
    )
    # First needed by tests/test_durability.py: the default policy has no allow rule for a
    # long-running command, on purpose, and loosening it so a probe can run one would loosen
    # every other task along with it. Not a back door: `task.created` records the
    # `policy_hash` of whatever was loaded, so a run under another policy says so in its log.
    parser.add_argument(
        "--policy",
        type=pathlib.Path,
        default=POLICY_FILE,
        help="Policy YAML file to load instead of the default.",
    )
    args = parser.parse_args()
    # Before anything that can fail, so a refusal or a crash after this call is a redacted JSON
    # line. A settings error is raised by `configure_logging()` itself, before anything is
    # installed, and ends as pydantic's plain text. After argparse on purpose: --help and usage
    # errors stay plain text.
    configure_logging()

    settings = get_settings()
    # Provider checks come BEFORE load_keys, the tracing setup and the database: a paid worker
    # with a bad configuration must exit non-zero having touched nothing. --script is refused
    # with a real provider so a stray flag (or a test that passes it) can never start a worker
    # that spends money while believing it replays a script.
    if args.script is not None and settings.warden_provider != "fake":
        log.error(
            "worker.config_invalid",
            error="--script replays a FakeProvider script and needs WARDEN_PROVIDER=fake "
            f"(got {settings.warden_provider})",
        )
        return 1
    try:
        # resume_aware: every claim gets a fresh provider, and a resumed task (after an
        # approval or a crash) must continue the script, not replay it from step 0.
        provider_factory = build_provider_factory(
            settings, fake_script=args.script or DEMO_SCRIPT, resume_aware=True
        )
        tiers = model_tiers(settings)
    except ProviderConfigError as exc:
        log.error("worker.config_invalid", error=str(exc))
        return 1
    # Fails fast with `identity.jwt.load_keys`'s own "run make keys" message when no key has
    # been generated yet: a worker cannot run a single task without one to sign per-call
    # agent tokens with (ADR-025), so finding out at the first claim, mid-run, would be worse
    # than refusing to start at all.
    keys = load_keys(settings)
    # Export spans when OTEL_EXPORTER_OTLP_ENDPOINT is set, nothing otherwise. Never fatal: a
    # collector that is down costs a log line in the exporter's thread, not a task.
    tracing = telemetry.setup_tracing("warden-worker")
    engine = make_engine(settings.database_url)
    sessions = make_session_factory(engine)

    worker = Worker(
        sessions,
        provider_factory,
        load_policy(args.policy),
        WORKSPACE,
        keys,
        daily_spend_cap_usd=settings.warden_daily_spend_cap_usd,
        budget=ceiling_from_settings(settings),
        tiers=tiers,
    )
    # For the lines outside `run_once`: startup, the janitor, a crash and the shutdown.
    structlog.contextvars.bind_contextvars(worker_id=worker.id)

    loop = asyncio.get_running_loop()
    for signame in ("SIGINT", "SIGTERM"):
        with contextlib.suppress(AttributeError, NotImplementedError):
            loop.add_signal_handler(getattr(signal, signame), worker.stop)

    model = {"model": settings.warden_model} if settings.warden_provider != "fake" else {}
    if settings.warden_provider != "fake" and settings.warden_fallback_provider:
        model["fallback_provider"] = settings.warden_fallback_provider
        model["fallback_model"] = settings.warden_fallback_model
    if settings.warden_provider != "fake" and tiers.cheap:
        model["cheap_model"] = tiers.cheap
    log.info(
        "worker.started",
        provider=settings.warden_provider,
        spend_cap_usd=str(settings.warden_daily_spend_cap_usd),
        task_max_usd=str(settings.warden_task_max_usd),
        **model,
    )
    exit_code = 0
    try:
        await worker.run_forever()
    except KeyboardInterrupt:
        worker.stop()
    except CrashLoop as exc:
        # No traceback: each of the crashes already logged its own `task.crashed`.
        log.critical(
            "worker.crash_loop", consecutive_crashes=MAX_CONSECUTIVE_CRASHES, error=str(exc)
        )
        exit_code = 1
    except Exception as exc:
        # Must stay AFTER `CrashLoop`, itself a RuntimeError. What escaped the guard still
        # ends the process with code 1, but goes through the shutdown below, so the spans
        # are flushed.
        log.critical("worker.crashed", error_type=type(exc).__name__, exc_info=True)
        exit_code = 1
    log.info("worker.stopped")
    # The same shutdown on the way out of a trip: the spans of the crashed tasks are exactly
    # the ones worth flushing.
    await engine.dispose()
    if tracing is not None:
        # Flushes what the batch exporter still holds; bounded by the exporter's own timeout.
        tracing.shutdown()
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(main()))
