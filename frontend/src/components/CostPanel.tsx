import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "../api/client";
import type { components } from "../api/schema";
import { formatNumber, formatSeconds, formatUsd } from "../lib/format";
import { PanelLoading, PanelProblem } from "./PanelState";
import { EmptyState, StatTile, Table, TBody, Td, Th, THead, Tr } from "./ui";

type TaskCostOut = components["schemas"]["TaskCostOut"];
type Group = components["schemas"]["CostGroupOut"];

function Breakdown({ title, column, groups }: { title: string; column: string; groups: Group[] }) {
  return (
    <div>
      <h2 className="mb-2">{title}</h2>
      <Table aria-label={title}>
        <THead>
          <Tr>
            <Th>{column}</Th>
            <Th align="right">Calls</Th>
            <Th align="right">Input tokens</Th>
            <Th align="right">Output tokens</Th>
            <Th align="right">Latency</Th>
            <Th align="right">Cost</Th>
          </Tr>
        </THead>
        <TBody>
          {groups.map((group) => (
            <Tr key={group.name}>
              <Th scope="row">
                <code className="font-mono text-xs">{group.name}</code>
              </Th>
              <Td align="right">{formatNumber(group.calls)}</Td>
              <Td align="right">{formatNumber(group.tokens_in)}</Td>
              <Td align="right">{formatNumber(group.tokens_out)}</Td>
              <Td align="right">{formatSeconds(group.latency_ms === null ? null : group.latency_ms / 1000)}</Td>
              <Td align="right">{formatUsd(group.cost_usd)}</Td>
            </Tr>
          ))}
        </TBody>
      </Table>
    </div>
  );
}

export function CostPanel({ taskPath, live }: { taskPath: string; live: boolean }) {
  const query = useQuery({
    // `live` in the key: see useEvidence.
    queryKey: ["task-cost", taskPath, live],
    queryFn: () => apiFetch<TaskCostOut>(`/tasks/${taskPath}/cost`),
    refetchInterval: live ? 4000 : false,
    placeholderData: (previous) => previous,
  });
  if (query.isPending) return <PanelLoading />;
  if (query.isError) {
    return <PanelProblem error={query.error} message="Could not load the cost." onRetry={() => void query.refetch()} />;
  }
  const cost = query.data;
  if (cost.calls === 0) return <EmptyState title="No model calls yet." />;
  return (
    <div className="flex flex-col gap-6">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <StatTile label="Cost" value={formatUsd(cost.cost_usd)} />
        <StatTile label="Input tokens" value={formatNumber(cost.tokens_in)} />
        <StatTile label="Output tokens" value={formatNumber(cost.tokens_out)} />
        <StatTile label="Model calls" value={formatNumber(cost.calls)} />
      </div>
      <Breakdown title="Cost by purpose" column="Purpose" groups={cost.by_purpose} />
      <Breakdown title="Cost by model" column="Model" groups={cost.by_model} />
    </div>
  );
}
