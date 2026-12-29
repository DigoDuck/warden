import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { Timeline } from "./Timeline";
import type { StreamedEvent } from "../hooks/useTaskEventStream";

// Payloads copied from what core/loop.py, core/approvals.py and core/cancel.py append.
let seq = 0;
function event(type: string, payload: Record<string, unknown> = {}): StreamedEvent {
  seq += 1;
  return { seq, type, payload, created_at: "2026-01-01T12:34:56Z" };
}

/** Renders one event on its own and returns its row. */
function row(type: string, payload: Record<string, unknown>) {
  render(<Timeline events={[event(type, payload)]} />, { wrapper: MemoryRouter });
  return within(screen.getAllByRole("listitem")[0]);
}

/** What a reader sees without opening anything: the row minus its closed details. */
function surface(): string {
  const copy = screen.getAllByRole("listitem")[0].cloneNode(true) as HTMLElement;
  copy.querySelectorAll("details").forEach((node) => node.remove());
  return copy.textContent ?? "";
}

const ARGS = { path: "src/app.py", content: "print(1)\n" };

describe("Timeline events", () => {
  it("shows an empty state when there are no events yet", () => {
    render(<Timeline events={[]} />, { wrapper: MemoryRouter });
    expect(screen.getByText("No events yet.")).toBeInTheDocument();
  });

  it("stamps every event with its time", () => {
    const item = row("cancel.requested", { outcome: "marked" });
    const time = item.getByText(/^\d{2}:34:56$/);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("datetime", "2026-01-01T12:34:56Z");
    expect(time.getAttribute("title")).toMatch(/2026/);
  });

  it("keeps the raw payload behind a Raw disclosure", async () => {
    const item = row("cancel.requested", { outcome: "marked" });
    expect(surface()).not.toContain("{");
    await userEvent.click(item.getByText("Raw"));
    expect(item.getByText(/"outcome": "marked"/)).toBeInTheDocument();
  });

  it("task.created", () => {
    const item = row("task.created", { spec: "fix it", policy_hash: "abc123def456" });
    expect(item.getByText("Task created")).toBeInTheDocument();
    expect(item.getByText("abc123def456")).toBeInTheDocument();
  });

  it("plan.recorded shows the plan as generated", () => {
    const item = row("plan.recorded", {
      cost_usd: "0.001000",
      plan: { steps: ["read app"], likely_files: ["src/app.py"], risks: ["empty"], tests_to_add: ["t"] },
    });
    expect(item.getByText("Generated")).toBeInTheDocument();
    expect(item.getByText("read app")).toBeInTheDocument();
    expect(item.queryByText("Verified")).not.toBeInTheDocument();
  });

  it("plan.recorded with a malformed answer says why", () => {
    row("plan.recorded", { cost_usd: "0.001000", malformed_reason: "no tool call" });
    expect(surface()).toContain("no tool call");
  });

  it.each(["plan.recorded", "model.called", "verify.verdict"])("%s says when a fallback answered, and why", (type) => {
    const item = row(type, {
      provider: "openai_compat",
      model: "qwen",
      fallback_from: "anthropic",
      fallback_reason: "OverloadedError 529: Overloaded",
    });
    expect(item.getByText("qwen")).toBeInTheDocument();
    expect(item.getByText(/Fallback from anthropic/)).toBeInTheDocument();
    expect(surface()).toContain("OverloadedError 529");
  });

  it("says nothing about a fallback when there was none", () => {
    row("model.called", { provider: "anthropic", model: "claude-x" });
    expect(surface()).not.toMatch(/fallback/i);
  });

  it("task.created says which model was chosen and why", () => {
    const item = row("task.created", {
      policy_hash: "h",
      route: { strategy: "capability_based", model: "claude-haiku-4-5", reason: "a simple code change", escalates: false },
    });
    expect(item.getByText("claude-haiku-4-5")).toBeInTheDocument();
    expect(surface()).toContain("a simple code change");
  });

  it("task.finished links to the attempt that follows", () => {
    const item = row("task.finished", { status: "FAILED", iterations: 1, cost_usd: "0", escalated_to: "abc" });
    expect(item.getByRole("link", { name: /escalated/i })).toHaveAttribute("href", "/tasks/abc");
  });

  it("iteration.started", () => {
    expect(row("iteration.started", { n: 2 }).getByText("Iteration 2 started")).toBeInTheDocument();
  });

  it("model.called shows model, tokens and cost, never the raw turn", () => {
    const item = row("model.called", {
      model: "claude-x",
      stop_reason: "tool_use",
      tokens_in: 1200,
      tokens_out: 34,
      cost_usd: "0.012000",
      raw_content: [{ type: "text", text: "secret reasoning" }],
    });
    expect(item.getByText("claude-x")).toBeInTheDocument();
    expect(item.getByText(/1,200 in/)).toBeInTheDocument();
    expect(item.getByText(/34 out/)).toBeInTheDocument();
    expect(item.getByText(/\$0\.012/)).toBeInTheDocument();
    expect(surface()).not.toContain("secret reasoning");
  });

  it("model.failed shows the purpose and the provider's error", () => {
    const item = row("model.failed", {
      purpose: "reviewer",
      provider: "anthropic",
      model: "claude-x",
      error_type: "overloaded",
      status_code: 529,
      detail: "try later",
      latency_ms: 2000,
      cost_usd: "0",
    });
    expect(item.getByText("Model call failed")).toBeInTheDocument();
    expect(surface()).toContain("reviewer");
    expect(surface()).toContain("overloaded");
    expect(surface()).toContain("HTTP 529");
    expect(item.getByText("try later")).toBeInTheDocument();
  });

  it("tool.requested shows each argument as text, marked as generated", () => {
    const item = row("tool.requested", { tool: "write_file", id: "c1", arguments: ARGS });
    expect(item.getByText("write_file")).toBeInTheDocument();
    expect(item.getByText("path")).toBeInTheDocument();
    expect(item.getByText("src/app.py")).toBeInTheDocument();
    expect(item.getByText("Generated")).toBeInTheDocument();
    expect(surface()).not.toContain('{"');
  });

  it("policy.decided puts the effect and the rule first", () => {
    const item = row("policy.decided", {
      tool: "run_command",
      id: "c1",
      effect: "deny",
      matched_rules: ["no-network"],
      policy_hash: "abc123def456",
      paths: [null, "src/a.py"],
    });
    expect(item.getByText("Denied")).toBeInTheDocument();
    expect(item.getByText("no-network").className).toContain("font-mono");
    expect(item.getByText("src/a.py")).toBeInTheDocument();
    expect(surface().indexOf("Denied")).toBeLessThan(surface().indexOf("run_command"));
  });

  it("policy.decided says when no rule matched", () => {
    const item = row("policy.decided", { tool: "x", effect: "deny", matched_rules: [], paths: [] });
    expect(item.getByText("No rule matched")).toBeInTheDocument();
  });

  it("tool.executed shows a failure's output on the surface", () => {
    row("tool.executed", {
      tool: "run_command",
      id: "c1",
      ok: false,
      effect: "deny",
      duration_ms: 12,
      output: "Refused by policy: no network.",
      is_error: true,
    });
    expect(surface()).toContain("Failed");
    expect(surface()).toContain("Refused by policy: no network.");
    expect(surface()).toContain("12ms");
  });

  it("tool.executed keeps a success's output behind a disclosure", () => {
    const item = row("tool.executed", {
      tool: "read_file",
      id: "c1",
      ok: true,
      effect: "allow",
      duration_ms: 5,
      output: "file body",
      is_error: false,
    });
    expect(surface()).toContain("Succeeded");
    expect(surface()).not.toContain("file body");
    expect(item.getByText("Output")).toBeInTheDocument();
  });

  it("tool.executed says when a reviewer rejected the call", () => {
    row("tool.executed", {
      tool: "github.open_pr",
      id: "publish-1",
      ok: false,
      effect: "rejected",
      duration_ms: 0,
      output: "publication rejected by a human reviewer: no",
      is_error: true,
      approval_id: "a1",
    });
    expect(surface()).toContain("Rejected by reviewer");
  });

  it("approval.requested, granted and rejected", () => {
    render(
      <Timeline
        events={[
          event("approval.requested", { approval_id: "a1", tool: "github.open_pr", id: "c1" }),
          event("approval.granted", { approval_id: "a1", id: "c1" }),
          event("approval.rejected", { approval_id: "a2", id: "c2", note: "too broad" }),
        ]}
      />,
    );
    expect(screen.getByText(/waiting for approval/i)).toBeInTheDocument();
    expect(screen.getByText("Approval granted")).toBeInTheDocument();
    expect(screen.getByText("Approval rejected")).toBeInTheDocument();
    expect(screen.getByText("too broad")).toBeInTheDocument();
  });

  it("cancel.requested", () => {
    expect(row("cancel.requested", { outcome: "cancelled" }).getByText("Cancel requested")).toBeInTheDocument();
  });

  it("verify.started shows the agent's summary as generated", () => {
    const item = row("verify.started", { summary: "fixed it", iterations: 3 });
    expect(item.getByText("fixed it")).toBeInTheDocument();
    expect(item.getByText("Generated")).toBeInTheDocument();
    expect(item.queryByText("Verified")).not.toBeInTheDocument();
  });

  it.each([
    ["tests", "passed", "Passed"],
    ["lint", "failed", "Failed"],
    ["types", "timeout", "Timed out"],
    ["diff", "ok", "Collected"],
  ])("verify.recorded %s %s is verified", (kind, status, label) => {
    const item = row("verify.recorded", { kind, status });
    expect(item.getByText(label)).toBeInTheDocument();
    expect(item.getByText("Verified")).toBeInTheDocument();
  });

  it.each([
    [{ passed: true, malformed: false }, "Approved"],
    [{ passed: false, malformed: false }, "Rejected"],
    [{ passed: false, malformed: true }, "Malformed verdict"],
  ])("verify.verdict %o is generated, never verified", (fields, label) => {
    const item = row("verify.verdict", { ...fields, cost_usd: "0.002000" });
    expect(item.getByText(label)).toBeInTheDocument();
    expect(item.getByText("Generated · independent reviewer")).toBeInTheDocument();
    expect(item.queryByText("Verified")).not.toBeInTheDocument();
  });

  it("publish.requested shows title, branch and files", () => {
    const item = row("publish.requested", {
      id: "publish-1",
      tool: "github.open_pr",
      arguments: { title: "Fix average", branch_slug: "fix-average", paths: ["src/app.py"], body: "**Verification**" },
    });
    expect(item.getByText("Fix average")).toBeInTheDocument();
    expect(item.getByText("fix-average")).toBeInTheDocument();
    expect(item.getByText("src/app.py")).toBeInTheDocument();
    expect(surface()).not.toContain("**Verification**");
  });

  it("publish.skipped says why", () => {
    const item = row("publish.skipped", { reason: "the diff evidence is unavailable" });
    expect(item.getByText("Pull request skipped")).toBeInTheDocument();
    expect(item.getByText("the diff evidence is unavailable")).toBeInTheDocument();
  });

  it("task.finished shows status, cost and reason", () => {
    const item = row("task.finished", {
      status: "FAILED",
      iterations: 2,
      cost_usd: "0.030000",
      reason: "the workspace changed after verification: refusing to publish what was not verified",
    });
    expect(item.getByText("Failed")).toBeInTheDocument();
    expect(item.getByText(/\$0\.03/)).toBeInTheDocument();
    expect(surface()).toContain("workspace changed after verification");
  });

  it("shows an unknown type as key and value, not JSON", () => {
    const item = row("something.new", { colour: "blue", list: ["a", "b"] });
    expect(item.getByText("something.new")).toBeInTheDocument();
    expect(item.getByText("colour")).toBeInTheDocument();
    expect(item.getByText("blue")).toBeInTheDocument();
    expect(surface()).not.toContain("{");
  });
});

describe("Timeline grouping", () => {
  const run = () => [
    event("task.created", { spec: "x", policy_hash: "h" }),
    event("plan.recorded", { cost_usd: "0", malformed_reason: "r" }),
    event("iteration.started", { n: 1 }),
    event("model.called", { model: "m" }),
    event("iteration.started", { n: 2 }),
    // A worker that died and resumed appends iteration.started with the same n.
    event("iteration.started", { n: 2 }),
    event("verify.started", { summary: "s", iterations: 2 }),
    event("verify.recorded", { kind: "diff", status: "ok" }),
    event("publish.requested", { arguments: {} }),
    event("policy.decided", { tool: "github.open_pr", effect: "require_approval" }),
    event("task.finished", { status: "SUCCEEDED" }),
  ];

  const toggle = (name: RegExp) => screen.getByRole("button", { name });

  it("groups by iteration, with setup, verification and publication apart, each with a count", () => {
    render(<Timeline events={run()} />, { wrapper: MemoryRouter });
    expect(screen.getAllByRole("button", { expanded: false }).map((b) => b.textContent)).toEqual([
      "Setup2 events",
      "Iteration 12 events",
      "Iteration 22 events",
      "Verification2 events",
    ]);
    expect(toggle(/publication/i)).toHaveTextContent("Publication3 events");
  });

  it("opens only the latest group, and any group on demand", async () => {
    render(<Timeline events={run()} />, { wrapper: MemoryRouter });
    expect(toggle(/publication/i)).toHaveAttribute("aria-expanded", "true");
    expect(screen.getAllByRole("listitem")).toHaveLength(3);

    await userEvent.click(toggle(/^setup/i));
    expect(screen.getByText("Task created")).toBeInTheDocument();
    await userEvent.click(toggle(/publication/i));
    expect(screen.getAllByRole("listitem")).toHaveLength(2);
  });

  it("follows the newest group as events arrive, keeping what the reader opened", async () => {
    const first = [event("task.created"), event("iteration.started", { n: 1 })];
    const view = render(<Timeline events={first} />, { wrapper: MemoryRouter });
    await userEvent.click(toggle(/^setup/i));

    view.rerender(<Timeline events={[...first, event("iteration.started", { n: 2 })]} />, { wrapper: MemoryRouter });

    expect(toggle(/iteration 2/i)).toHaveAttribute("aria-expanded", "true");
    expect(toggle(/iteration 1/i)).toHaveAttribute("aria-expanded", "false");
    expect(toggle(/^setup/i)).toHaveAttribute("aria-expanded", "true");
  });
});
