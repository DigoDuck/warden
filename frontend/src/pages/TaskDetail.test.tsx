import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider } from "../components/ui/Toast";
import { TaskDetail } from "./TaskDetail";

const TASK_ID = "11111111-1111-1111-1111-111111111111";

function task(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    id: TASK_ID,
    status: "RUNNING",
    spec: "does something important",
    target_repo: "org/repo",
    created_at: "2026-01-01T00:00:00Z",
    started_at: "2026-01-01T00:00:01Z",
    finished_at: null,
    cost_usd: "0.120000",
    iterations: 3,
    ...overrides,
  };
}

function emptySseResponse(): Response {
  return new Response(new ReadableStream({ start: (c) => c.close() }), {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

/** Serves each URL its own queue of bodies, repeating the last one once it runs out. The
 * stream endpoint gets an empty SSE response by default (no events, connection stays
 * "open" from the hook's point of view since it never reads a done chunk... actually the
 * empty stream closes immediately, which is fine: the Timeline tab tests below only check
 * that the tab mounts and shows the "no events" message.
 */
function routeFetch(routes: Record<string, unknown[]>) {
  const served: Record<string, number> = {};
  vi.mocked(fetch).mockImplementation(async (input) => {
    const path = String(input).replace(/^\/api/, "").replace(/^http:\/\/localhost/, "");
    if (path.endsWith("/stream")) {
      return emptySseResponse();
    }
    const bodies = routes[path];
    if (!bodies) {
      return new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
    }
    const index = Math.min(served[path] ?? 0, bodies.length - 1);
    served[path] = index + 1;
    return new Response(JSON.stringify(bodies[index]), { status: 200 });
  });
}

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/tasks/:id" element={<TaskDetail />} />
          </Routes>
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("TaskDetail", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows a loading state, then title, status and metadata", async () => {
    routeFetch({
      [`/tasks/${TASK_ID}`]: [
        task({ spec: "Fix the average function\n\nDetails below.", finished_at: "2026-01-01T00:01:31Z", status: "SUCCEEDED" }),
      ],
    });
    renderAt(`/tasks/${TASK_ID}`);

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { level: 1, name: "Fix the average function" })).toBeInTheDocument();
    expect(document.title).toBe("Fix the average function · Warden");
    const meta = within(screen.getByRole("complementary", { name: "Task details" }));
    for (const value of ["Succeeded", TASK_ID, "org/repo", "1m 30s", "$0.12", "3"]) {
      expect(meta.getByText(value)).toBeInTheDocument();
    }
  });

  it("links the two attempts of an escalation and names the strategy", async () => {
    routeFetch({
      [`/tasks/${TASK_ID}`]: [
        task({
          routing_strategy: "cheap_first_escalate",
          experiment_id: "exp-1",
          escalated_from: "first-id",
          escalated_to: "second-id",
        }),
      ],
    });
    renderAt(`/tasks/${TASK_ID}`);
    const meta = within(await screen.findByRole("complementary", { name: "Task details" }));
    expect(meta.getByText("Cheap first, then escalate")).toBeInTheDocument();
    expect(meta.getByText("exp-1")).toBeInTheDocument();
    expect(meta.getByRole("link", { name: "first-id" })).toHaveAttribute("href", "/tasks/first-id");
    expect(meta.getByRole("link", { name: "second-id" })).toHaveAttribute("href", "/tasks/second-id");
  });

  it("says nothing about routing for a task that asked for none", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task()] });
    renderAt(`/tasks/${TASK_ID}`);
    const meta = within(await screen.findByRole("complementary", { name: "Task details" }));
    expect(meta.queryByText(/strategy|escalat|experiment/i)).not.toBeInTheDocument();
  });

  it("cuts a long title", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task({ spec: "a".repeat(200) })] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(`${"a".repeat(80)}…`);
  });

  it("names the missing scope on a 403", async () => {
    vi.mocked(fetch).mockImplementation(async () => new Response("{}", { status: 403 }));
    renderAt(`/tasks/${TASK_ID}`);
    expect(await screen.findByText("tasks:read")).toBeInTheDocument();
  });

  it("offers a retry when the task cannot be loaded", async () => {
    vi.mocked(fetch).mockImplementation(async () => new Response("{}", { status: 500 }));
    renderAt(`/tasks/${TASK_ID}`);
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("links to the task's trace in Jaeger when it has one", async () => {
    const traceId = "4bf92f3577b34da6a3ce929d0e0e4736";
    routeFetch({ [`/tasks/${TASK_ID}`]: [task({ trace_id: traceId })] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    const link = screen.getByRole("link", { name: "Open in Jaeger" });
    expect(link).toHaveAttribute("href", `http://localhost:16686/trace/${traceId}`);
    // Opens a different origin from the app: it must not get a handle back to this window.
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", expect.stringContaining("noopener"));
  });

  it("shows no trace link when the task has no trace", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task({ trace_id: null })] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    expect(screen.queryByRole("link", { name: "Open in Jaeger" })).not.toBeInTheDocument();
  });

  it("shows a not-found message for a missing task", async () => {
    routeFetch({});
    renderAt(`/tasks/${TASK_ID}`);
    expect(await screen.findByText("Task not found.")).toBeInTheDocument();
  });

  it("defaults to the Timeline tab so live events are visible without clicking", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task()] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    expect(screen.getByRole("tab", { name: "Timeline" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("No events yet.")).toBeInTheDocument();
  });

  it("opens the tab named in the URL, with a focusable panel", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task()] });
    renderAt(`/tasks/${TASK_ID}?tab=spec`);
    await screen.findAllByText("Running");

    expect(screen.getByRole("tab", { name: "Spec" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel")).toHaveAttribute("tabindex", "0");
    expect(within(screen.getByRole("tabpanel")).getByText("does something important")).toBeInTheDocument();
  });

  it("keeps the stream connected and the accumulated events intact when switching tabs away and back", async () => {
    // "cancel.requested" renders a fixed, payload-independent sentence in Timeline.tsx, an
    // easy marker to check for without needing to match a JSON-serialised default fallback.
    const streamedLine =
      'id: 1\nevent: cancel.requested\ndata: {"seq":1,"type":"cancel.requested","payload":{},"created_at":"2026-01-01T00:00:00Z"}\n\n';
    let streamCalls = 0;
    vi.mocked(fetch).mockImplementation(async (input) => {
      const path = String(input).replace(/^\/api/, "").replace(/^http:\/\/localhost/, "");
      if (path.endsWith("/stream")) {
        streamCalls += 1;
        // Never closes: an open connection that a tab switch must not tear down.
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(new TextEncoder().encode(streamedLine));
          },
        });
        return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      if (path === `/tasks/${TASK_ID}`) {
        return new Response(JSON.stringify(task()), { status: 200 });
      }
      return new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
    });

    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");
    expect(await screen.findByText("Cancel requested")).toBeInTheDocument();
    expect(streamCalls).toBe(1);

    await userEvent.click(screen.getByRole("tab", { name: "Spec" }));
    expect(await within(screen.getByRole("tabpanel")).findByText("does something important")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("tab", { name: "Timeline" }));
    // Still there without a re-fetch: the accumulated event survived the round trip through
    // another tab instead of being reloaded from seq 0.
    expect(screen.getByText("Cancel requested")).toBeInTheDocument();
    expect(streamCalls).toBe(1);
  });

  it("shows a retry action when the stream reports it cannot reconnect on its own", async () => {
    vi.mocked(fetch).mockImplementation(async (input) => {
      const path = String(input).replace(/^\/api/, "").replace(/^http:\/\/localhost/, "");
      if (path.endsWith("/stream")) {
        return new Response(null, { status: 404 });
      }
      if (path === `/tasks/${TASK_ID}`) {
        return new Response(JSON.stringify(task()), { status: 200 });
      }
      return new Response(JSON.stringify({ detail: "not found" }), { status: 404 });
    });

    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    expect(await screen.findByRole("button", { name: /try again/i })).toBeInTheDocument();
  });

  async function openCancelDialog() {
    await userEvent.click(screen.getByRole("button", { name: "Cancel task" }));
    return within(screen.getByRole("dialog", { name: "Cancel this task?" }));
  }

  const cancelCalls = () =>
    vi.mocked(fetch).mock.calls.filter(([input]) => String(input).endsWith("/cancel"));

  it("does not cancel when the dialog is declined", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task()] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    const dialog = await openCancelDialog();
    await userEvent.click(dialog.getByRole("button", { name: "Keep running" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(cancelCalls()).toHaveLength(0);
  });

  it.each([
    ["RUNNING", "RUNNING", "Cancel requested: the task will stop shortly"],
    ["QUEUED", "CANCELLED", "Task cancelled"],
  ])("cancels a %s task through the dialog and confirms with a toast", async (before, after, message) => {
    routeFetch({
      [`/tasks/${TASK_ID}`]: [task({ status: before })],
      [`/tasks/${TASK_ID}/cancel`]: [task({ status: after })],
    });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findByRole("button", { name: "Cancel task" });
    await waitFor(() => expect(screen.getByRole("button", { name: "Cancel task" })).toBeEnabled());

    const dialog = await openCancelDialog();
    await userEvent.click(dialog.getByRole("button", { name: "Cancel task" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(cancelCalls()).toHaveLength(1);
  });

  it("shows a failed cancel next to the header, not in a toast", async () => {
    routeFetch({ [`/tasks/${TASK_ID}`]: [task()] });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Running");

    const dialog = await openCancelDialog();
    await userEvent.click(dialog.getByRole("button", { name: "Cancel task" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Could not cancel the task");
  });

  it("keeps the coder's summary and the reviewer's verdict apart in the Decision tab", async () => {
    routeFetch({
      [`/tasks/${TASK_ID}`]: [
        task({
          status: "FAILED",
          summary: "fixed the bug",
          verdict: {
            passed: false,
            findings: ["ruff failed"],
            verifier: "independent",
            malformed_reason: null,
            model: "claude-opus-5-5",
            fallback_from: null,
            created_at: "2026-01-01T00:00:02Z",
          },
        }),
      ],
    });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Failed");

    await userEvent.click(screen.getByRole("tab", { name: "Decision" }));

    expect(await screen.findByText("fixed the bug")).toBeInTheDocument();
    expect(screen.getByText("Generated")).toBeInTheDocument();
    expect(screen.getByText("Generated · independent reviewer")).toBeInTheDocument();
    expect(screen.getByText("Rejected")).toBeInTheDocument();
    expect(screen.getByText("ruff failed")).toBeInTheDocument();
  });

  it("loads the Evidence tab from /evidence and marks what it shows as Verified", async () => {
    routeFetch({
      [`/tasks/${TASK_ID}`]: [task({ status: "SUCCEEDED" })],
      [`/tasks/${TASK_ID}/evidence`]: [
        {
          evidence: [
            {
              kind: "tests",
              created_at: "2026-01-01T00:00:00Z",
              payload: {
                kind: "tests",
                status: "passed",
                passed: true,
                commands: [
                  {
                    argv: ["python", "-m", "pytest", "-q"],
                    exit_code: 0,
                    output: "5 passed",
                    duration_ms: 900,
                  },
                ],
              },
            },
          ],
        },
      ],
    });
    renderAt(`/tasks/${TASK_ID}`);
    await screen.findAllByText("Succeeded");

    await userEvent.click(screen.getByRole("tab", { name: "Evidence" }));

    expect(await screen.findByText("5 passed")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Cost" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Diff" })).toBeInTheDocument();
    expect(screen.getByText("Verified")).toBeInTheDocument();
    expect(screen.getByText("Passed")).toBeInTheDocument();
  });

  describe("plan (Spec tab)", () => {
    const plan = {
      steps: ["ler src/app.py", "corrigir average()"],
      likely_files: ["src/app.py"],
      risks: ["lista vazia"],
      tests_to_add: ["average([]) levanta erro"],
    };

    it("shows the planner's plan on the Spec tab, marked as generated", async () => {
      routeFetch({ [`/tasks/${TASK_ID}`]: [task({ plan })] });
      renderAt(`/tasks/${TASK_ID}`);
      await screen.findAllByText("Running");

      await userEvent.click(screen.getByRole("tab", { name: "Spec" }));

      const section = (await screen.findByRole("region", { name: "Planner plan" })) as HTMLElement;
      expect(within(section).getByText("Generated")).toBeInTheDocument();
      for (const line of [...plan.steps, ...plan.likely_files, ...plan.risks, ...plan.tests_to_add]) {
        expect(within(section).getByText(line)).toBeInTheDocument();
      }
    });

    it("says there is no plan instead of showing an empty section", async () => {
      routeFetch({ [`/tasks/${TASK_ID}`]: [task({ plan: null })] });
      renderAt(`/tasks/${TASK_ID}`);
      await screen.findAllByText("Running");

      await userEvent.click(screen.getByRole("tab", { name: "Spec" }));

      expect(await within(screen.getByRole("tabpanel")).findByText("does something important")).toBeInTheDocument();
      expect(screen.getByText(/no plan for this task/i)).toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Planner plan" })).not.toBeInTheDocument();
    });
  });
});
