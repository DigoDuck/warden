import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CostPanel } from "./CostPanel";

const group = (name: string, calls: number, tin: number, tout: number, cost: string, ms: number | null) => ({
  name,
  calls,
  tokens_in: tin,
  tokens_out: tout,
  cost_usd: cost,
  latency_ms: ms,
});

const COST = {
  calls: 3,
  tokens_in: 1350,
  tokens_out: 35,
  cost_usd: "0.035000",
  by_purpose: [group("agent", 2, 1300, 30, "0.030000", 1200), group("reviewer", 1, 50, 5, "0.005000", null)],
  by_model: [group("model-a", 3, 1350, 35, "0.035000", 1200)],
};

function serve(body: unknown, status = 200) {
  vi.mocked(fetch).mockImplementation(async () => new Response(JSON.stringify(body), { status }));
}

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CostPanel taskPath="t1" live={false} />
    </QueryClientProvider>,
  );
}

describe("CostPanel", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
  afterEach(() => vi.unstubAllGlobals());

  it("loads totals and both breakdowns from /cost", async () => {
    serve(COST);
    renderPanel();
    expect(screen.getByRole("status")).toHaveTextContent("Loading");

    const purpose = await screen.findByRole("table", { name: "Cost by purpose" });
    expect(String(vi.mocked(fetch).mock.calls[0][0])).toContain("/tasks/t1/cost");
    expect(screen.getByText("1,350", { selector: "p" })).toBeInTheDocument();
    expect(screen.getByText("$0.035", { selector: "p" })).toBeInTheDocument();
    const reviewer = within(purpose).getByRole("row", { name: /reviewer/ });
    expect(reviewer).toHaveTextContent("$0.005");
    expect(reviewer).toHaveTextContent("—");
    expect(within(screen.getByRole("table", { name: "Cost by model" })).getByText("model-a")).toBeInTheDocument();
  });

  it("is empty when no model was called", async () => {
    serve({ ...COST, calls: 0, by_purpose: [], by_model: [] });
    renderPanel();
    expect(await screen.findByText("No model calls yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows an error with a retry", async () => {
    serve({ detail: "boom" }, 500);
    renderPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the cost.");
    serve(COST);
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table", { name: "Cost by purpose" })).toBeInTheDocument();
  });

  it("names the missing scope on a 403", async () => {
    serve({ detail: "no" }, 403);
    renderPanel();
    expect(await screen.findByText("tasks:read")).toBeInTheDocument();
  });
});
