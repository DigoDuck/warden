import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Tasks } from "./Tasks";

const ID = "11111111-1111-1111-1111-111111111111";

function task(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    id: ID,
    status: "RUNNING",
    spec: "do something important",
    target_repo: null,
    created_at: "2026-01-01T12:00:00Z",
    started_at: null,
    finished_at: null,
    cost_usd: "0.125000",
    trace_id: null,
    escalated_from: null,
    ...overrides,
  };
}

const SUMMARY = { total: 9, by_status: { RUNNING: 2, FAILED: 3, SUCCEEDED: 4 } };

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

/** Answers both endpoints the page calls; a fresh Response each time (a body reads once). */
function serve(tasks: unknown[], { nextCursor = null as string | null, status = 200 } = {}) {
  vi.mocked(fetch).mockImplementation(async (input) =>
    String(input).includes("/tasks/summary")
      ? json(SUMMARY, status)
      : json({ tasks, next_cursor: nextCursor }, status),
  );
}

const listUrls = () =>
  vi
    .mocked(fetch)
    .mock.calls.map(([url]) => String(url))
    .filter((url) => !url.includes("/summary"));

function Location() {
  return <output data-testid="location">{useLocation().search}</output>;
}

function renderTasks(entry = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route
            path="/"
            element={
              <>
                <Tasks />
                <Location />
              </>
            }
          />
          <Route path="/tasks/:id" element={<h1>Task opened</h1>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Tasks", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("titles the page, offers one New task action and announces loading", () => {
    vi.mocked(fetch).mockReturnValue(new Promise(() => {}));
    renderTasks();
    expect(screen.getByRole("heading", { level: 1, name: "Tasks" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "New task" })).toHaveAttribute("href", "/tasks/new");
    expect(screen.getAllByText(/loading/i).length).toBeGreaterThan(0);
  });

  it("shows the status counts, zero for a status with no task", async () => {
    serve([task()]);
    renderTasks();
    const summary = await screen.findByRole("region", { name: /summary/i });
    const tile = (label: string) => within(summary).getByText(label).parentElement;
    expect(tile("Waiting for approval")).toHaveTextContent("0");
    expect(tile("Running")).toHaveTextContent("2");
    expect(tile("Failed")).toHaveTextContent("3");
    expect(tile("Succeeded")).toHaveTextContent("4");
    expect(tile("Total")).toHaveTextContent("9");
  });

  it("renders a row with status, repository, cost and a link to the task", async () => {
    serve([task({ status: "FAILED", target_repo: "acme/web" })]);
    renderTasks();
    const row = await screen.findByRole("row", { name: /do something important/i });
    expect(within(row).getByText("Failed")).toBeInTheDocument();
    expect(within(row).getByText("acme/web")).toBeInTheDocument();
    expect(within(row).getByText("$0.125")).toBeInTheDocument();
    expect(within(row).getByText("—")).toBeInTheDocument(); // no trace
    expect(within(row).getByRole("link", { name: "do something important" })).toHaveAttribute(
      "href",
      `/tasks/${ID}`,
    );
  });

  it("tells an escalation from the task it came from, which has the same text", async () => {
    serve([task({ id: "second", escalated_from: ID }), task()]);
    renderTasks();
    const link = await screen.findByRole("link", { name: /escalated from/i });
    expect(link).toHaveAttribute("href", `/tasks/${ID}`);
    expect(screen.getAllByRole("link", { name: /escalated from/i })).toHaveLength(1);
  });

  it("links a traced task to Jaeger in a new tab", async () => {
    serve([task({ trace_id: "abc123" })]);
    renderTasks();
    const link = await screen.findByRole("link", { name: "Trace" });
    expect(link).toHaveAttribute("href", "http://localhost:16686/trace/abc123");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("says there are no tasks yet", async () => {
    serve([]);
    renderTasks();
    expect(await screen.findByText("No tasks yet.")).toBeInTheDocument();
    // DESIGN.md: an empty state carries its action, besides the one in the header.
    expect(screen.getAllByRole("link", { name: "New task" })).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
  });

  it("says nothing matches the filters, and clears them", async () => {
    serve([]);
    renderTasks("/?q=zzz&status=FAILED");
    expect(await screen.findByText("No task matches these filters.")).toBeInTheDocument();
    expect(screen.getByLabelText("Search")).toHaveValue("zzz");
    expect(screen.getByLabelText("Status")).toHaveValue("FAILED");
    expect(listUrls()[0]).toContain("status=FAILED&q=zzz");

    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));

    expect(await screen.findByText("No tasks yet.")).toBeInTheDocument();
    expect(screen.getByLabelText("Search")).toHaveValue("");
    expect(screen.getByTestId("location")).toBeEmptyDOMElement();
  });

  it("debounces the search into the URL and keeps the status filter", async () => {
    serve([task()]);
    renderTasks("/?status=RUNNING");
    await screen.findByText("do something important");

    await userEvent.type(screen.getByLabelText("Search"), "a b&c");

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("?status=RUNNING&q=a+b%26c"),
    );
    await waitFor(() => expect(listUrls().at(-1)).toContain("status=RUNNING&q=a+b%26c"));
    // One request per settled search, not one per keystroke.
    expect(listUrls().filter((url) => url.includes("q="))).toHaveLength(1);
  });

  it("shows an error with a retry action", async () => {
    serve([], { status: 500 });
    renderTasks();
    expect(await screen.findByText(/could not load tasks/i)).toBeInTheDocument();

    serve([task()]);
    await userEvent.click(screen.getAllByRole("button", { name: "Try again" })[0]);
    expect(await screen.findByText("do something important")).toBeInTheDocument();
  });

  it("shows the forbidden state on a 403", async () => {
    serve([], { status: 403 });
    renderTasks();
    expect(await screen.findByText(/don't have permission/i)).toBeInTheDocument();
    expect(screen.getByText("tasks:read")).toBeInTheDocument();
    expect(screen.queryByLabelText("Search")).not.toBeInTheDocument();
  });

  it("loads the next page with its cursor", async () => {
    serve([task()], { nextCursor: "cursor-1" });
    renderTasks();
    await userEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await waitFor(() => expect(listUrls().at(-1)).toContain("cursor=cursor-1"));
  });

  it("lets a keyboard user open a task", async () => {
    serve([task()]);
    renderTasks();
    const link = await screen.findByRole("link", { name: "do something important" });
    link.focus();
    await userEvent.keyboard("{Enter}");
    expect(await screen.findByRole("heading", { name: "Task opened" })).toBeInTheDocument();
  });
});
