import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SubmitTask } from "./SubmitTask";

function renderPage() {
  const client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SubmitTask />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const TASK_OUT = {
  id: "11111111-1111-1111-1111-111111111111",
  status: "queued",
  spec: "do something",
  target_repo: null,
  created_at: "2026-01-01T00:00:00Z",
  started_at: null,
  finished_at: null,
  cost_usd: "0",
  iterations: 0,
};

describe("SubmitTask", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  async function fill(label: string, value: string) {
    await userEvent.type(screen.getByLabelText(label), value);
  }

  const submit = () => userEvent.click(screen.getByRole("button", { name: "Submit task" }));
  const sentBody = () => JSON.parse(String(vi.mocked(fetch).mock.calls[0][1]?.body));

  it("blocks an empty description, marks the field and focuses it", async () => {
    renderPage();
    await submit();

    const spec = screen.getByLabelText("Task description");
    expect(spec).toHaveAttribute("aria-invalid", "true");
    expect(spec).toHaveAccessibleDescription(/describe the task/i);
    expect(spec).toHaveFocus();
    expect(screen.getByRole("alert")).toHaveTextContent(/not created/i);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("omits budget when the three limits are empty", async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify(TASK_OUT), { status: 201 }));
    renderPage();
    await fill("Task description", "do something");
    await submit();

    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(sentBody()).not.toHaveProperty("budget");
  });

  it("sends only the limits that were filled, as numbers", async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify(TASK_OUT), { status: 201 }));
    renderPage();
    await fill("Task description", "do something");
    await fill("Max cost (USD)", "0.5");
    await fill("Max iterations", "1000");
    await submit();

    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(sentBody().budget).toEqual({ max_usd: 0.5, max_iterations: 1000 });
  });

  it.each([
    ["Max cost (USD)", "0"],
    ["Max cost (USD)", "abc"],
    ["Max iterations", "1.5"],
    ["Max iterations", "1001"],
    ["Max duration (seconds)", "86401"],
    ["Max duration (seconds)", "-1"],
  ])("refuses %s = %s without calling the API", async (label, value) => {
    renderPage();
    await fill("Task description", "do something");
    await fill(label, value);
    await submit();

    expect(screen.getByLabelText(label)).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText(label)).toHaveFocus();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("sends no strategy and no label unless they were chosen", async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify(TASK_OUT), { status: 201 }));
    renderPage();
    await fill("Task description", "do something");
    await submit();
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(sentBody()).toEqual({ spec: "do something" });
  });

  it("explains the strategy it is about to use, and sends it with the label", async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify(TASK_OUT), { status: 201 }));
    renderPage();
    await fill("Task description", "do something");
    const strategy = screen.getByLabelText("Model strategy");
    await userEvent.selectOptions(strategy, "Cheap first, then escalate");
    expect(strategy).toHaveAccessibleDescription(/second task/i);
    await fill("Experiment label", "routing-1");
    await submit();
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    expect(sentBody()).toMatchObject({ routing_strategy: "cheap_first_escalate", experiment_id: "routing-1" });
  });

  it("refuses a label the API would refuse", async () => {
    renderPage();
    await fill("Task description", "do something");
    await fill("Experiment label", "two words");
    await submit();
    expect(screen.getByLabelText("Experiment label")).toHaveAccessibleDescription(/letters, digits/i);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("submits the spec with a fresh Idempotency-Key header", async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify(TASK_OUT), { status: 201 }));

    renderPage();
    await userEvent.type(screen.getByLabelText("Task description"), "do something");
    await userEvent.click(screen.getByRole("button", { name: "Submit task" }));

    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const [url, init] = vi.mocked(fetch).mock.calls[0];
    expect(String(url)).toContain("/tasks");
    const headers = new Headers(init?.headers);
    expect(headers.get("Idempotency-Key")).toBeTruthy();
    expect(JSON.parse(String(init?.body))).toMatchObject({ spec: "do something" });
  });

  it("generates a different Idempotency-Key for each submission", async () => {
    // A fresh Response per call: a Response body can only be read once.
    vi.mocked(fetch).mockImplementation(async () => new Response(JSON.stringify(TASK_OUT), { status: 201 }));

    renderPage();
    await userEvent.type(screen.getByLabelText("Task description"), "do something");
    await userEvent.click(screen.getByRole("button", { name: "Submit task" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    await userEvent.click(screen.getByRole("button", { name: "Submit task" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));

    const [first, second] = vi.mocked(fetch).mock.calls.map(([, init]) =>
      new Headers(init?.headers).get("Idempotency-Key"),
    );
    expect(first).toBeTruthy();
    expect(second).not.toBe(first);
  });

  it("puts each of the server's 422 messages on its own field", async () => {
    vi.mocked(fetch).mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: [
            { type: "string_too_long", loc: ["body", "spec"], msg: "Spec is too long" },
            { type: "less_than_equal", loc: ["body", "budget", "max_seconds"], msg: "Too many seconds" },
            { type: "missing", loc: ["header", "Idempotency-Key"], msg: "Field required" },
          ],
        }),
        { status: 422 },
      ),
    );

    renderPage();
    await fill("Task description", "do something");
    await submit();

    await waitFor(() =>
      expect(screen.getByLabelText("Task description")).toHaveAccessibleDescription(/spec is too long/i),
    );
    expect(screen.getByLabelText("Max duration (seconds)")).toHaveAccessibleDescription(/too many seconds/i);
    // A message with no field of its own is still shown.
    expect(screen.getByRole("alert")).toHaveTextContent("Field required");
  });

  it("explains a submission refused by the spend cap", async () => {
    vi.mocked(fetch).mockResolvedValue(
      new Response(
        JSON.stringify({
          detail: "spend cap for the last 24 hours reached; the task was not created",
        }),
        { status: 429 },
      ),
    );

    renderPage();
    await userEvent.type(screen.getByLabelText("Task description"), "do something");
    await userEvent.click(screen.getByRole("button", { name: "Submit task" }));

    expect(
      await screen.findByText(/spend cap for the last 24 hours was reached/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/could not submit/i)).not.toBeInTheDocument();
  });
});
