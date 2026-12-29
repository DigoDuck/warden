"""GET /policies and POST /policies/simulate: show the loaded policy and ask it "what if".

Read-only on purpose (briefing E4): the policy is a file under version control, and changing
what agents may do goes through a commit and a review, not through this API.

`api` holds no policy logic (briefing §10): both routes hand the request to the same
`Policy` object the worker builds from the same file, and return what it says.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from warden.api.deps import require_scope
from warden.api.schemas import PolicyOut, PolicyRuleOut, PolicySimulateIn
from warden.identity import Claims
from warden.policy.engine import Decision, Policy, PolicyContext, UserRef
from warden.policy.matchers import KNOWN_FIELDS

router = APIRouter(prefix="/policies", tags=["policies"])


def get_policy(request: Request) -> Policy:
    policy: Policy | None = request.app.state.policy
    if policy is None:
        raise HTTPException(503, "no policy loaded")
    return policy


PolicyDep = Annotated[Policy, Depends(get_policy)]
ReadScope = Annotated[Claims, Depends(require_scope("policies:read"))]


@router.get("", response_model=PolicyOut)
async def get_policies(policy: PolicyDep, claims: ReadScope) -> PolicyOut:
    return PolicyOut(
        default=policy.default.value,
        policy_hash=policy.policy_hash,
        rules=[
            PolicyRuleOut(
                id=rule.id,
                effect=rule.effect.value,
                reason=rule.reason,
                when=rule.when,
                scopes=rule.scopes,
            )
            for rule in policy.rules
        ],
        known_fields=sorted(KNOWN_FIELDS),
    )


@router.post("/simulate", response_model=Decision)
async def simulate(body: PolicySimulateIn, policy: PolicyDep, claims: ReadScope) -> Decision:
    """Judge one hypothetical call. `Policy.evaluate` is pure, so this decides nothing real:
    no token is minted, nothing runs, and no audit row is written.

    One context, one path. A real `apply_patch` touching several files is judged per path and
    folded with `policy.combine`; simulate each path to see that.
    """
    return policy.evaluate(
        PolicyContext(
            tool=body.tool, path=body.path, args=dict(body.args), user=UserRef(role=body.user_role)
        )
    )
