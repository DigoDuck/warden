"""What the agent is told before it starts (ADR-043)."""

import pathlib
import uuid

from warden.core.loop import SYSTEM_PROMPT
from warden.policy.engine import Effect, PolicyContext, UserRef, load_policy
from warden.verify import runner

POLICY = pathlib.Path(__file__).parents[2] / "policies" / "default.yaml"


def test_the_agent_knows_the_checks_that_decide_and_may_run_them() -> None:
    """Code that worked was lost to a formatter nobody had mentioned. A check it is told about and
    then refused would be worse, so every command shown is one the default policy allows."""
    policy = load_policy(POLICY)
    commands = [" ".join(argv) for argv in (*runner.LINT_COMMANDS, *runner.TYPES_COMMANDS)]
    assert len(commands) == 3
    for command in commands:
        assert command in SYSTEM_PROMPT
        context = PolicyContext(
            tool="run_command",
            args={"cmd": command},
            path=None,
            user=UserRef(role="worker"),
            task_id=uuid.uuid4(),
        )
        assert policy.evaluate(context).effect is Effect.ALLOW
    assert "run_tests" in SYSTEM_PROMPT
