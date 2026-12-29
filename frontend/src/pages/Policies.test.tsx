import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Policies } from "./Policies";

const POLICY = {
  default: "deny",
  policy_hash: "abc123",
  known_fields: ["path", "tool", "user.role"],
  rules: [
    {
      id: "read-source",
      effect: "allow",
      reason: "reading is the job",
      when: { tool: ["read_file"], path: ["src/**", "**/*.md"] },
      scopes: ["repo:read"],
    },
    { id: "never-secrets", effect: "deny", reason: "secrets stay put", when: { tool: "*" }, scopes: [] },
    { id: "write", effect: "allow", reason: "workers write", when: { "user.role": "worker" }, scopes: [] },
  ],
};

const DECISION = {
  effect: "deny",
  matched_rules: ["never-secrets", "read-source"],
  reason: "secrets stay put",
  scopes: ["repo:read"],
  policy_hash: "abc123",
};

function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

/** GET /policies answers with `policy`; POST /policies/simulate with `simulate`. */
function mockApi(simulate: () => Response = () => reply(DECISION), policy: unknown = POLICY) {
  vi.mocked(fetch).mockImplementation(async (_url, init) =>
    init?.method === "POST" ? simulate() : reply(policy),
  );
}

function sentBody() {
  const post = vi.mocked(fetch).mock.calls.find(([, init]) => init?.method === "POST");
  return JSON.parse(String(post?.[1]?.body));
}

function renderPolicies() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Policies />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function options(input: HTMLElement) {
  const list = document.getElementById(input.getAttribute("list") ?? "");
  return Array.from(list?.querySelectorAll("option") ?? []).map((o) => o.getAttribute("value"));
}

describe("Policies", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows the default, the rule count, the hash and each rule's conditions", async () => {
    mockApi();
    renderPolicies();
    expect(screen.getByText("Loading…")).toBeInTheDocument();

    const row = await screen.findByRole("row", { name: /read-source/ });
    expect(row).toHaveTextContent("Allowed");
    expect(row).toHaveTextContent("tool: read_file");
    expect(row).toHaveTextContent("path: src/**, **/*.md");
    expect(row).toHaveTextContent("repo:read");
    expect(row).toHaveTextContent("reading is the job");
    expect(screen.getByText("Default effect").nextSibling).toHaveTextContent("Denied");
    expect(screen.getByText("Rules loaded").nextSibling).toHaveTextContent("3");
    expect(screen.getByText("abc123")).toBeInTheDocument();
    expect(screen.getByText(/most restrictive effect wins/i)).toBeInTheDocument();
    expect(document.title).toBe("Policies · Warden");
  });

  it("offers the tools and roles found in the rules", async () => {
    mockApi();
    renderPolicies();
    expect(options(await screen.findByLabelText("Tool"))).toEqual(["read_file"]);
    expect(options(screen.getByLabelText("User role"))).toEqual(["user", "worker"]);
  });

  it("simulates a call and shows the decision, with the matched rules highlighted", async () => {
    mockApi();
    renderPolicies();
    await userEvent.type(await screen.findByLabelText("Tool"), "read_file");
    await userEvent.type(screen.getByLabelText("Path (optional)"), ".env");
    await userEvent.type(screen.getByLabelText("User role"), "worker");
    await userEvent.click(screen.getByRole("button", { name: "Add argument" }));
    await userEvent.type(screen.getByLabelText("Argument 1 name"), "cmd");
    await userEvent.type(screen.getByLabelText("Argument 1 value"), "pytest -q");
    await userEvent.click(screen.getByRole("button", { name: "Simulate" }));

    await screen.findByText(/path is taken as written/i);
    const result = screen.getByRole("status", { name: "Simulation result" });
    expect(sentBody()).toEqual({
      tool: "read_file",
      path: ".env",
      user_role: "worker",
      args: { cmd: "pytest -q" },
    });
    expect(result).toHaveTextContent("Denied");
    expect(result).toHaveTextContent("secrets stay put");
    expect(result).toHaveTextContent("abc123");
    expect(result).toHaveTextContent(/path is taken as written/i);
    expect(within(result).getByRole("link", { name: "never-secrets" })).toHaveAttribute(
      "href",
      "#rule-never-secrets",
    );
    expect(document.getElementById("rule-never-secrets")).toHaveTextContent("Matched");
    expect(document.getElementById("rule-write")).not.toHaveTextContent("Matched");

    // A result never stays next to a context it was not computed for.
    await userEvent.type(screen.getByLabelText("Path (optional)"), "x");
    expect(screen.queryByText(/path is taken as written/i)).not.toBeInTheDocument();
  });

  it("says the default applied when no rule matched, and sends no path when empty", async () => {
    mockApi(() => reply({ ...DECISION, matched_rules: [], scopes: [], reason: "no rule matched" }));
    renderPolicies();
    await userEvent.type(await screen.findByLabelText("Tool"), "nope");
    await userEvent.type(screen.getByLabelText("User role"), "user{Enter}");
    const result = await screen.findByRole("status", { name: "Simulation result" });
    expect(await within(result).findByText("No rule matched; the default effect applied.")).toBeInTheDocument();
    expect(sentBody()).toEqual({ tool: "nope", path: null, user_role: "user", args: {} });
  });

  it("puts each 422 error next to its field", async () => {
    mockApi(() =>
      reply(
        {
          detail: [
            { loc: ["body", "tool"], msg: "Tool is too short", type: "x" },
            { loc: ["body", "user_role"], msg: "Role is too short", type: "x" },
            { loc: ["body", "args", "cmd"], msg: "Value is too long", type: "x" },
          ],
        },
        422,
      ),
    );
    renderPolicies();
    await userEvent.click(await screen.findByRole("button", { name: "Simulate" }));
    expect(await screen.findByText("Tool is too short")).toBeInTheDocument();
    expect(screen.getByLabelText("Tool")).toHaveAccessibleDescription("Tool is too short");
    expect(screen.getByLabelText("User role")).toHaveAccessibleDescription("Role is too short");
    expect(screen.getByRole("group", { name: "Arguments (optional)" })).toHaveAccessibleDescription(
      "cmd: Value is too long",
    );
  });

  it("refuses duplicate argument names instead of silently dropping one", async () => {
    mockApi();
    renderPolicies();
    const add = await screen.findByRole("button", { name: "Add argument" });
    await userEvent.click(add);
    await userEvent.click(add);
    await userEvent.type(screen.getByLabelText("Argument 1 name"), "cmd");
    await userEvent.type(screen.getByLabelText("Argument 2 name"), "cmd");
    await userEvent.click(screen.getByRole("button", { name: "Simulate" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Argument names must be unique.");
    expect(fetch).toHaveBeenCalledTimes(1);

    await userEvent.click(screen.getByRole("button", { name: "Remove argument 2" }));
    expect(screen.queryByLabelText("Argument 2 name")).not.toBeInTheDocument();
  });

  it("caps the arguments at what the API accepts", async () => {
    mockApi();
    renderPolicies();
    const add = await screen.findByRole("button", { name: "Add argument" });
    for (let i = 0; i < 32; i++) await userEvent.click(add);
    expect(add).toBeDisabled();
    expect(screen.getByLabelText("Argument 32 value")).toHaveAttribute("maxlength", "4096");
  });

  it("shows a failed simulation next to the form", async () => {
    mockApi(() => reply({}, 500));
    renderPolicies();
    await userEvent.click(await screen.findByRole("button", { name: "Simulate" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not simulate. (HTTP 500)");
  });

  it("shows an empty state when no rule is loaded", async () => {
    mockApi(undefined, { ...POLICY, rules: [] });
    renderPolicies();
    expect(await screen.findByText("No rules loaded.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Simulate" })).toBeInTheDocument();
  });

  it("shows the cause and retries on error", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(reply({}, 503)).mockResolvedValueOnce(reply(POLICY));
    renderPolicies();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the policy. (HTTP 503)");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("row", { name: /read-source/ })).toBeInTheDocument();
  });

  it("shows the forbidden state on a 403", async () => {
    vi.mocked(fetch).mockResolvedValue(reply({}, 403));
    renderPolicies();
    expect(await screen.findByText(/don't have permission/i)).toBeInTheDocument();
    expect(screen.getByText("policies:read")).toBeInTheDocument();
  });

  it("names the scope the 403 body asks for", async () => {
    vi.mocked(fetch).mockResolvedValue(reply({ detail: "missing scope: other:scope" }, 403));
    renderPolicies();
    expect(await screen.findByText("other:scope")).toBeInTheDocument();
  });
});
