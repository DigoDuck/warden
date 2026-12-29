/** Shared by the tests that need a signed-in user behind `GET /me`. */
export const ADMIN = {
  id: "u-1",
  email: "ada@example.com",
  role: "admin",
  scopes: ["admin", "approvals:decide", "approvals:read", "audit:read", "policies:read", "tasks:read", "tasks:write", "users:manage"],
};

export const USER = {
  id: "u-2",
  email: "bob@example.com",
  role: "user",
  scopes: ["policies:read", "tasks:read", "tasks:write"],
};

export function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}
