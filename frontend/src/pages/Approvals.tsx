import { useQuery } from "@tanstack/react-query";
import { CheckCircle, XCircle } from "lucide-react";
import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, apiFetch } from "../api/client";
import { type Approval, ApprovalCard } from "../components/approvals/ApprovalCard";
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
import { formatDateTime } from "../lib/format";

// The sidebar badge (AppShell) polls the exact same key and URL, so both share one cache entry.
const PENDING_KEY = ["approvals", "pending"];
const POLL_INTERVAL_MS = 5000;
const HISTORY_LIMIT = 50;

function LoadError({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const status = error instanceof ApiError ? error.status : undefined;
  if (status === 403) return <ForbiddenState scope="approvals:read" />;
  return <ErrorState message="Could not load approvals." status={status} onRetry={onRetry} />;
}

function Pending() {
  const [stale, setStale] = useState<string>();
  const query = useQuery({
    queryKey: PENDING_KEY,
    queryFn: () => apiFetch<Approval[]>("/approvals?status=pending"),
    refetchInterval: POLL_INTERVAL_MS,
  });

  return (
    <div className="flex flex-col gap-4">
      <h2 className="sr-only">Pending approvals</h2>
      {stale && (
        <p role="alert" className="text-sm text-warn">
          {stale}
        </p>
      )}
      {query.isLoading && <TableSkeleton rows={4} cols={1} />}
      {query.isError && <LoadError error={query.error} onRetry={() => query.refetch()} />}
      {query.data?.length === 0 && (
        <EmptyState
          title="No pending approvals."
          description="A task that needs a human decision shows up here."
          action={<Link to="/tasks">View tasks</Link>}
        />
      )}
      {query.data?.map((approval) => (
        <ApprovalCard key={approval.id} approval={approval} onStale={setStale} />
      ))}
    </div>
  );
}

// One request per decision, merged here: each returns its newest HISTORY_LIMIT, so the newest
// HISTORY_LIMIT of the two together are exact.
async function fetchHistory(): Promise<Approval[]> {
  const lists = await Promise.all(
    ["approved", "rejected"].map((status) =>
      apiFetch<Approval[]>(`/approvals?status=${status}&limit=${HISTORY_LIMIT}`),
    ),
  );
  return lists
    .flat()
    .sort((a, b) => Date.parse(b.decided_at ?? "") - Date.parse(a.decided_at ?? ""))
    .slice(0, HISTORY_LIMIT);
}

function History() {
  const query = useQuery({ queryKey: ["approvals", "history"], queryFn: fetchHistory });

  return (
    <>
      <h2 className="sr-only">Decided approvals</h2>
      {query.isLoading && <TableSkeleton rows={6} cols={6} />}
      {query.isError && <LoadError error={query.error} onRetry={() => query.refetch()} />}
      {query.data?.length === 0 && (
        <EmptyState title="No decisions yet." action={<Link to="/approvals">View the pending queue</Link>} />
      )}
      {query.data && query.data.length > 0 && (
        <>
          <p className="mb-2 text-xs text-fg-muted">
            The {HISTORY_LIMIT} most recent decisions at most. Approvals closed by cancelling their task are not listed.
          </p>
          <Table aria-label="Latest decisions">
            <THead>
              <Tr>
                <Th>Tool</Th>
                <Th>Task</Th>
                <Th>Decision</Th>
                <Th>Decided by</Th>
                <Th>When</Th>
                <Th>Note</Th>
              </Tr>
            </THead>
            <TBody>
              {query.data.map((row) => (
                <Tr key={row.id}>
                  <Td mono>{row.tool}</Td>
                  <Td mono>
                    <Link to={`/tasks/${row.task_id}`}>{row.task_id}</Link>
                  </Td>
                  <Td>
                    {row.status === "approved" ? (
                      <Badge tone="ok" icon={CheckCircle} label="Approved" />
                    ) : (
                      <Badge tone="danger" icon={XCircle} label="Rejected" />
                    )}
                  </Td>
                  <Td>{row.decided_by_email ?? "—"}</Td>
                  <Td>{formatDateTime(row.decided_at)}</Td>
                  <Td>
                    <span className="whitespace-pre-wrap wrap-anywhere">{row.note ?? "—"}</span>
                  </Td>
                </Tr>
              ))}
            </TBody>
          </Table>
        </>
      )}
    </>
  );
}

export function Approvals() {
  const [searchParams] = useSearchParams();
  const history = searchParams.get("view") === "history";
  const views = [
    { label: "Pending", to: "/approvals", current: !history },
    { label: "History", to: "/approvals?view=history", current: history },
  ];

  return (
    <div>
      <PageHeader title="Approvals" description="Calls the policy holds until a person decides." />
      <nav aria-label="Approval views" className="mb-4 flex gap-4 border-b border-border-subtle">
        {views.map((view) => (
          <Link
            key={view.label}
            to={view.to}
            aria-current={view.current ? "page" : undefined}
            className={`border-b-2 py-2 text-sm ${view.current ? "border-accent text-fg" : "border-transparent text-fg-muted"}`}
          >
            {view.label}
          </Link>
        ))}
      </nav>
      {history ? <History /> : <Pending />}
    </div>
  );
}
