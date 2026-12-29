import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, apiFetch } from "../api/client";
import type { components } from "../api/schema";
import type { TaskListOut } from "../api/types";
import { StatusBadge, TASK_STATUS_ENTRIES } from "../components/StatusBadge";
import {
  Button,
  ButtonLink,
  EmptyState,
  ErrorState,
  ForbiddenState,
  FormField,
  PageHeader,
  Skeleton,
  StatTile,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
} from "../components/ui";
import { formatDateTime, formatNumber, formatUsd } from "../lib/format";
import { traceUrl } from "../lib/jaeger";
import { TASK_STATUSES } from "../lib/taskStatuses";

type TaskSummaryOut = components["schemas"]["TaskSummaryOut"];

// ADR-024: the list polls (many tasks, none of which need per-event latency) while the
// detail page holds one live SSE connection (one task, "see events arrive live").
const POLL_INTERVAL_MS = 4000;
const SEARCH_DEBOUNCE_MS = 300;
// The API's bound on `q`: a longer value pasted into the URL is cut instead of answered with 422.
const MAX_SEARCH = 200;

// What an operator acts on first, then the outcome, then the whole.
const TILE_STATUSES = ["WAITING_APPROVAL", "RUNNING", "FAILED", "SUCCEEDED"];

function Summary({ data }: { data: TaskSummaryOut }) {
  return (
    <section aria-label="Task summary" className="mb-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
      {TILE_STATUSES.map((status) => (
        <StatTile
          key={status}
          label={TASK_STATUS_ENTRIES[status].label}
          value={formatNumber(data.by_status[status] ?? 0)}
        />
      ))}
      <StatTile label="Total" value={formatNumber(data.total)} hint="all statuses" />
    </section>
  );
}

export function Tasks() {
  const [searchParams, setSearchParams] = useSearchParams();
  const status = searchParams.get("status") ?? "";
  const q = (searchParams.get("q") ?? "").slice(0, MAX_SEARCH);

  // The input owns the text while it is typed; the URL gets it once typing settles. When the URL
  // changes on its own (back button, nav link, "Clear filters") the input follows, adjusted
  // during render so the debounce below never sees the stale text.
  const [search, setSearch] = useState(q);
  const [syncedQ, setSyncedQ] = useState(q);
  if (syncedQ !== q) {
    setSyncedQ(q);
    setSearch(q);
  }

  function setFilter(name: "q" | "status", value: string) {
    const next = new URLSearchParams(searchParams);
    if (value) next.set(name, value);
    else next.delete(name);
    // Replace while searching: one history entry per keystroke pause would trap the back button.
    setSearchParams(next, { replace: name === "q" });
  }

  useEffect(() => {
    if (search === q) return;
    const timer = setTimeout(() => setFilter("q", search), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  });

  const tasksQuery = useInfiniteQuery({
    queryKey: ["tasks", status, q],
    queryFn: ({ pageParam }) => {
      const params = new URLSearchParams();
      if (status) params.set("status", status);
      if (q) params.set("q", q);
      if (pageParam) params.set("cursor", pageParam);
      const query = params.toString();
      return apiFetch<TaskListOut>(`/tasks${query ? `?${query}` : ""}`);
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) => lastPage.next_cursor ?? undefined,
    refetchInterval: POLL_INTERVAL_MS,
  });
  const summaryQuery = useQuery({
    queryKey: ["tasks-summary"],
    queryFn: () => apiFetch<TaskSummaryOut>("/tasks/summary"),
    refetchInterval: POLL_INTERVAL_MS,
  });

  const tasks = tasksQuery.data?.pages.flatMap((p) => p.tasks) ?? [];
  const hasNextPage = Boolean(tasksQuery.data?.pages.at(-1)?.next_cursor);
  const errorStatus = tasksQuery.error instanceof ApiError ? tasksQuery.error.status : undefined;
  const filtered = Boolean(status || q);

  function clearFilters() {
    setSearch("");
    setSearchParams({});
  }

  const header = (
    <PageHeader
      title="Tasks"
      actions={
        <ButtonLink variant="primary" to="/tasks/new">
          New task
        </ButtonLink>
      }
    />
  );

  if (errorStatus === 403) {
    return (
      <div>
        {header}
        <ForbiddenState scope="tasks:read" />
      </div>
    );
  }

  return (
    <div>
      {header}

      {summaryQuery.data && <Summary data={summaryQuery.data} />}
      {summaryQuery.isLoading && <Skeleton className="mb-4 h-24" />}
      {/* When the list failed too, its own error below is enough. */}
      {summaryQuery.isError && !summaryQuery.data && !tasksQuery.isError && (
        <div className="mb-4">
          <ErrorState message="Could not load the summary." onRetry={() => summaryQuery.refetch()} />
        </div>
      )}

      <div className="mb-4 flex flex-wrap items-start gap-3">
        <div className="w-80 max-w-full">
          <FormField label="Search" hint="Matches the task description or the repository.">
            {(control) => (
              <input
                {...control}
                type="search"
                maxLength={MAX_SEARCH}
                className="w-full"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            )}
          </FormField>
        </div>
        <div className="w-56">
          <FormField label="Status">
            {(control) => (
              <select {...control} value={status} onChange={(e) => setFilter("status", e.target.value)}>
                <option value="">All</option>
                {TASK_STATUSES.map((s) => (
                  <option key={s} value={s}>
                    {TASK_STATUS_ENTRIES[s]?.label ?? s}
                  </option>
                ))}
              </select>
            )}
          </FormField>
        </div>
      </div>

      {tasksQuery.isLoading && <TableSkeleton rows={5} cols={6} />}

      {tasksQuery.isError && (
        <div className="mb-4">
          <ErrorState message="Could not load tasks." status={errorStatus} onRetry={() => tasksQuery.refetch()} />
        </div>
      )}

      {!tasksQuery.isLoading &&
        !tasksQuery.isError &&
        tasks.length === 0 &&
        (filtered ? (
          <EmptyState title="No task matches these filters." action={<Button onClick={clearFilters}>Clear filters</Button>} />
        ) : (
          <EmptyState title="No tasks yet." action={<ButtonLink to="/tasks/new">New task</ButtonLink>} />
        ))}

      {tasks.length > 0 && (
        <>
          <Table aria-label="Tasks">
            <THead>
              <Tr>
                <Th>Task</Th>
                <Th>Status</Th>
                <Th>Repository</Th>
                <Th align="right">Cost</Th>
                <Th>Created</Th>
                <Th>Trace</Th>
              </Tr>
            </THead>
            <TBody>
              {tasks.map((task) => (
                <Tr key={task.id}>
                  <Td>
                    {/* A spec can be 20k characters: clamp what is shown, keep the accessible name. */}
                    <Link className="line-clamp-2 break-words" to={`/tasks/${encodeURIComponent(task.id)}`}>
                      {task.spec}
                    </Link>
                    {task.escalated_from && (
                      <Link className="text-xs" to={`/tasks/${encodeURIComponent(task.escalated_from)}`}>
                        Escalated from a cheaper attempt
                      </Link>
                    )}
                  </Td>
                  <Td>
                    <StatusBadge status={task.status} />
                  </Td>
                  <Td mono>{task.target_repo ?? "—"}</Td>
                  <Td align="right">
                    <span className="tabular-nums">{formatUsd(task.cost_usd)}</span>
                  </Td>
                  <Td>
                    <span className="whitespace-nowrap tabular-nums">{formatDateTime(task.created_at)}</span>
                  </Td>
                  <Td>
                    {task.trace_id ? (
                      <a href={traceUrl(task.trace_id)} target="_blank" rel="noopener noreferrer">
                        Trace
                      </a>
                    ) : (
                      "—"
                    )}
                  </Td>
                </Tr>
              ))}
            </TBody>
          </Table>

          {hasNextPage && (
            <Button
              className="mt-4"
              onClick={() => tasksQuery.fetchNextPage()}
              loading={tasksQuery.isFetchingNextPage}
              loadingLabel="Loading…"
            >
              Load more
            </Button>
          )}
        </>
      )}
    </div>
  );
}
