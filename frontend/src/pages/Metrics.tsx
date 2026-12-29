import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { MetricsSummaryOut } from "../api/types";
import { StatusBadge } from "../components/StatusBadge";
import {
  EmptyState,
  ErrorState,
  ForbiddenState,
  FormField,
  PageHeader,
  StatTile,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
} from "../components/ui";
import { formatNumber, formatSeconds, formatUsd } from "../lib/format";

const DAY_MS = 24 * 60 * 60 * 1000;

// "all" sends no `from`. Periods are by when a task FINISHED (routes_metrics.py), so
// "last 7 days" means tasks that ended in the last seven days, not tasks created then.
const PERIODS = [
  { value: "7d", label: "Last 7 days", days: 7 },
  { value: "30d", label: "Last 30 days", days: 30 },
  { value: "all", label: "All time", days: null },
] as const;

type Period = (typeof PERIODS)[number]["value"];

function percent(value: number | null): string {
  return value === null ? "—" : `${formatNumber(value * 100, 1)}%`;
}

interface Indicator {
  label: string;
  value: string;
  how: string;
}

function indicators(s: MetricsSummaryOut): Indicator[] {
  return [
    { label: "Cost per task", value: formatUsd(s.cost_per_task), how: "total cost ÷ finished tasks" },
    { label: "Input tokens per task", value: formatNumber(s.tokens_in_per_task, 0), how: "mean" },
    { label: "Output tokens per task", value: formatNumber(s.tokens_out_per_task, 0), how: "mean" },
    { label: "Latency p50", value: formatSeconds(s.latency_p50_s), how: "task start to finish, nearest rank" },
    { label: "Latency p95", value: formatSeconds(s.latency_p95_s), how: "task start to finish, nearest rank" },
    { label: "Iterations per task", value: formatNumber(s.avg_iterations, 1), how: "mean of iteration.started" },
    { label: "Tool calls per task", value: formatNumber(s.tool_calls_per_task, 1), how: "mean, finish excluded" },
    { label: "Tool failure rate", value: percent(s.tool_failure_rate), how: "allowed calls that errored ÷ allowed" },
    {
      label: "Interventions per task",
      value: formatNumber(s.interventions_per_task),
      how: "approvals requested, mean",
    },
    { label: "Deny rate", value: percent(s.deny_rate), how: "denied policy decisions ÷ all decisions" },
  ];
}

function Summary({ data }: { data: MetricsSummaryOut }) {
  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatTile label="Finished tasks" value={formatNumber(data.tasks)} hint="running tasks are not counted" />
        <StatTile label="Success rate" value={percent(data.success_rate)} hint="succeeded ÷ finished" />
        <StatTile label="Total cost" value={formatUsd(data.cost_total)} hint="every model call, reviewer included" />
        <StatTile
          label="Cost per success"
          value={formatUsd(data.cost_per_success)}
          hint="total cost, failures included ÷ succeeded"
        />
      </div>

      <h2 className="mt-8 mb-2">Indicators</h2>
      <Table aria-label="Indicators for the period">
        <THead>
          <Tr>
            <Th>Indicator</Th>
            <Th align="right">Value</Th>
            <Th>How it is computed</Th>
          </Tr>
        </THead>
        <TBody>
          {indicators(data).map((row) => (
            <Tr key={row.label}>
              <Th scope="row">{row.label}</Th>
              <Td align="right">{row.value}</Td>
              <Td>
                <span className="text-fg-muted">{row.how}</span>
              </Td>
            </Tr>
          ))}
        </TBody>
      </Table>

      <h2 className="mt-8 mb-2">Tasks by status</h2>
      <Table aria-label="Finished tasks by status">
        <THead>
          <Tr>
            <Th>Status</Th>
            <Th align="right">Tasks</Th>
          </Tr>
        </THead>
        <TBody>
          {Object.entries(data.by_status).map(([status, n]) => (
            <Tr key={status}>
              <Td>
                <StatusBadge status={status} />
              </Td>
              <Td align="right">{formatNumber(n)}</Td>
            </Tr>
          ))}
        </TBody>
      </Table>
    </>
  );
}

export function Metrics() {
  const [period, setPeriod] = useState<Period>("30d");

  const query = useQuery({
    queryKey: ["metrics", "summary", period],
    queryFn: () => {
      const days = PERIODS.find((p) => p.value === period)?.days;
      // Computed at request time: a refetch of "last 7 days" slides the window forward.
      const qs = days ? `?from=${encodeURIComponent(new Date(Date.now() - days * DAY_MS).toISOString())}` : "";
      return apiFetch<MetricsSummaryOut>(`/metrics/summary${qs}`);
    },
  });

  const status = query.error instanceof ApiError ? query.error.status : undefined;

  return (
    <div>
      <PageHeader title="Metrics" description="Outcomes and cost of finished tasks." />

      <div className="mb-4 w-48">
        <FormField label="Period">
          {(control) => (
            <select {...control} value={period} onChange={(e) => setPeriod(e.target.value as Period)}>
              {PERIODS.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          )}
        </FormField>
      </div>

      {query.isLoading && <TableSkeleton rows={6} cols={3} />}

      {query.isError &&
        (status === 403 ? (
          // The fallback is the scope the route requires (routes_metrics.py).
          <ForbiddenState scope={missingScope(query.error) ?? "tasks:read"} />
        ) : (
          <ErrorState message="Could not load metrics." status={status} onRetry={() => query.refetch()} />
        ))}

      {query.data && query.data.tasks === 0 && (
        <EmptyState
          title="No finished tasks in this period."
          description="Pick a longer period or wait for a task to finish."
        />
      )}

      {query.data && query.data.tasks > 0 && <Summary data={query.data} />}
    </div>
  );
}
