import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DiffPanel } from "./DiffPanel";

// verify/runner.py::DiffEvidence, with a removed line that itself starts with "--".
const DIFF = {
  kind: "diff",
  created_at: "2026-01-01T00:00:00Z",
  payload: {
    kind: "diff",
    status: "ok",
    files: [{ path: "q.sql", change: "modified", additions: 1, deletions: 1, binary: false, sha256: "x" }],
    files_changed: 1,
    additions: 1,
    deletions: 1,
    patch: "--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n select 1;\n--- old comment\n+-- new comment\n",
    patch_truncated: false,
    error: null,
  },
};

function serve(body: unknown, status = 200) {
  vi.mocked(fetch).mockImplementation(async () => new Response(JSON.stringify(body), { status }));
}

function renderPanel(live = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DiffPanel taskPath="t1" live={live} />
    </QueryClientProvider>,
  );
}

describe("DiffPanel", () => {
  beforeEach(() => vi.stubGlobal("fetch", vi.fn()));
  afterEach(() => vi.unstubAllGlobals());

  it("shows the files and the verified patch with a gutter and colour", async () => {
    serve({ evidence: [DIFF] });
    renderPanel();

    const patch = await screen.findByLabelText("Patch");
    expect(screen.getByText("Verified")).toBeInTheDocument();
    expect(screen.getByText("q.sql")).toBeInTheDocument();
    expect(screen.getByText("Modified")).toBeInTheDocument();
    expect(patch).toHaveAttribute("tabindex", "0");
    const line = (text: string) => within(patch).getByText(text).parentElement!;
    expect(line("-- old comment").className).toContain("text-danger");
    expect(line("-- old comment").firstChild).toHaveTextContent("-");
    expect(line("-- new comment").className).toContain("text-ok");
    expect(line("-- new comment").firstChild).toHaveTextContent("+");
    // File headers are not additions or removals.
    expect(within(patch).getByText("+++ b/q.sql").parentElement!.className).toContain("text-fg-muted");
  });

  it("says the diff is not there yet while the task runs", async () => {
    serve({ evidence: [] });
    renderPanel(true);
    expect(await screen.findByText("No diff yet.")).toBeInTheDocument();
  });

  it("says the task ended before verification", async () => {
    serve({ evidence: [] });
    renderPanel(false);
    expect(await screen.findByText("No diff was collected.")).toBeInTheDocument();
  });

  it("shows why the diff could not be collected, without calling it verified", async () => {
    serve({ evidence: [{ ...DIFF, payload: { kind: "diff", status: "error", error: "export too large" } }] });
    renderPanel();
    expect(await screen.findByRole("alert")).toHaveTextContent("export too large");
    expect(screen.queryByText("Verified")).not.toBeInTheDocument();
  });

  it("shows an error with a retry, and the scope on a 403", async () => {
    serve({ detail: "boom" }, 500);
    const view = renderPanel();
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    view.unmount();
    serve({ detail: "no" }, 403);
    renderPanel();
    expect(await screen.findByText("tasks:read")).toBeInTheDocument();
  });
});
