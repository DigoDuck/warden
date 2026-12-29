import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiError, apiFetch } from "../api/client";
import type { TaskOut } from "../api/types";
import { CostPanel } from "../components/CostPanel";
import { DecisionPanel } from "../components/DecisionPanel";
import { DiffPanel } from "../components/DiffPanel";
import { EvidencePanel } from "../components/EvidencePanel";
import { PanelLoading } from "../components/PanelState";
import { ProvenanceBadge } from "../components/ProvenanceBadge";
import { StatusBadge } from "../components/StatusBadge";
import { Tabs } from "../components/Tabs";
import { Timeline } from "../components/Timeline";
import {
  Button,
  ButtonLink,
  Card,
  ConfirmDialog,
  DescriptionList,
  EmptyState,
  ErrorState,
  ForbiddenState,
  PageHeader,
  useToast,
} from "../components/ui";
import { useTaskEventStream, type StreamedEvent, type StreamStatus } from "../hooks/useTaskEventStream";
import { formatDateTime, formatDuration, formatNumber, formatUsd } from "../lib/format";
import { traceUrl } from "../lib/jaeger";
import { TERMINAL_STATUSES } from "../lib/taskStatuses";

const POLL_INTERVAL_MS = 4000;
const MAX_TITLE = 80;

/** A task has no title of its own: the first line of its spec stands in, like a commit subject. */
function titleOf(spec: string): string {
  const line = spec.trim().split("\n")[0].trim();
  return line.length > MAX_TITLE ? `${line.slice(0, MAX_TITLE).trimEnd()}…` : line || "Task";
}

function PlanList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <div>
      <h4 className="text-fg-muted">{title}</h4>
      <ul className="list-disc pl-5">
        {items.map((item, index) => (
          <li key={index}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

// ADR-031: the planner's advice is model output, so it carries "Generated" like the coder's summary
// and the reviewer's verdict. It is context for the spec, never evidence: nothing here says the
// coder followed it.
function PlanSection({ plan }: { plan: TaskOut["plan"] }) {
  // No heading and no badge when there is nothing generated to label.
  if (!plan) return <p className="text-fg-muted">No plan for this task.</p>;
  return (
    <section aria-label="Planner plan">
      <Card title="Planner plan" actions={<ProvenanceBadge kind="generated" />}>
        <div className="flex flex-col gap-2">
          <PlanList title="Steps" items={plan.steps} />
          <PlanList title="Likely files" items={plan.likely_files} />
          <PlanList title="Risks" items={plan.risks} />
          <PlanList title="Tests to add" items={plan.tests_to_add} />
        </div>
      </Card>
    </section>
  );
}

function SpecPanel({ task }: { task: TaskOut }) {
  return (
    <div className="flex flex-col gap-4">
      <Card title="Specification">
        <p className="max-w-[72ch] whitespace-pre-wrap wrap-anywhere">{task.spec}</p>
      </Card>
      <PlanSection plan={task.plan} />
    </div>
  );
}

// The stream itself is owned by TaskDetail, not this panel (see the Tabs call below): Tabs
// unmounts an inactive panel, and mounting useTaskEventStream *inside* this component would
// tear the connection down and reconnect from seq 0 every time another tab is shown instead.
// This panel only ever renders whatever the page hands it.
function TimelinePanel({
  events,
  status,
  onRetry,
}: {
  events: StreamedEvent[];
  status: StreamStatus;
  onRetry: () => void;
}) {
  return (
    <div className="flex flex-col gap-3">
      {status === "error" && <p role="alert">Connection lost, reconnecting…</p>}
      {status === "failed" && <ErrorState message="Could not keep the event connection open." onRetry={onRetry} />}
      {status === "connecting" && events.length === 0 ? <PanelLoading /> : <Timeline events={events} />}
    </div>
  );
}

const STRATEGY_LABELS: Record<NonNullable<TaskOut["routing_strategy"]>, string> = {
  frontier_always: "Always the strongest",
  capability_based: "By task",
  cheap_first_escalate: "Cheap first, then escalate",
};

/** Rows only for what was asked: most tasks name no strategy. */
function routingItems(task: TaskOut) {
  const attempt = (id: string) => (
    <Link className="wrap-anywhere" to={`/tasks/${encodeURIComponent(id)}`}>
      {id}
    </Link>
  );
  return [
    task.routing_strategy && { label: "Strategy", value: STRATEGY_LABELS[task.routing_strategy] },
    task.experiment_id && { label: "Experiment", value: task.experiment_id, mono: true },
    task.escalated_from && { label: "Escalated from", value: attempt(task.escalated_from), mono: true },
    task.escalated_to && { label: "Escalated to", value: attempt(task.escalated_to), mono: true },
  ].filter((item) => !!item);
}

function Metadata({ task }: { task: TaskOut }) {
  return (
    <aside aria-label="Task details" className="xl:col-start-2 xl:row-start-1">
      <Card>
        <DescriptionList
          items={[
            { label: "Status", value: <StatusBadge status={task.status} /> },
            { label: "Task ID", value: task.id, mono: true },
            { label: "Repository", value: task.target_repo ?? "—", mono: true },
            { label: "Created", value: formatDateTime(task.created_at) },
            { label: "Started", value: formatDateTime(task.started_at) },
            { label: "Finished", value: formatDateTime(task.finished_at) },
            { label: "Duration", value: formatDuration(task.started_at, task.finished_at) },
            { label: "Cost", value: formatUsd(task.cost_usd) },
            { label: "Iterations", value: formatNumber(task.iterations) },
            ...routingItems(task),
            {
              label: "Trace",
              // No link when the task was not traced: a link to a trace that does not exist is a
              // dead end in a different tab. noopener: it opens another origin.
              value: task.trace_id ? (
                <a href={traceUrl(task.trace_id)} target="_blank" rel="noopener noreferrer">
                  Open in Jaeger
                </a>
              ) : (
                "—"
              ),
            },
          ]}
        />
      </Card>
    </aside>
  );
}

export function TaskDetail() {
  const { id } = useParams<{ id: string }>();
  // Decoded and re-encoded (not passed through raw): a crafted link like
  // /tasks/..%2F..%2Faudit stays one path segment of /tasks/{id} instead of steering the
  // bearer token to another endpoint.
  const taskPath = encodeURIComponent(id ?? "");
  const queryClient = useQueryClient();
  const toast = useToast();
  const [confirming, setConfirming] = useState(false);
  // Owned here, not inside the Timeline tab's own panel: Tabs unmounts an inactive panel,
  // and the connection (plus everything it already received) must survive a trip through
  // another tab instead of reconnecting from seq 0 every time Timeline is reselected.
  const stream = useTaskEventStream(id);

  const taskQuery = useQuery({
    queryKey: ["task", id],
    queryFn: () => apiFetch<TaskOut>(`/tasks/${taskPath}`),
    enabled: Boolean(id),
    refetchInterval: (query) =>
      query.state.data && TERMINAL_STATUSES.has(query.state.data.status) ? false : POLL_INTERVAL_MS,
  });

  const cancelMutation = useMutation({
    mutationFn: () => apiFetch<TaskOut>(`/tasks/${taskPath}/cancel`, { method: "POST" }),
    onSuccess: (task) => {
      queryClient.setQueryData(["task", id], task);
      // The response body is the same TaskOut either way; only its resulting status tells
      // 200 (already stopped) apart from 202 (marked, still stopping) without needing
      // apiFetch to plumb the raw HTTP status code through for this one caller.
      toast.show(
        task.status === "CANCELLED" ? "Task cancelled" : "Cancel requested: the task will stop shortly",
      );
    },
    onSettled: () => setConfirming(false),
  });

  const task = taskQuery.data;
  const errorStatus = taskQuery.error instanceof ApiError ? taskQuery.error.status : undefined;
  const cancelStatus = cancelMutation.error instanceof ApiError ? cancelMutation.error.status : undefined;
  const title = task ? titleOf(task.spec) : "Task";

  let problem = null;
  if (errorStatus === 403) problem = <ForbiddenState scope="tasks:read" />;
  else if (errorStatus === 404) {
    problem = <EmptyState title="Task not found." action={<ButtonLink to="/">Back to tasks</ButtonLink>} />;
  } else if (taskQuery.isError) {
    problem = <ErrorState message="Could not load the task." status={errorStatus} onRetry={() => taskQuery.refetch()} />;
  }

  const live = task ? !TERMINAL_STATUSES.has(task.status) : false;

  return (
    <div>
      {/* One header for every state: the shell focuses this h1 on navigation, before data. */}
      <PageHeader
        title={title}
        documentTitle={title}
        description={task && <StatusBadge status={task.status} />}
        actions={
          task && (
            <Button
              variant="danger"
              disabled={!live || cancelMutation.isPending}
              onClick={() => {
                cancelMutation.reset();
                setConfirming(true);
              }}
            >
              Cancel task
            </Button>
          )
        }
      />

      {cancelMutation.isError && (
        <p role="alert" className="mb-4 text-danger">
          Could not cancel the task
          {cancelStatus === 403
            ? ": missing scope tasks:write."
            : cancelStatus === 409
              ? ": it has already finished."
              : ". Try again."}
        </p>
      )}
      {problem && <div className="mb-4">{problem}</div>}
      {taskQuery.isLoading && <PanelLoading />}

      {/* A failed poll keeps the last task on screen; a 403 or 404 does not. */}
      {task && errorStatus !== 403 && errorStatus !== 404 && (
        <div className="grid items-start gap-6 xl:grid-cols-[minmax(0,1fr)_320px]">
          <Metadata task={task} />
          <div className="min-w-0 xl:col-start-1 xl:row-start-1">
            <Tabs
              label="Task detail"
              // Events arriving live are visible without a click.
              defaultTabId="timeline"
              tabs={[
                { id: "spec", label: "Spec", panel: <SpecPanel task={task} /> },
                {
                  id: "timeline",
                  label: "Timeline",
                  // events/status/retry come from the page-level stream above, not a hook
                  // call inside this panel: that is what keeps the connection open and the
                  // timeline intact while another tab is visible.
                  panel: <TimelinePanel events={stream.events} status={stream.status} onRetry={stream.retry} />,
                },
                { id: "cost", label: "Cost", panel: <CostPanel taskPath={taskPath} live={live} /> },
                { id: "diff", label: "Diff", panel: <DiffPanel taskPath={taskPath} live={live} /> },
                { id: "evidence", label: "Evidence", panel: <EvidencePanel taskPath={taskPath} live={live} /> },
                { id: "decision", label: "Decision", panel: <DecisionPanel task={task} /> },
              ]}
            />
          </div>
        </div>
      )}

      <ConfirmDialog
        open={confirming}
        title="Cancel this task?"
        confirmLabel="Cancel task"
        cancelLabel="Keep running"
        tone="danger"
        busy={cancelMutation.isPending}
        onConfirm={() => cancelMutation.mutate()}
        onCancel={() => setConfirming(false)}
      >
        The agent stops and the task cannot be resumed. Cost so far: {formatUsd(task?.cost_usd)}.
      </ConfirmDialog>
    </div>
  );
}
