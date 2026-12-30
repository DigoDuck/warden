import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { MetricsSummaryOut, StrategyMetricsOut } from "../api/types";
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
import { formatNumber, formatPercent, formatSeconds, formatUsd } from "../lib/format";
import { isStrategy, STRATEGIES, STRATEGY_NAMES } from "../lib/strategies";

const DAY_MS = 24 * 60 * 60 * 1000;

// "all" sends no `from`. Periods are by when a task FINISHED (routes_metrics.py), so
// "last 7 days" means tasks that ended in the last seven days, not tasks created then.
const PERIODS = [
  { value: "7d", label: "Last 7 days", days: 7 },
  { value: "30d", label: "Last 30 days", days: 30 },
  { value: "all", label: "All time", days: null },
] as const;

interface Indicator {
  label: string;
  value: string;
  how: string;
}

function reviewShare(s: StrategyMetricsOut | MetricsSummaryOut): string {
  const total = Number(s.cost_total);
  return formatPercent(total > 0 ? Number(s.review_cost_total) / total : null);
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
    { label: "Tool failure rate", value: formatPercent(s.tool_failure_rate), how: "allowed calls that errored ÷ allowed" },
    {
      label: "Interventions per task",
      value: formatNumber(s.interventions_per_task),
      how: "approvals requested, mean",
    },
    { label: "Deny rate", value: formatPercent(s.deny_rate), how: "denied policy decisions ÷ all decisions" },
    { label: "Escalation rate", value: formatPercent(s.escalation_rate), how: "tasks the strongest model had to finish" },
    { label: "Review share of cost", value: reviewShare(s), how: "independent reviewer ÷ total cost" },
  ];
}

function ByStrategy({ groups }: { groups: StrategyMetricsOut[] }) {
  return (
    <>
      <h2 className="mt-8 mb-2">By strategy</h2>
      <Table aria-label="Finished tasks by strategy">
        <THead>
          <Tr>
            <Th>Strategy</Th>
            <Th align="right">Tasks</Th>
            <Th align="right">Success rate</Th>
            <Th align="right">Cost per task</Th>
            <Th align="right">Cost per success</Th>
            <Th align="right">Escalated</Th>
            <Th align="right">Review share of cost</Th>
          </Tr>
        </THead>
        <TBody>
          {groups.map((g) => (
            <Tr key={g.strategy ?? "none"}>
              <Th scope="row">{g.strategy ? STRATEGIES[g.strategy].label : "No strategy"}</Th>
              <Td align="right">{formatNumber(g.tasks)}</Td>
              <Td align="right">{formatPercent(g.success_rate)}</Td>
              <Td align="right">{formatUsd(g.cost_per_task)}</Td>
              <Td align="right">{formatUsd(g.cost_per_success)}</Td>
              <Td align="right">{formatPercent(g.escalation_rate)}</Td>
              <Td align="right">{reviewShare(g)}</Td>
            </Tr>
          ))}
        </TBody>
      </Table>
    </>
  );
}

function Summary({ data }: { data: MetricsSummaryOut }) {
  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatTile label="Finished tasks" value={formatNumber(data.tasks)} hint="running tasks are not counted" />
        <StatTile label="Success rate" value={formatPercent(data.success_rate)} hint="succeeded ÷ finished" />
        <StatTile label="Total cost" value={formatUsd(data.cost_total)} hint="every model call, reviewer included" />
        <StatTile
          label="Cost per success"
          value={formatUsd(data.cost_per_success)}
          hint="total cost, failures included ÷ succeeded"
        />
      </div>

      {data.by_strategy.length > 1 && <ByStrategy groups={data.by_strategy} />}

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
  const [params, setParams] = useSearchParams();
  // A value nobody offers (an old link, a typo) falls back instead of reaching the API as a 422.
  const period = PERIODS.find((p) => p.value === params.get("period")) ?? PERIODS[1];
  const asked = params.get("strategy") ?? "";
  const strategy = isStrategy(asked) ? asked : "";

  function setFilter(name: "period" | "strategy", value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    setParams(next);
  }

  const query = useQuery({
    queryKey: ["metrics", "summary", period.value, strategy],
    queryFn: () => {
      const search = new URLSearchParams();
      // Computed at request time: a refetch of "last 7 days" slides the window forward.
      if (period.days) search.set("from", new Date(Date.now() - period.days * DAY_MS).toISOString());
      if (strategy) search.set("strategy", strategy);
      const qs = search.toString();
      return apiFetch<MetricsSummaryOut>(`/metrics/summary${qs ? `?${qs}` : ""}`);
    },
  });

  const status = query.error instanceof ApiError ? query.error.status : undefined;

  return (
    <div>
      <PageHeader title="Metrics" description="Outcomes and cost of finished tasks." />

      <div className="mb-4 flex flex-wrap gap-3">
        <FormField label="Period">
          {(control) => (
            <select {...control} value={period.value} onChange={(e) => setFilter("period", e.target.value)}>
              {PERIODS.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          )}
        </FormField>
        <FormField label="Strategy">
          {(control) => (
            <select {...control} value={strategy} onChange={(e) => setFilter("strategy", e.target.value)}>
              <option value="">All</option>
              {STRATEGY_NAMES.map((name) => (
                <option key={name} value={name}>
                  {STRATEGIES[name].label}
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
          title={strategy ? "No finished tasks with this strategy in this period." : "No finished tasks in this period."}
          description="Pick a longer period or wait for a task to finish."
        />
      )}

      {query.data && query.data.tasks > 0 && <Summary data={query.data} />}
    </div>
  );
}
