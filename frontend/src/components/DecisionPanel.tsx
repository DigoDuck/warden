import { CheckCircle, XCircle } from "lucide-react";
import type { TaskOut } from "../api/types";
import { Badge } from "./Badge";
import { ProvenanceBadge } from "./ProvenanceBadge";
import { StatusBadge } from "./StatusBadge";
import { Card } from "./ui";
import { TERMINAL_STATUSES } from "../lib/taskStatuses";

function Verdict({ task }: { task: TaskOut }) {
  const verdict = task.verdict;
  if (!verdict) {
    return (
      <p className="text-fg-muted">
        {TERMINAL_STATUSES.has(task.status)
          ? "This task ended without an independent review."
          : "No verdict yet."}
      </p>
    );
  }
  if (verdict.malformed_reason) {
    // A malformed answer is recorded as not passed, and never shown as an approval.
    return (
      <p role="alert" className="text-danger">
        Malformed verdict: {verdict.malformed_reason}
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-2">
      {verdict.passed ? (
        <Badge tone="ok" icon={CheckCircle} label="Approved" />
      ) : (
        <Badge tone="danger" icon={XCircle} label="Rejected" />
      )}
      {verdict.findings.length > 0 && (
        <ul className="list-disc pl-5">
          {verdict.findings.map((finding, index) => (
            <li key={index}>{finding}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Task Detail's Decision tab (ADR-010): what the coder said, what the independent reviewer
 * said, and what the control plane decided, kept apart. The first two are model output and
 * both carry "Generated"; only the third is the control plane's own (the status chip), computed
 * from the evidence and the verdict, never from the coder's summary. */
export function DecisionPanel({ task }: { task: TaskOut }) {
  const reviewerApprovedButFailed = task.status === "FAILED" && task.verdict?.passed === true;
  return (
    <div className="flex flex-col gap-4">
      <div className="grid gap-4 md:grid-cols-2">
        <section aria-label="Agent summary">
          <Card title="Agent summary" actions={<ProvenanceBadge kind="generated" />}>
            <p className="whitespace-pre-wrap">{task.summary ?? "No summary yet."}</p>
          </Card>
        </section>

        <section aria-label="Reviewer verdict">
          <Card title="Reviewer verdict" actions={<ProvenanceBadge kind="generated" detail="independent reviewer" />}>
            <Verdict task={task} />
            {task.verdict?.model && (
              <p className="mt-2 text-xs text-fg-muted">
                Given by <code className="font-mono wrap-anywhere">{task.verdict.model}</code>
              </p>
            )}
            {task.verdict?.fallback_from && (
              // Whoever trusts this verdict has to know it is not the usual reviewer's.
              <p className="text-xs text-warn">Fallback from {task.verdict.fallback_from}, which was down.</p>
            )}
          </Card>
        </section>
      </div>

      <section aria-label="Control plane decision">
        <Card title="Control plane decision" actions={<StatusBadge status={task.status} />}>
          <p className="text-sm text-fg-muted">
            The status comes from the deterministic checks and the verdict, never from the agent's summary.
          </p>
          {reviewerApprovedButFailed && (
            <p className="mt-2 text-sm">
              The reviewer approved, but at least one check failed: a model does not override a red check. See
              the Evidence tab.
            </p>
          )}
        </Card>
      </section>
    </div>
  );
}
