import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Approvals } from "../pages/Approvals";
import { Settings } from "../pages/Settings";
import { SubmitTask } from "../pages/SubmitTask";
import { TaskDetail } from "../pages/TaskDetail";
import { Tasks } from "../pages/Tasks";
import { AppShell, NAV_GROUPS } from "./AppShell";
import { ToastProvider } from "./ui";

function Broken(): never {
  throw new Error("boom");
}

function renderShell() {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/" element={<h1>Page A</h1>} />
            <Route path="/tasks/new" element={<h1>Page B</h1>} />
            <Route path="/metrics" element={<Broken />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("AppShell", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("[]", { status: 200 })));
  });

  afterEach(() => {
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

  it("groups the navigation under visible labels, with New task and Settings outside them", () => {
    renderShell();
    const nav = screen.getAllByRole("navigation", { name: "Main" }).at(-1)!;
    const operate = within(nav).getByRole("list", { name: "Operate" });
    expect(within(operate).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["/", "/approvals"]);
    const govern = within(nav).getByRole("list", { name: "Govern" });
    expect(within(govern).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["/policies", "/audit", "/metrics"]);
    expect(within(nav).getByRole("link", { name: "New task" })).toHaveAttribute("href", "/tasks/new");
    expect(within(nav).getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
    expect(NAV_GROUPS.map((g) => g.label)).toEqual(["Operate", "Govern"]);
  });

  it("marks the current destination with aria-current", () => {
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
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(new Response(JSON.stringify([{ id: "1" }, { id: "2" }]), { status: 200 })),
    );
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
    ["/settings", <Settings />],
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
