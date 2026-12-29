import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearToken, setToken } from "../api/token";
import { ToastProvider } from "../components/ui";
import { formatDateTime } from "../lib/format";
import { ADMIN, json } from "../test/session";
import { Users } from "./Users";

const CREATED = "2026-12-01T10:00:00Z";
const LOCKED_UNTIL = "2099-01-01T00:00:00Z";

function user(id: string, email: string, extra: Record<string, unknown> = {}) {
  return { id, email, role: "user", created_at: CREATED, disabled_at: null, locked_until: null, ...extra };
}

const LIST = [
  user("u-1", "ada@example.com", { role: "admin" }),
  user("u-2", "bob@example.com"),
  user("u-3", "cy@example.com", { role: "worker", disabled_at: CREATED }),
  user("u-4", "dee@example.com", { locked_until: LOCKED_UNTIL }),
  user("u-5", "eve@example.com", { locked_until: "2020-01-01T00:00:00Z" }),
];

type Answer = () => Response | Promise<Response>;

/** Answers by "METHOD /path"; GET /me and GET /users have defaults. */
function backend(routes: Record<string, Answer> = {}) {
  vi.mocked(fetch).mockImplementation(async (url, init) => {
    const key = `${init?.method ?? "GET"} ${String(url).replace("/api", "")}`;
    const answer = routes[key];
    if (answer) return answer();
    if (key === "GET /me") return json(ADMIN);
    if (key === "GET /users") return json(LIST);
    throw new Error(`unexpected request: ${key}`);
  });
}

/** The writes that reached the API, as [method, path, body]. */
function writes() {
  return vi
    .mocked(fetch)
    .mock.calls.filter(([, init]) => init?.method)
    .map(([url, init]) => [init!.method, String(url).replace("/api", ""), init!.body ? JSON.parse(String(init!.body)) : undefined]);
}

const listCalls = () => vi.mocked(fetch).mock.calls.filter(([url, init]) => url === "/api/users" && !init?.method).length;

function renderUsers() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter>
          <Users />
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

const row = async (email: string) => (await screen.findByRole("cell", { name: new RegExp(email) })).closest("tr")!;

describe("Users", () => {
  beforeEach(() => {
    setToken("t");
    vi.stubGlobal("fetch", vi.fn());
    backend();
  });

  afterEach(() => {
    clearToken();
    vi.unstubAllGlobals();
  });

  describe("list", () => {
    it("shows a loading state first", () => {
      vi.mocked(fetch).mockReturnValue(new Promise(() => {}));
      renderUsers();
      expect(screen.getByText("Loading…")).toBeInTheDocument();
    });

    it("shows role, status in words with an icon, and creation time", async () => {
      renderUsers();
      const bob = await row("bob@example.com");
      expect(within(bob).getByRole("combobox", { name: "Role for bob@example.com" })).toHaveValue("user");
      expect(bob).toHaveTextContent("Active");
      expect(bob).toHaveTextContent(formatDateTime(CREATED));
      expect(await row("cy@example.com")).toHaveTextContent("Disabled");
      const dee = await row("dee@example.com");
      expect(dee).toHaveTextContent(`Locked until ${formatDateTime(LOCKED_UNTIL)}`);
      expect(within(dee).getByText(/Locked until/).querySelector("svg")).not.toBeNull();
      // A lock that already ran out is not a lock.
      expect(await row("eve@example.com")).toHaveTextContent("Active");
      expect(document.title).toBe("Users · Warden");
    });

    it("marks the signed-in user's own row", async () => {
      renderUsers();
      await waitFor(async () => expect(await row("ada@example.com")).toHaveTextContent("(you)"));
      expect(await row("bob@example.com")).not.toHaveTextContent("(you)");
    });

    it("shows an empty state", async () => {
      backend({ "GET /users": () => json([]) });
      renderUsers();
      expect(await screen.findByText("No users yet.")).toBeInTheDocument();
    });

    it("shows the cause and retries on error", async () => {
      backend({ "GET /users": () => json({}, 500) });
      renderUsers();
      expect(await screen.findByRole("alert")).toHaveTextContent("Could not load users. (HTTP 500)");
      backend();
      await userEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(await row("bob@example.com")).toBeInTheDocument();
    });

    it("shows the missing scope on a 403 and offers nothing to do", async () => {
      backend({ "GET /users": () => json({ detail: "missing scope: users:manage" }, 403) });
      renderUsers();
      expect(await screen.findByText("users:manage")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "New user" })).not.toBeInTheDocument();
    });
  });

  describe("new user", () => {
    async function openForm() {
      renderUsers();
      await userEvent.click(await screen.findByRole("button", { name: "New user" }));
      expect(screen.getByLabelText("Email")).toHaveFocus();
    }

    async function fill(password = "a long enough secret") {
      await userEvent.type(screen.getByLabelText("Email"), "new@example.com");
      await userEvent.type(screen.getByLabelText("Password"), password);
      await userEvent.click(screen.getByRole("button", { name: "Create user" }));
    }

    it("says what each role can do", async () => {
      await openForm();
      const role = screen.getByLabelText("Role");
      expect(role).toHaveAccessibleDescription(/only read code/);
      await userEvent.selectOptions(role, "worker");
      expect(role).toHaveAccessibleDescription(/decides approvals/);
      await userEvent.selectOptions(role, "admin");
      expect(role).toHaveAccessibleDescription(/manages users/);
    });

    it.each(["short", "x".repeat(129)])("refuses a password of the wrong length before asking", async (password) => {
      await openForm();
      await fill(password);
      expect(screen.getByLabelText("Password")).toHaveAttribute("aria-invalid", "true");
      expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(/Use 12 to 128 characters\./);
      expect(writes()).toEqual([]);
    });

    it("creates the user, confirms, closes the form and refetches", async () => {
      backend({ "POST /users": () => json(user("u-9", "new@example.com"), 201) });
      await openForm();
      await userEvent.selectOptions(screen.getByLabelText("Role"), "worker");
      await fill();

      expect(await screen.findByText("User created.")).toBeInTheDocument();
      expect(writes()).toEqual([
        ["POST", "/users", { email: "new@example.com", password: "a long enough secret", role: "worker" }],
      ]);
      expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "New user" })).toHaveFocus();
      await waitFor(() => expect(listCalls()).toBe(2));
    });

    it("says a duplicate email next to the field", async () => {
      backend({ "POST /users": () => json({ detail: "a user with this email already exists" }, 409) });
      await openForm();
      await fill();
      await waitFor(() =>
        expect(screen.getByLabelText("Email")).toHaveAccessibleDescription("A user with this email already exists."),
      );
    });

    it("shows a 422 next to its field and other failures as an alert", async () => {
      backend({ "POST /users": () => json({ detail: [{ loc: ["body", "email"], msg: "bad address", type: "x" }] }, 422) });
      await openForm();
      await fill();
      await waitFor(() => expect(screen.getByLabelText("Email")).toHaveAccessibleDescription("bad address"));

      backend({ "POST /users": () => json({}, 500) });
      await userEvent.click(screen.getByRole("button", { name: "Create user" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("Could not create the user. (HTTP 500)");
    });

    it("closes on Cancel", async () => {
      await openForm();
      await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
    });
  });

  describe("changing a user", () => {
    async function chooseRole(email: string, role: string) {
      renderUsers();
      await userEvent.selectOptions(await screen.findByRole("combobox", { name: `Role for ${email}` }), role);
      return screen.getByRole("dialog");
    }

    async function open(button: string) {
      renderUsers();
      await userEvent.click(await screen.findByRole("button", { name: button }));
      return screen.getByRole("dialog");
    }

    it("confirms a role change, saying what it grants, then patches and refetches", async () => {
      backend({ "PATCH /users/u-2": () => json(user("u-2", "bob@example.com", { role: "worker" })) });
      const dialog = await chooseRole("bob@example.com", "worker");
      expect(dialog).toHaveAccessibleName("Change bob@example.com to worker?");
      expect(dialog).toHaveAccessibleDescription(/decides approvals.*Their current sessions end\./);
      expect(writes()).toEqual([]);

      await userEvent.click(within(dialog).getByRole("button", { name: "Change role" }));

      expect(await screen.findByText("Role changed.")).toBeInTheDocument();
      expect(writes()).toEqual([["PATCH", "/users/u-2", { role: "worker" }]]);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      await waitFor(() => expect(listCalls()).toBe(2));
    });

    it("keeps the current role when the change is cancelled", async () => {
      const dialog = await chooseRole("bob@example.com", "admin");
      await userEvent.click(within(dialog).getByRole("button", { name: "Keep user" }));
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(screen.getByRole("combobox", { name: "Role for bob@example.com" })).toHaveValue("user");
      expect(writes()).toEqual([]);
    });

    const lastAdmin = () => json({ detail: "this is the last active admin" }, 409);
    const LAST_ADMIN = "This is the last active admin. Promote another user first.";

    it("says why the last admin cannot be demoted", async () => {
      backend({ "PATCH /users/u-1": lastAdmin });
      const dialog = await chooseRole("ada@example.com", "user");
      await userEvent.click(within(dialog).getByRole("button", { name: "Change role" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(LAST_ADMIN);
    });

    it("says why the last admin cannot be disabled", async () => {
      backend({ "PATCH /users/u-1": lastAdmin });
      const dialog = await open("Disable ada@example.com");
      await userEvent.click(within(dialog).getByRole("button", { name: "Disable user" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(LAST_ADMIN);
    });

    it("disables after confirming, and shows other failures in the dialog", async () => {
      backend({ "PATCH /users/u-2": () => json({}, 500) });
      const dialog = await open("Disable bob@example.com");
      expect(dialog).toHaveAccessibleDescription("They are signed out and cannot sign in until enabled.");
      await userEvent.click(within(dialog).getByRole("button", { name: "Disable user" }));
      expect(await within(dialog).findByRole("alert")).toHaveTextContent("Could not disable the user. (HTTP 500)");

      backend({ "PATCH /users/u-2": () => json(user("u-2", "bob@example.com", { disabled_at: CREATED })) });
      await userEvent.click(within(dialog).getByRole("button", { name: "Disable user" }));
      expect(await screen.findByText("User disabled.")).toBeInTheDocument();
      expect(writes().at(-1)).toEqual(["PATCH", "/users/u-2", { disabled: true }]);
    });

    it("enables a disabled user after confirming", async () => {
      backend({ "PATCH /users/u-3": () => json(user("u-3", "cy@example.com")) });
      const dialog = await open("Enable cy@example.com");
      await userEvent.click(within(dialog).getByRole("button", { name: "Enable user" }));
      expect(await screen.findByText("User enabled.")).toBeInTheDocument();
      expect(writes()).toEqual([["PATCH", "/users/u-3", { disabled: false }]]);
    });

    it("validates a new password before sending it", async () => {
      backend({ "POST /users/u-2/password": () => new Response(null, { status: 204 }) });
      const dialog = await open("Reset password for bob@example.com");
      expect(dialog).toHaveAccessibleDescription(/Their current sessions end and any lock is cleared\./);
      const field = within(dialog).getByLabelText("New password");
      const confirm = within(dialog).getByRole("button", { name: "Reset password" });

      await userEvent.type(field, "short");
      await userEvent.click(confirm);
      expect(field).toHaveAttribute("aria-invalid", "true");
      expect(writes()).toEqual([]);

      await userEvent.clear(field);
      await userEvent.type(field, "a long enough secret{Enter}");
      expect(await screen.findByText("Password reset.")).toBeInTheDocument();
      expect(writes()).toEqual([["POST", "/users/u-2/password", { password: "a long enough secret" }]]);
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });
});
