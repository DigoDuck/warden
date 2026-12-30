import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Approvals } from "../pages/Approvals";
import { SubmitTask } from "../pages/SubmitTask";
import { TaskDetail } from "../pages/TaskDetail";
import { Tasks } from "../pages/Tasks";
import { Users } from "../pages/Users";
import { clearToken, getToken, setToken } from "../api/token";
import { ADMIN, json, USER } from "../test/session";
import { AppShell, NAV_GROUPS } from "./AppShell";
import { ToastProvider } from "./ui";

function Broken(): never {
  throw new Error("boom");
}

const WORKER = { ...ADMIN, role: "worker", scopes: ADMIN.scopes.filter((s) => s !== "users:manage" && s !== "admin") };

/** `GET /me` answers `me`; every other call answers `rest`. */
function backend(me: unknown, rest: (url: string) => Promise<Response> = async () => json([])) {
  vi.mocked(fetch).mockImplementation(async (url) => (String(url).endsWith("/me") ? json(me) : rest(String(url))));
}

const calls = () => vi.mocked(fetch).mock.calls.map(([url]) => String(url));
const desktopNav = () => screen.getAllByRole("navigation", { name: "Main" }).at(-1)!;
const hrefs = (list: string) =>
  within(within(desktopNav()).getByRole("list", { name: list }))
    .getAllByRole("link")
    .map((a) => a.getAttribute("href"));

function renderShell() {
  client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/" element={<h1>Page A</h1>} />
            <Route path="/tasks/new" element={<h1>Page B</h1>} />
            <Route path="/metrics" element={<Broken />} />
          </Route>
          <Route path="/login" element={<h1>Login screen</h1>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

let client: QueryClient;

describe("AppShell", () => {
  beforeEach(() => {
    setToken("tok");
    vi.stubGlobal("fetch", vi.fn());
    backend(ADMIN);
  });

  afterEach(() => {
    clearToken();
    vi.unstubAllGlobals();
  });

  it('has "Skip to content" as the very first focusable element', async () => {
    renderShell();
    await userEvent.tab();
    expect(screen.getByRole("link", { name: /skip to content/i })).toHaveFocus();
  });

  it("moves focus to the new page's h1 after navigating", async () => {
    renderShell();
    // Two nav links share the same accessible name once (mobile summary + desktop nav both
    // render "New task"); the desktop one is what a keyboard/mouse user on a real
    // >=1024px screen would use, so it is picked by index rather than failing on ambiguity.
    const links = screen.getAllByRole("link", { name: "New task" });
    await userEvent.click(links[links.length - 1]);

    const heading = await screen.findByRole("heading", { name: "Page B" });
    expect(heading).toHaveFocus();
  });

  it("groups the navigation under visible labels, with New task outside them", async () => {
    renderShell();
    await within(desktopNav()).findByRole("link", { name: "Users" });
    expect(hrefs("Operate")).toEqual(["/", "/approvals"]);
    expect(hrefs("Govern")).toEqual(["/policies", "/audit", "/metrics", "/evals", "/users"]);
    expect(within(desktopNav()).getByRole("link", { name: "New task" })).toHaveAttribute("href", "/tasks/new");
    expect(within(desktopNav()).queryByRole("link", { name: "Settings" })).not.toBeInTheDocument();
    expect(NAV_GROUPS.map((g) => g.label)).toEqual(["Operate", "Govern"]);
  });

  it("offers a worker approvals and audit but not user management", async () => {
    backend(WORKER);
    renderShell();
    await within(desktopNav()).findByRole("link", { name: "Audit" });
    expect(hrefs("Govern")).toEqual(["/policies", "/audit", "/metrics", "/evals"]);
    expect(within(desktopNav()).getByRole("link", { name: "Approvals" })).toBeInTheDocument();
  });

  it("hides what a user role cannot open, and never polls approvals for them", async () => {
    backend(USER);
    renderShell();
    await screen.findAllByText("bob@example.com");
    expect(hrefs("Operate")).toEqual(["/"]);
    expect(hrefs("Govern")).toEqual(["/policies", "/metrics", "/evals"]);
    expect(calls().filter((url) => url.includes("/approvals"))).toEqual([]);
  });

  it("shows who is signed in, in the sidebar and in the small-screen menu", async () => {
    renderShell();
    const emails = await screen.findAllByText("ada@example.com");
    expect(emails).toHaveLength(2);
    expect(emails[0]).toHaveAttribute("title", "ada@example.com");
    expect(screen.getAllByText("admin")).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Sign out" })).toHaveLength(2);
  });

  it.each([
    ["succeeds", async () => new Response(null, { status: 204 })],
    ["answers 500", async () => json({}, 500)],
    ["cannot be sent", async () => Promise.reject(new TypeError("offline"))],
  ])("signs out when the logout request %s", async (_name, logout) => {
    backend(ADMIN, async (url) => (url.endsWith("/auth/logout") ? logout() : json([])));
    renderShell();
    await screen.findAllByText("ada@example.com");

    await userEvent.click(screen.getAllByRole("button", { name: "Sign out" }).at(-1)!);

    expect(await screen.findByRole("heading", { name: "Login screen" })).toBeInTheDocument();
    expect(getToken()).toBeNull();
    expect(client.getQueryCache().getAll()).toHaveLength(0);
    const [, init] = vi.mocked(fetch).mock.calls.find(([url]) => url === "/api/auth/logout")!;
    expect(init?.method).toBe("POST");
  });

  it("marks the current destination with aria-current", async () => {
    renderShell();
    for (const link of screen.getAllByRole("link", { name: "Tasks" })) {
      expect(link).toHaveAttribute("aria-current", "page");
    }
    for (const link of screen.getAllByRole("link", { name: "Metrics" })) {
      expect(link).not.toHaveAttribute("aria-current");
    }
  });

  it("keeps the sidebar when a page crashes, and recovers on the next route", async () => {
    // React logs caught render errors; this test causes one on purpose.
    vi.spyOn(console, "error").mockImplementation(() => {});
    renderShell();
    await userEvent.click(screen.getAllByRole("link", { name: "Metrics" }).at(-1)!);

    expect(screen.getByRole("alert")).toHaveTextContent("This page failed to render.");
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1 })).toHaveFocus();

    await userEvent.click(screen.getAllByRole("link", { name: "New task" }).at(-1)!);
    expect(screen.getByRole("heading", { name: "Page B" })).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    vi.mocked(console.error).mockRestore();
  });

  it("closes the mobile <details> menu after navigating to a new page", async () => {
    renderShell();
    const details = document.querySelector("details");
    const summary = details?.querySelector("summary");
    if (!details || !summary) {
      throw new Error("expected the mobile <details>/<summary> menu to be in the document");
    }

    await userEvent.click(summary); // opens the menu
    expect(details.open).toBe(true);

    const links = screen.getAllByRole("link", { name: "New task" });
    await userEvent.click(links[0]); // the mobile nav's own copy, inside <details>

    await waitFor(() => expect(details.open).toBe(false));
  });

  it("gives the pending-approvals badge its accessible name via visually-hidden text", async () => {
    backend(ADMIN, async () => json([{ id: "1" }, { id: "2" }]));
    renderShell();

    // Rendered twice (mobile menu copy + desktop nav copy of NavItems), same as every other
    // nav item's accessible name in this shell.
    const srTexts = await screen.findAllByText("2 pending approvals");
    expect(srTexts.length).toBeGreaterThan(0);
    for (const el of srTexts) expect(el).toHaveClass("sr-only");
    // The visible numeral is a sibling, hidden from assistive tech so its text is not read
    // a second time on top of the sr-only sentence above.
    expect(screen.getAllByText("2").some((el) => el.getAttribute("aria-hidden") === "true")).toBe(
      true,
    );
  });

  it.each([
    ["/", <Tasks />],
    ["/tasks/new", <SubmitTask />],
    ["/tasks/:id", <TaskDetail />],
    ["/approvals", <Approvals />],
    ["/users", <Users />],
  ])("renders exactly one main landmark on %s", (path, page) => {
    // Never resolves: every page stays in its first render, which is all this looks at.
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ToastProvider>
        <MemoryRouter initialEntries={[path.replace(":id", "abc")]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path={path} element={page} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ToastProvider>
      </QueryClientProvider>,
    );
    // AppShell owns <main id="main-content">; a page rendering its own <main> nests a
    // second main landmark inside it (invalid HTML, two "main" stops for a screen reader).
    expect(screen.getAllByRole("main")).toHaveLength(1);
  });
});
