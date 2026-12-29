import type { EvidenceOut } from "../api/types";
import { CheckStatusBadge } from "./CheckStatusBadge";
import { DiffView } from "./DiffView";
import { useEvidence } from "./evidence";
import { PanelLoading, PanelProblem } from "./PanelState";
import { ProvenanceBadge } from "./ProvenanceBadge";
import { Card, CodeBlock, EmptyState } from "./ui";

// What verify/runner.py records, as it records it (CommandEvidence / DiffEvidence). The API
// serves the payload as an open dict so a new kind never needs an API change; this panel
// narrows it by `kind` and reads defensively, because a payload that does not match is a
// bug to show, not a reason to crash the tab.
type Payload = Record<string, unknown>;

interface CommandRun {
  argv: string[];
  exit_code: number | null;
  output: string;
  duration_ms: number;
}

const KIND_LABELS: Record<string, string> = { diff: "Diff", lint: "Lint", types: "Types", tests: "Tests" };

function CommandBlock({ payload }: { payload: Payload }) {
  const runs = Array.isArray(payload.commands) ? (payload.commands as CommandRun[]) : [];
  return (
    <div className="flex flex-col gap-3">
      {typeof payload.error === "string" && (
        <p role="alert" className="text-danger">
          {payload.error}
        </p>
      )}
      {runs.map((run, index) => (
        <div key={index} className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-3">
            <code className="font-mono text-xs">{run.argv.join(" ")}</code>
            <span className="text-xs tabular-nums text-fg-muted">
              {run.exit_code === null ? "no exit code" : `exit ${run.exit_code}`}
              {" · "}
              {run.duration_ms} ms
            </span>
          </div>
          {run.output && <CodeBlock>{run.output}</CodeBlock>}
        </div>
      ))}
    </div>
  );
}

function EvidenceBlock({ row }: { row: EvidenceOut }) {
  const payload = row.payload as Payload;
  const title = KIND_LABELS[row.kind] ?? row.kind;
  return (
    <section aria-label={title}>
      <Card
        title={title}
        actions={
          <>
            {row.kind !== "diff" && typeof payload.status === "string" && <CheckStatusBadge status={payload.status} />}
            <ProvenanceBadge kind="verified" />
          </>
        }
      >
        {row.kind === "diff" ? <DiffView payload={payload} /> : <CommandBlock payload={payload} />}
      </Card>
    </section>
  );
}

/** Task Detail's Evidence tab: what the control plane's own checks found after the agent
 * finished (ADR-026), one block per row exactly as recorded. Every block is "Verified":
 * nothing here was written by the model. */
export function EvidencePanel({ taskPath, live }: { taskPath: string; live: boolean }) {
  const query = useEvidence(taskPath, live);

  if (query.isPending) return <PanelLoading />;
  if (query.isError) {
    return (
      <PanelProblem error={query.error} message="Could not load the evidence." onRetry={() => void query.refetch()} />
    );
  }

  const rows = query.data.evidence;
  if (rows.length === 0) {
    return <EmptyState title="No evidence yet." description="The checks run after the agent finishes." />;
  }

  return (
    <div className="flex flex-col gap-4">
      {rows.map((row) => (
        <EvidenceBlock key={row.kind} row={row} />
      ))}
    </div>
  );
}
