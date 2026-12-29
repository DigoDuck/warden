import { DiffView } from "./DiffView";
import { useEvidence } from "./evidence";
import { PanelLoading, PanelProblem } from "./PanelState";
import { ProvenanceBadge } from "./ProvenanceBadge";
import { EmptyState } from "./ui";

/** Task Detail's Diff tab: the diff the control plane computed itself (ADR-026). */
export function DiffPanel({ taskPath, live }: { taskPath: string; live: boolean }) {
  const query = useEvidence(taskPath, live);
  if (query.isPending) return <PanelLoading />;
  if (query.isError) {
    return <PanelProblem error={query.error} message="Could not load the diff." onRetry={() => void query.refetch()} />;
  }
  const row = query.data.evidence.find((item) => item.kind === "diff");
  if (!row) {
    return live ? (
      <EmptyState title="No diff yet." description="The control plane collects it after the agent finishes." />
    ) : (
      <EmptyState title="No diff was collected." description="The task ended before verification." />
    );
  }
  return (
    <div className="flex flex-col gap-3">
      {/* A diff that failed to collect is not something the control plane verified. */}
      {row.payload.status === "ok" && (
        <div>
          <ProvenanceBadge kind="verified" />
        </div>
      )}
      <DiffView payload={row.payload} />
    </div>
  );
}
