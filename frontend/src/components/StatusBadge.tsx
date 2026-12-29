import {
  Ban,
  CheckCircle,
  Clock,
  Hand,
  ListChecks,
  Loader,
  TimerOff,
  Wallet,
  XCircle,
  type LucideIcon,
} from "lucide-react";
import { Badge, type BadgeTone } from "./Badge";

interface StatusEntry {
  tone: BadgeTone;
  icon: LucideIcon;
  label: string;
}

// warden/models.py's TASK_STATUSES, DESIGN.md's status table. RUNNING uses a static
// Loader icon, never a spinning one: DESIGN.md "Movimento".
// Exported (not module-private) so the task list's status filter can reuse the exact same
// labels instead of a second, driftable copy of this table.
export const TASK_STATUS_ENTRIES: Record<string, StatusEntry> = {
  QUEUED: { tone: "muted", icon: Clock, label: "Queued" },
  RUNNING: { tone: "info", icon: Loader, label: "Running" },
  // ADR-026: the agent finished and the control plane is running its own checks.
  VERIFYING: { tone: "info", icon: ListChecks, label: "Verifying" },
  WAITING_APPROVAL: { tone: "warn", icon: Hand, label: "Waiting for approval" },
  SUCCEEDED: { tone: "ok", icon: CheckCircle, label: "Succeeded" },
  FAILED: { tone: "danger", icon: XCircle, label: "Failed" },
  CANCELLED: { tone: "muted", icon: Ban, label: "Cancelled" },
  TIMED_OUT: { tone: "caution", icon: TimerOff, label: "Timed out" },
  BUDGET_EXCEEDED: { tone: "caution", icon: Wallet, label: "Budget exceeded" },
};

/** The only place that turns a task status into color, icon and text (DESIGN.md's status
 * table). An unrecognised value still renders its own text instead of throwing: a status
 * shown as raw text is a smaller problem than a page that will not render at all. */
export function StatusBadge({ status }: { status: string }) {
  const entry = TASK_STATUS_ENTRIES[status] ?? { tone: "muted" as const, icon: Clock, label: status };
  return <Badge tone={entry.tone} icon={entry.icon} label={entry.label} />;
}
