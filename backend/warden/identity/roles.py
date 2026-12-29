"""What each role may ask the API for (ADR-039).

One column, three roles, each a superset of the one below. The same `users.role` is what
the policy reads as `user.role` (ADR-030): `worker` and `admin` may have code changed.
Splitting the policy role from the API role is the role-model decision of track 5.2.

A token carries the scopes its role had at login, so a role change has to revoke that
user's live tokens (`accounts.update_user`): this map alone changes nothing already issued.
"""

_USER = frozenset({"tasks:read", "tasks:write", "policies:read"})
# The operator of PRODUCT.md: decides approvals and reconstructs what happened afterwards.
# `audit:read` shows the whole trail, everyone's activity included.
_WORKER = _USER | {"approvals:read", "approvals:decide", "audit:read"}
# `admin` is the existing scope that lifts the per-user filter on tasks (ADR-020).
_ADMIN = _WORKER | {"users:manage", "admin"}

ROLE_SCOPES: dict[str, frozenset[str]] = {"user": _USER, "worker": _WORKER, "admin": _ADMIN}
