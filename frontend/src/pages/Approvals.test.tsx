import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider } from "../components/ui";
import { Approvals } from "./Approvals";

const APPROVAL_ID = "22222222-2222-2222-2222-222222222222";
const TASK_ID = "11111111-1111-1111-1111-111111111111";

function approval(overrides: Record<string, unknown> = {}) {
  return {
    id: APPROVAL_ID,
    task_id: TASK_ID,
    tool: "github.open_pr",
    args_safe: {
      title: "Fix the timeout",
      body: "First line\nSecond line",
      branch_slug: "fix-the-timeout",
      paths: ["src/app.py"],
    },
    matched_rules: ["open-pr-needs-human"],
    reason: "opening a pull request is visible outside the control plane",
    status: "pending",
    requested_at: "2026-01-01T00:00:00Z",
    task_cost_usd: "0.120000",
    released_scopes: ["github:pr:open"],
    token_ttl_seconds: 120,
    is_publication: true,
    diff: { patch: "+new line\n", truncated: false, files_changed: 1, additions: 1, deletions: 0 },
    decided_at: null,
    decided_by_email: null,
    note: null,
    ...overrides,
  };
}

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

/** GETs answer by `status`; POSTs by `decide`. */
function serve(
  lists: Partial<Record<"pending" | "approved" | "rejected", () => unknown[]>>,
  decide: (url: string) => Response = () => json(approval({ status: "approved" })),
) {
  vi.mocked(fetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "http://test");
    if (init?.method === "POST") return decide(url.pathname);
    const status = url.searchParams.get("status") as "pending" | "approved" | "rejected";
    return json(lists[status]?.() ?? []);
  });
}

const posts = () => vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === "POST");

function renderApprovals(path = "/approvals") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ToastProvider>
        <MemoryRouter initialEntries={[path]}>
          <Approvals />
        </MemoryRouter>
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("Approvals", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows the decision, the facts and a link to the task", async () => {
    serve({ pending: () => [approval()] });
    renderApprovals();

    expect(await screen.findByRole("heading", { name: "github.open_pr" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Approvals" })).toBeInTheDocument();
    expect(screen.getByText("open-pr-needs-human")).toBeInTheDocument();
    expect(screen.getByText(/visible outside the control plane/)).toBeInTheDocument();
    expect(screen.getByText("$0.12")).toBeInTheDocument();
    expect(screen.getByText("github:pr:open")).toBeInTheDocument();
    expect(screen.getByText("120s")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: TASK_ID })).toHaveAttribute("href", `/tasks/${TASK_ID}`);
  });

  it("renders the pull request as text with real line breaks, JSON only behind Raw", async () => {
    serve({ pending: () => [approval()] });
    renderApprovals();

    const body = await screen.findByText("First line Second line");
    expect(body.textContent).toBe("First line\nSecond line");
    expect(screen.getByText("Fix the timeout")).toBeInTheDocument();
    expect(screen.getByText("Raw").closest("details")).not.toHaveAttribute("open");
    expect(screen.getByText("+new line", { exact: false })).toBeInTheDocument();
  });

  it("lists other calls' arguments by name and says the model wrote them", async () => {
    serve({
      pending: () => [
        approval({ tool: "run_command", args_safe: { cmd: "make deploy" }, is_publication: false, diff: null }),
      ],
    });
    renderApprovals();

    expect(await screen.findByText("make deploy")).toBeInTheDocument();
    expect(screen.getByText("cmd")).toBeInTheDocument();
    expect(screen.getByText(/^Generated/)).toBeInTheDocument();
    expect(screen.queryByText(/diff preview/i)).not.toBeInTheDocument();
  });

  it("says when the diff preview and the body are cut, and when there is no diff", async () => {
    serve({
      pending: () => [
        approval({
          args_safe: { title: "t", body: "long[truncated: 5000 chars]" },
          diff: { patch: "+a\n".repeat(100), truncated: true, files_changed: 1, additions: 100, deletions: 0 },
        }),
        approval({ id: "3", diff: null }),
      ],
    });
    renderApprovals();

    expect(await screen.findByText(/preview is cut/i)).toBeInTheDocument();
    expect(screen.getByText(/body is cut here/i)).toBeInTheDocument();
    expect(screen.getByText(/diff preview:/i).closest("details")).not.toHaveAttribute("open");
    expect(screen.getByText(/no diff preview/i)).toBeInTheDocument();
  });

  it("approves only after a confirmation that says what is released", async () => {
    let decided = false;
    serve({ pending: () => (decided ? [] : [approval()]) }, () => {
      decided = true;
      return json(approval({ status: "approved" }));
    });
    renderApprovals();

    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve this pull request?" });
    expect(dialog).toHaveAccessibleDescription(/github:pr:open.*120s/);
    expect(within(dialog).getByRole("button", { name: "Keep waiting" })).toHaveFocus();
    expect(posts()).toHaveLength(0);

    await userEvent.click(within(dialog).getByRole("button", { name: "Approve pull request" }));

    expect(await screen.findByText("No pending approvals.")).toBeInTheDocument();
    expect(screen.getByText("Approval recorded.")).toBeInTheDocument();
    expect(String(posts()[0]?.[0])).toContain(`/approvals/${APPROVAL_ID}/approve`);
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toEqual({ note: null });
  });

  it("requires a note to reject, then confirms that the task will be cancelled", async () => {
    serve({ pending: () => [approval()] });
    renderApprovals();

    await userEvent.click(await screen.findByRole("button", { name: "Reject" }));
    const note = screen.getByLabelText("Note");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(note).toBeInvalid();
    expect(note).toHaveAccessibleDescription(/a note is required to reject/i);
    expect(note).toHaveFocus();

    await userEvent.type(note, "not in this repository");
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    const dialog = screen.getByRole("dialog", { name: "Reject this pull request?" });
    expect(dialog).toHaveAccessibleDescription(/task ends as cancelled/i);
    await userEvent.click(within(dialog).getByRole("button", { name: "Reject pull request" }));

    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toEqual({ note: "not in this repository" });
  });

  it("says a rejected agent call lets the task continue", async () => {
    serve({ pending: () => [approval({ tool: "run_command", is_publication: false, diff: null })] });
    renderApprovals();

    await userEvent.type(await screen.findByLabelText("Note"), "no");
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));

    expect(screen.getByRole("dialog", { name: "Reject this run_command call?" })).toHaveAccessibleDescription(
      /does not run.*the task resumes/i,
    );
  });

  it("shows the API's 422 next to the note", async () => {
    serve({ pending: () => [approval()] }, () => json({ detail: "rejecting an approval requires a non-empty note" }, 422));
    renderApprovals();

    await userEvent.type(await screen.findByLabelText("Note"), "x");
    await userEvent.click(screen.getByRole("button", { name: "Reject" }));
    await userEvent.click(screen.getByRole("button", { name: "Reject pull request" }));

    await waitFor(() =>
      expect(screen.getByLabelText("Note")).toHaveAccessibleDescription(/requires a non-empty note/),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("keeps the 409 message after the card leaves the refetched list", async () => {
    let taken = false;
    serve({ pending: () => (taken ? [] : [approval()]) }, () => {
      taken = true;
      return json({ detail: "approval already decided" }, 409);
    });
    renderApprovals();

    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve pull request" }));

    expect(await screen.findByText("No pending approvals.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(/no longer pending.*was not recorded/i);
  });

  it("shows other decision failures on the card", async () => {
    serve({ pending: () => [approval()] }, () => json({ detail: "nope" }, 403));
    renderApprovals();

    await userEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve pull request" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("approvals:decide");
  });

  it("lists approved and rejected together, newest decision first", async () => {
    const decided = (over: Record<string, unknown>) =>
      approval({ diff: null, decided_by_email: "ana@warden.test", ...over });
    serve({
      approved: () => [decided({ id: "a", status: "approved", decided_at: "2026-01-02T00:00:00Z", note: "older" })],
      rejected: () => [decided({ id: "r", status: "rejected", decided_at: "2026-01-03T00:00:00Z", note: "newer" })],
    });
    renderApprovals("/approvals?view=history");

    const table = await screen.findByRole("table", { name: /decisions/i });
    const [, first, second] = within(table).getAllByRole("row");
    expect(first).toHaveTextContent(/Rejected.*ana@warden\.test.*newer/);
    expect(second).toHaveTextContent(/Approved.*ana@warden\.test.*older/);
    expect(screen.getByRole("link", { name: "History" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Pending" })).toHaveAttribute("href", "/approvals");
  });

  it("has empty, error and forbidden states", async () => {
    serve({});
    const empty = renderApprovals("/approvals?view=history");
    expect(await screen.findByText("No decisions yet.")).toBeInTheDocument();
    empty.unmount();

    vi.mocked(fetch).mockImplementation(async () => json("boom", 500));
    const failed = renderApprovals();
    expect(await screen.findByRole("button", { name: "Try again" })).toBeInTheDocument();
    failed.unmount();

    vi.mocked(fetch).mockImplementation(async () => json({ detail: "no" }, 403));
    renderApprovals();
    expect(await screen.findByText("approvals:read")).toBeInTheDocument();
  });
});
