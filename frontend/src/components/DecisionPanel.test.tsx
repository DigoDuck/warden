import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { TaskOut } from "../api/types";
import { DecisionPanel } from "./DecisionPanel";

function task(overrides: Partial<TaskOut> = {}): TaskOut {
  return {
    id: "11111111-1111-1111-1111-111111111111",
    status: "SUCCEEDED",
    spec: "does something",
    target_repo: null,
    created_at: "2026-01-01T00:00:00Z",
    started_at: null,
    finished_at: null,
    cost_usd: "0.010000",
    iterations: 2,
    summary: null,
    verdict: null,
    ...overrides,
  };
}

const VERDICT = {
  passed: true,
  findings: [],
  verifier: "independent",
  malformed_reason: null,
  model: "claude-opus-5-5",
  fallback_from: null,
  created_at: "2026-01-01T00:00:00Z",
};

describe("DecisionPanel", () => {
  it("shows the coder's summary under a Generated badge, apart from the verdict", () => {
    render(<DecisionPanel task={task({ summary: "fixed the bug, all perfect" })} />);

    const summary = screen.getByRole("region", { name: /agent summary/i });
    expect(within(summary).getByText("fixed the bug, all perfect")).toBeInTheDocument();
    expect(within(summary).getByText("Generated")).toBeInTheDocument();
  });

  it("labels the verdict Generated too: a reviewer is a model, not a check", () => {
    render(<DecisionPanel task={task({ verdict: VERDICT })} />);

    const verdict = screen.getByRole("region", { name: /reviewer verdict/i });
    expect(within(verdict).getByText("Generated · independent reviewer")).toBeInTheDocument();
    expect(within(verdict).getByText("Approved")).toBeInTheDocument();
    expect(within(verdict).queryByText("Verified")).not.toBeInTheDocument();
    // And nothing on this tab claims to be verified: that word is for evidence only.
    expect(screen.queryByText("Verified")).not.toBeInTheDocument();
  });

  it("names the model that gave the verdict", () => {
    render(<DecisionPanel task={task({ verdict: VERDICT })} />);
    const verdict = screen.getByRole("region", { name: /reviewer verdict/i });
    expect(within(verdict).getByText("claude-opus-5-5")).toBeInTheDocument();
    expect(within(verdict).queryByText(/fallback/i)).not.toBeInTheDocument();
  });

  it("says when the verdict came from a fallback, on a rejection and on a malformed answer too", () => {
    const fallback = { model: "qwen", fallback_from: "anthropic" };
    const { rerender } = render(<DecisionPanel task={task({ verdict: { ...VERDICT, ...fallback, passed: false } })} />);
    expect(screen.getByText(/Fallback from anthropic/)).toBeInTheDocument();
    rerender(<DecisionPanel task={task({ verdict: { ...VERDICT, ...fallback, malformed_reason: "no call" } })} />);
    expect(screen.getByText(/Fallback from anthropic/)).toBeInTheDocument();
  });

  it("lists the findings of a rejecting verdict", () => {
    render(
      <DecisionPanel
        task={task({
          status: "FAILED",
          verdict: { ...VERDICT, passed: false, findings: ["None still breaks average()", "a test is missing"] },
        })}
      />,
    );

    const verdict = screen.getByRole("region", { name: /reviewer verdict/i });
    expect(within(verdict).getByText("Rejected")).toBeInTheDocument();
    const items = within(verdict).getAllByRole("listitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "None still breaks average()",
      "a test is missing",
    ]);
  });

  it("shows why a malformed verdict failed the task, and never calls it approved", () => {
    render(
      <DecisionPanel
        task={task({
          status: "FAILED",
          verdict: {
            ...VERDICT,
            passed: false,
            malformed_reason: "the reviewer did not call submit_verdict",
          },
        })}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      /malformed verdict.*the reviewer did not call submit_verdict/i,
    );
    expect(screen.queryByText("Approved")).not.toBeInTheDocument();
  });

  it("explains a FAILED task whose reviewer approved: the model cannot override a red check", () => {
    render(<DecisionPanel task={task({ status: "FAILED", verdict: VERDICT })} />);

    expect(screen.getByText(/reviewer approved/i)).toBeInTheDocument();
    expect(screen.getByText(/evidence tab/i)).toBeInTheDocument();
  });

  it("shows the control plane's decision as the final status", () => {
    render(<DecisionPanel task={task({ status: "FAILED", verdict: VERDICT })} />);

    const decision = screen.getByRole("region", { name: /control plane decision/i });
    expect(within(decision).getByText("Failed")).toBeInTheDocument();
  });

  it("has an empty state for a task that has not finished or been reviewed", () => {
    render(<DecisionPanel task={task({ status: "RUNNING" })} />);

    expect(screen.getByText(/no summary yet/i)).toBeInTheDocument();
    expect(screen.getByText(/no verdict yet/i)).toBeInTheDocument();
  });

  it("says so when a finished task never went through the independent review", () => {
    render(<DecisionPanel task={task({ status: "CANCELLED" })} />);

    expect(screen.getByText(/without an independent review/i)).toBeInTheDocument();
  });
});
