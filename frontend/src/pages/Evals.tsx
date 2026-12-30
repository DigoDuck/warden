import { useQuery } from "@tanstack/react-query";
import { CheckCircle, CircleDashed, Drama, FlaskConical } from "lucide-react";
import { Link } from "react-router-dom";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { ExperimentListItemOut } from "../api/types";
import { Badge } from "../components/Badge";
import {
  EmptyState,
  ErrorState,
  ForbiddenState,
  PageHeader,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
} from "../components/ui";
import { formatDateTime, formatNumber, formatUsd } from "../lib/format";

function Experiments({ experiments }: { experiments: ExperimentListItemOut[] }) {
  return (
    <Table aria-label="Experiments">
      <THead>
        <Tr>
          <Th>Experiment</Th>
          <Th>Kind</Th>
          <Th>Dataset</Th>
          <Th align="right">Arms</Th>
          <Th>Run</Th>
          <Th align="right">Cost</Th>
          <Th>Started</Th>
        </Tr>
      </THead>
      <TBody>
        {experiments.map((e) => (
          <Tr key={e.experiment_id}>
            <Td mono>
              <Link to={`/evals/${encodeURIComponent(e.experiment_id)}`}>{e.experiment_id}</Link>
            </Td>
            <Td>
              {e.rehearsal ? (
                <Badge tone="muted" icon={Drama} label="Rehearsal" />
              ) : (
                <Badge tone="info" icon={FlaskConical} label="Measured" />
              )}
            </Td>
            <Td mono>{e.dataset}</Td>
            <Td align="right">{formatNumber(e.arms)}</Td>
            <Td>
              {e.finished ? (
                <Badge tone="ok" icon={CheckCircle} label="Finished" />
              ) : (
                <Badge tone="caution" icon={CircleDashed} label="Incomplete" />
              )}
            </Td>
            <Td align="right">
              <span className="tabular-nums">{formatUsd(e.cost_total)}</span>
            </Td>
            <Td>
              <span className="whitespace-nowrap tabular-nums">{formatDateTime(e.started_at)}</span>
            </Td>
          </Tr>
        ))}
      </TBody>
    </Table>
  );
}

export function Evals() {
  const query = useQuery({
    queryKey: ["evals"],
    queryFn: () => apiFetch<ExperimentListItemOut[]>("/evals/experiments"),
  });
  const status = query.error instanceof ApiError ? query.error.status : undefined;

  return (
    <div>
      <PageHeader title="Evals" description="The same tasks run several ways, to compare what each way costs." />

      {query.isLoading && <TableSkeleton rows={4} cols={7} />}

      {query.isError &&
        (status === 403 ? (
          <ForbiddenState scope={missingScope(query.error) ?? "tasks:read"} />
        ) : (
          <ErrorState message="Could not load the experiments." status={status} onRetry={() => query.refetch()} />
        ))}

      {query.data?.length === 0 && (
        <EmptyState
          title="No experiments yet."
          description="They run from a terminal, because they spend money: make evals-experiment NAME=routing-1. Add PROVIDER=fake to rehearse one for free."
        />
      )}
      {query.data && query.data.length > 0 && <Experiments experiments={query.data} />}
    </div>
  );
}
