import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { json } from "../test/session";
import { EvalDetail } from "./EvalDetail";
import { Evals } from "./Evals";

const LISTED = {
  experiment_id: "routing-1",
  dataset: "coding_v1",
  rehearsal: false,
  finished: true,
  arms: 4,
  started_at: "2026-12-30T12:00:00Z",
  cost_total: "6.120000",
};

function arm(strategy: string, effort: string, overrides: Record<string, unknown> = {}) {
  return {
    strategy,
    effort,
    runs: 1,
    scored: 10,
    successes: 8,
    cost_per_task: "0.300000",
    cost_per_success: "0.400000",
    latency_p50_s: 70,
    escalation_rate: 0,
    review_share: 0.08,
    ...overrides,
  };
}

function result(strategy: string, effort: string, overrides: Record<string, unknown> = {}) {
  return {
    strategy,
    effort,
    state: "done",
    success: true,
    escalated: false,
    failure_category: null,
    cost_usd: "0.200000",
    detail: "",
    ...overrides,
  };
}

const DETAIL = {
  ...LISTED,
  provider: "anthropic",
  strong_model: "claude-opus-5-5",
  cheap_model: "claude-haiku-5-5",
  git_shas: ["abc1234"],
  compared: ["issue-01", "issue-02"],
  left_out: ["issue-03"],
  arms: [
    arm("frontier_always", "high"),
    arm("cheap_first_escalate", "high", { cost_per_success: "0.200000", escalation_rate: 0.4 }),
    arm("frontier_always", "medium", { successes: 0, cost_per_success: null }),
  ],
  reviewers: [
    { verifier: "independent", judged: 20, escaped_defects: 1, false_rejections: 2 },
    { verifier: "coder_self", judged: 20, escaped_defects: 3, false_rejections: 0 },
  ],
  items: [
    {
      item: "issue-01",
      results: [
        result("frontier_always", "high"),
        result("cheap_first_escalate", "high", { escalated: true }),
        result("frontier_always", "medium", { success: false, failure_category: "tests_fail" }),
      ],
    },
    {
      item: "issue-03",
      results: [result("frontier_always", "high", { state: "skipped", success: false, detail: "budget cap" })],
    },
  ],
};

function open(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/evals" element={<Evals />} />
          <Route path="/evals/:id" element={<EvalDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const answer = (body: unknown, status = 200) =>
  vi.mocked(fetch).mockImplementation(async () => json(body, status));

beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
afterEach(() => vi.unstubAllGlobals());

describe("Evals", () => {
  it("lists the experiments and tells a rehearsal from a measurement", async () => {
    answer([{ ...LISTED, experiment_id: "try-1", rehearsal: true, cost_total: "0.000000" }, LISTED]);
    open("/evals");

    const measured = await screen.findByRole("row", { name: /routing-1/ });
    expect(within(measured).getByRole("link", { name: "routing-1" })).toHaveAttribute("href", "/evals/routing-1");
    expect(within(measured).getByText("Measured")).toBeInTheDocument();
    expect(within(measured).getByText("$6.12")).toBeInTheDocument();
    expect(within(screen.getByRole("row", { name: /try-1/ })).getByText("Rehearsal")).toBeInTheDocument();
  });

  it("says when a run did not finish", async () => {
    answer([{ ...LISTED, finished: false }]);
    open("/evals");
    expect(await screen.findByText("Incomplete")).toBeInTheDocument();
  });

  it("says how to make the first one", async () => {
    answer([]);
    open("/evals");
    expect(await screen.findByText("No experiments yet.")).toBeInTheDocument();
    expect(screen.getByText(/make evals-experiment/)).toBeInTheDocument();
  });

  it("names the missing scope on a 403 and offers a retry on an error", async () => {
    answer({ detail: "missing scope: tasks:read" }, 403);
    const { unmount } = open("/evals");
    expect(await screen.findByText(/tasks:read/)).toBeInTheDocument();
    unmount();
    answer({}, 500);
    open("/evals");
    expect(await screen.findByRole("button", { name: /try again/i })).toBeInTheDocument();
  });
});

describe("EvalDetail", () => {
  it("compares the arms, with a bar as long as the cost of a success", async () => {
    answer(DETAIL);
    open("/evals/routing-1");

    const table = await screen.findByRole("table", { name: "Arms compared" });
    const strong = within(table).getByRole("row", { name: /Always the strongest.*high/ });
    expect(within(strong).getByText("8/10")).toBeInTheDocument();
    expect(within(strong).getByText("$0.40")).toBeInTheDocument();
    expect(within(strong).getByTestId("bar")).toHaveStyle({ width: "100%" });

    const cheap = within(table).getByRole("row", { name: /Cheap first/ });
    expect(within(cheap).getByTestId("bar")).toHaveStyle({ width: "50%" });
    expect(within(cheap).getByText("40%")).toBeInTheDocument();

    // No success has no price: a zero-length bar would read as "free".
    const none = within(table).getByRole("row", { name: /medium/ });
    expect(within(none).getByText("0/10")).toBeInTheDocument();
    expect(within(none).queryByTestId("bar")).not.toBeInTheDocument();
  });

  it("says what was compared, what was not, and how little that proves", async () => {
    answer(DETAIL);
    open("/evals/routing-1");
    expect(await screen.findByText("2 of 3")).toBeInTheDocument();
    expect(screen.getByText(/issue-03/, { selector: "p *, p" })).toBeInTheDocument();
    expect(screen.getByText(/one or two successes.*noise/i)).toBeInTheDocument();
  });

  it("warns that a rehearsal measures nothing", async () => {
    answer({ ...DETAIL, rehearsal: true, provider: "fake" });
    open("/evals/routing-1");
    expect(await screen.findByRole("note")).toHaveTextContent(/scripted.*measure nothing/i);
  });

  it("warns that a run did not finish, and only then", async () => {
    answer({ ...DETAIL, finished: false });
    const { unmount } = open("/evals/routing-1");
    expect(await screen.findByRole("note")).toHaveTextContent(/did not finish/i);
    unmount();
    answer(DETAIL);
    open("/evals/routing-1");
    await screen.findByRole("table", { name: "Arms compared" });
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("scores the two reviewers when both judged, and leaves the section out when not", async () => {
    answer(DETAIL);
    const { unmount } = open("/evals/routing-1");
    const table = await screen.findByRole("table", { name: "Reviewers compared" });
    const row = within(table).getByRole("row", { name: /The coder itself/ });
    expect(within(row).getAllByRole("cell").map((c) => c.textContent)).toEqual(["20", "3", "0"]);
    unmount();
    answer({ ...DETAIL, reviewers: [] });
    open("/evals/routing-1");
    await screen.findByRole("table", { name: "Arms compared" });
    expect(screen.queryByRole("table", { name: "Reviewers compared" })).not.toBeInTheDocument();
  });

  it("shows how each task ended in each arm", async () => {
    answer(DETAIL);
    open("/evals/routing-1");
    const table = await screen.findByRole("table", { name: "Results by task" });
    const first = within(table).getByRole("row", { name: /issue-01/ });
    const [strong, cheap, medium] = within(first).getAllByRole("cell");
    expect(strong).toHaveTextContent("Passed");
    expect(cheap).toHaveTextContent(/Passed.*escalated/i);
    expect(medium).toHaveTextContent(/Failed.*tests_fail/);
    const third = within(table).getByRole("row", { name: /issue-03/ });
    expect(within(third).getAllByRole("cell").map((c) => c.textContent)).toEqual([
      expect.stringMatching(/Skipped.*budget cap/),
      "—",
      "—",
    ]);
  });

  it("says an experiment does not exist instead of offering a retry", async () => {
    answer({ detail: "experiment not found" }, 404);
    open("/evals/nope");
    expect(await screen.findByText("Experiment not found.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /try again/i })).not.toBeInTheDocument();
  });
});
