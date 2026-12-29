import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Audit } from "./Audit";

function entry(id: number, overrides: Record<string, unknown> = {}) {
  return {
    id,
    ts: "2026-12-20T10:00:00Z",
    actor_type: "user",
    actor_id: "u-1",
    action: "task.submitted",
    target_type: "task",
    target_id: `t-${id}`,
    details: { repo: "demo", attempts: 2 },
    prev_hash: `prev-${id}`,
    hash: `hash-${id}`,
    ...overrides,
  };
}

function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

const page = (entries: unknown[], next: number | null = null) => reply({ entries, next_before_id: next });

function urls() {
  return vi.mocked(fetch).mock.calls.map(([url]) => new URL(String(url), "http://x"));
}

function Where() {
  return <output data-testid="search">{useLocation().search}</output>;
}

function renderAudit(path = "/audit") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Audit />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Audit", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows a loading state, then the entries, linking task targets", async () => {
    vi.mocked(fetch).mockResolvedValue(
      page([entry(2), entry(1, { target_type: "issued_token", target_id: "jti-9" })]),
    );
    renderAudit();
    expect(screen.getByText("Loading…")).toBeInTheDocument();

    expect(await screen.findByRole("link", { name: "t-2" })).toHaveAttribute("href", "/tasks/t-2");
    expect(screen.getByText("jti-9").closest("a")).toBeNull();
    expect(screen.getAllByText("task.submitted")).toHaveLength(2);
    expect(document.title).toBe("Audit log · Warden");
    expect(screen.queryByRole("button", { name: "Load older" })).not.toBeInTheDocument();
  });

  it("expands a row to show the details and both hashes, raw JSON behind a disclosure", async () => {
    vi.mocked(fetch).mockResolvedValue(page([entry(7)]));
    renderAudit();
    const toggle = await screen.findByRole("button", { name: "Details of entry 7" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("hash-7")).not.toBeInTheDocument();

    await userEvent.click(toggle);

    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("repo").nextSibling).toHaveTextContent("demo");
    expect(screen.getByText("prev-7")).toBeInTheDocument();
    expect(screen.getByText("hash-7")).toBeInTheDocument();
    expect(screen.getByText("Raw").closest("details")).not.toHaveAttribute("open");
  });

  it("sends filters only on submit, with timezone-aware times, and keeps them in the URL", async () => {
    vi.mocked(fetch).mockImplementation(async () => page([entry(1)]));
    renderAudit();
    await screen.findByRole("link", { name: "t-1" });

    await userEvent.type(screen.getByLabelText("Action"), "task.submitted");
    await userEvent.type(screen.getByLabelText("Since"), "2026-12-01T08:30");
    await userEvent.type(screen.getByLabelText("Until"), "2026-12-02T08:30");
    expect(fetch).toHaveBeenCalledTimes(1);

    await userEvent.type(screen.getByLabelText("Actor id"), "u-1{Enter}");

    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    const sent = urls()[1].searchParams;
    expect(sent.get("action")).toBe("task.submitted");
    expect(sent.get("actor_id")).toBe("u-1");
    expect(sent.get("since")).toBe(new Date("2026-12-01T08:30").toISOString());
    // The whole minute the operator picked is included.
    expect(sent.get("until")).toBe(new Date("2026-12-02T08:30:59.999").toISOString());
    expect(screen.getByTestId("search")).toHaveTextContent("action=task.submitted");
    expect(screen.getByLabelText("Actor id")).toHaveFocus();
  });

  it("restores filters from the URL and clears them", async () => {
    vi.mocked(fetch).mockImplementation(async () => page([entry(1)]));
    const since = new Date("2026-12-01T08:30").toISOString();
    renderAudit(`/audit?target_type=task&target_id=t-1&since=${encodeURIComponent(since)}`);
    await screen.findByRole("link", { name: "t-1" });
    expect(screen.getByLabelText("Target type")).toHaveValue("task");
    expect(screen.getByLabelText("Since")).toHaveValue("2026-12-01T08:30");
    expect(urls()[0].searchParams.get("target_id")).toBe("t-1");

    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));

    await waitFor(() => expect(urls().at(-1)!.search).toBe(""));
    expect(screen.getByLabelText("Target type")).toHaveValue("");
    expect(screen.getByTestId("search")).toBeEmptyDOMElement();
  });

  it("loads older entries with the cursor the API returned", async () => {
    vi.mocked(fetch)
      .mockResolvedValueOnce(page([entry(3)], 3))
      .mockResolvedValueOnce(reply({}, 500))
      .mockResolvedValueOnce(page([entry(2)]));
    renderAudit();
    await userEvent.click(await screen.findByRole("button", { name: "Load older" }));

    // A failed page keeps what is already on screen.
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load older entries. (HTTP 500)");
    expect(screen.getByRole("link", { name: "t-3" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Load older" }));

    expect(await screen.findByRole("link", { name: "t-2" })).toBeInTheDocument();
    expect(urls()[2].searchParams.get("before_id")).toBe("3");
    expect(screen.queryByRole("button", { name: "Load older" })).not.toBeInTheDocument();
  });

  it("tells an empty trail apart from filters that match nothing", async () => {
    vi.mocked(fetch).mockImplementation(async () => page([]));
    const { unmount } = renderAudit();
    expect(await screen.findByText("No audit entries yet.")).toBeInTheDocument();
    unmount();

    renderAudit("/audit?action=nothing");
    expect(await screen.findByText("No entry matches these filters.")).toBeInTheDocument();
  });

  it("shows the cause and retries on error", async () => {
    vi.mocked(fetch).mockResolvedValueOnce(reply({}, 500)).mockResolvedValueOnce(page([entry(1)]));
    renderAudit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the audit log. (HTTP 500)");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("link", { name: "t-1" })).toBeInTheDocument();
  });

  it("shows the forbidden state on a 403", async () => {
    vi.mocked(fetch).mockResolvedValue(reply({}, 403));
    renderAudit();
    expect(await screen.findByText(/don't have permission/i)).toBeInTheDocument();
    expect(screen.getByText("audit:read")).toBeInTheDocument();
  });

  it("names the scope the 403 body asks for", async () => {
    vi.mocked(fetch).mockResolvedValue(reply({ detail: "missing scope: other:scope" }, 403));
    renderAudit();
    expect(await screen.findByText("other:scope")).toBeInTheDocument();
  });

  function mockVerify(result: () => Promise<Response>) {
    vi.mocked(fetch).mockImplementation(async (url) =>
      String(url).endsWith("/audit/verify") ? result() : page([entry(5)]),
    );
  }

  it("verifies the chain, showing progress and then the intact result", async () => {
    let finish: (r: Response) => void = () => {};
    mockVerify(() => new Promise((resolve) => (finish = resolve)));
    renderAudit();
    expect(screen.getByText(/cannot tell whether rows were deleted from the end/i)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Verify chain" }));
    expect(screen.getByRole("button", { name: "Verifying…" })).toBeDisabled();

    finish(reply({ ok: true, rows_checked: 1200, broken_row_id: null, reason: null }));
    expect(await screen.findByText("Chain intact · 1,200 rows checked")).toBeInTheDocument();
  });

  it("announces a broken chain and jumps to the broken row", async () => {
    mockVerify(async () => reply({ ok: false, rows_checked: 5, broken_row_id: 5, reason: "hash mismatch" }));
    renderAudit("/audit?action=task.submitted");
    await userEvent.click(screen.getByRole("button", { name: "Verify chain" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Chain broken at row #5: hash mismatch");

    await userEvent.click(within(alert).getByRole("button", { name: "Show row #5" }));

    // The other filters are dropped: they could hide the very row being looked for.
    await waitFor(() => expect(urls().at(-1)!.search).toBe("?before_id=6"));
    const toggle = await screen.findByRole("button", { name: "Details of entry 5" });
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle.closest("tr")).toHaveTextContent("Broken");
  });

  it("says so when the verification itself fails", async () => {
    mockVerify(async () => reply({}, 500));
    renderAudit();
    await userEvent.click(screen.getByRole("button", { name: "Verify chain" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not verify the chain. (HTTP 500)");
  });
});
