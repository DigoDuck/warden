import { useInfiniteQuery, useMutation } from "@tanstack/react-query";
import { CheckCircle, ChevronDown, ChevronRight, ShieldX } from "lucide-react";
import { type FormEvent, Fragment, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { AuditEntryOut, AuditListOut, AuditVerifyOut } from "../api/types";
import {
  Button,
  DescriptionList,
  EmptyState,
  ErrorState,
  ForbiddenState,
  FormField,
  JsonView,
  PageHeader,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
} from "../components/ui";
import { formatDateTime, formatNumber } from "../lib/format";

// The names are the API's query parameters, and also the page's own URL parameters.
const FILTERS = [
  { name: "action", label: "Action" },
  { name: "actor_id", label: "Actor id" },
  { name: "target_type", label: "Target type" },
  { name: "target_id", label: "Target id" },
  { name: "since", label: "Since", time: true },
  { name: "until", label: "Until", time: true },
] as const;

/** ISO instant to the `datetime-local` form, in the operator's zone. */
function toLocalInput(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

function toDraft(params: URLSearchParams): Record<string, string> {
  return Object.fromEntries(
    FILTERS.map((f) => {
      const value = params.get(f.name) ?? "";
      return [f.name, "time" in f ? toLocalInput(value) : value];
    }),
  );
}

function statusOf(error: unknown): number | undefined {
  return error instanceof ApiError ? error.status : undefined;
}

function httpSuffix(error: unknown): string {
  const status = statusOf(error);
  return status === undefined ? "" : ` (HTTP ${status})`;
}

function Filters({ params, apply }: { params: URLSearchParams; apply: (next: Record<string, string>) => void }) {
  const search = params.toString();
  const [draft, setDraft] = useState(() => toDraft(params));
  // Follow the URL (Back, Clear, jump to a row) without remounting the form, which would drop focus.
  const [seen, setSeen] = useState(search);
  if (seen !== search) {
    setSeen(search);
    setDraft(toDraft(params));
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const next: Record<string, string> = {};
    for (const f of FILTERS) {
      const value = draft[f.name].trim();
      if (!value) continue;
      // The API refuses naive datetimes. The inputs have minute precision, so "until" covers
      // the whole minute that was picked.
      next[f.name] =
        "time" in f ? new Date(f.name === "until" ? `${value}:59.999` : value).toISOString() : value;
    }
    apply(next);
  }

  return (
    <form onSubmit={submit} className="mb-4 flex flex-wrap items-end gap-3">
      {FILTERS.map((f) => (
        <FormField key={f.name} label={f.label}>
          {(control) => (
            <input
              {...control}
              type={"time" in f ? "datetime-local" : "text"}
              value={draft[f.name]}
              onChange={(e) => setDraft({ ...draft, [f.name]: e.target.value })}
              className={"time" in f ? "" : "w-40"}
            />
          )}
        </FormField>
      ))}
      <Button type="submit">Apply</Button>
      {search && (
        <Button variant="ghost" onClick={() => apply({})}>
          Clear filters
        </Button>
      )}
    </form>
  );
}

function Details({ entry }: { entry: AuditEntryOut }) {
  const items = Object.entries(entry.details).map(([label, value]) => ({
    label,
    value: typeof value === "object" && value !== null ? "Nested value, see Raw" : String(value),
  }));
  return (
    <div className="flex flex-col gap-3 py-1">
      {items.length > 0 ? <DescriptionList items={items} /> : <p className="text-fg-muted">No details.</p>}
      <details>
        <summary className="cursor-pointer text-xs font-medium">Raw</summary>
        <JsonView value={entry.details} />
      </details>
      <DescriptionList
        items={[
          { label: "Previous hash (prev_hash)", value: entry.prev_hash, mono: true },
          { label: "Hash (hash)", value: entry.hash, mono: true },
        ]}
      />
    </div>
  );
}

interface EntriesProps {
  entries: AuditEntryOut[];
  open: Set<number>;
  toggle: (id: number) => void;
  brokenId: number | null | undefined;
}

function Entries({ entries, open, toggle, brokenId }: EntriesProps) {
  return (
    <Table aria-label="Audit entries">
      <THead>
        <Tr>
          <Th>Entry</Th>
          <Th>Time</Th>
          <Th>Actor</Th>
          <Th>Action</Th>
          <Th>Target</Th>
        </Tr>
      </THead>
      <TBody>
        {entries.map((e) => {
          const expanded = open.has(e.id);
          const Chevron = expanded ? ChevronDown : ChevronRight;
          return (
            <Fragment key={e.id}>
              <Tr>
                <Td>
                  <Button
                    variant="ghost"
                    size="sm"
                    aria-expanded={expanded}
                    aria-label={`Details of entry ${e.id}`}
                    onClick={() => toggle(e.id)}
                  >
                    <Chevron size={16} strokeWidth={1.5} aria-hidden="true" />#{e.id}
                  </Button>
                  {e.id === brokenId && (
                    <span className="inline-flex items-center gap-1 font-medium text-danger">
                      <ShieldX size={16} strokeWidth={1.5} aria-hidden="true" />
                      Broken
                    </span>
                  )}
                </Td>
                <Td>{formatDateTime(e.ts)}</Td>
                <Td>
                  {e.actor_type} <span className="font-mono text-xs wrap-anywhere">{e.actor_id}</span>
                </Td>
                <Td mono>{e.action}</Td>
                <Td>
                  {e.target_type ?? "—"}{" "}
                  <span className="font-mono text-xs wrap-anywhere">
                    {e.target_type === "task" && e.target_id ? (
                      <Link to={`/tasks/${encodeURIComponent(e.target_id)}`}>{e.target_id}</Link>
                    ) : (
                      e.target_id
                    )}
                  </span>
                </Td>
              </Tr>
              {expanded && (
                <Tr>
                  <Td colSpan={5}>
                    <Details entry={e} />
                  </Td>
                </Tr>
              )}
            </Fragment>
          );
        })}
      </TBody>
    </Table>
  );
}

export function Audit() {
  const [params, setParams] = useSearchParams();
  const [open, setOpen] = useState<Set<number>>(new Set());
  const search = params.toString();

  const query = useInfiniteQuery({
    queryKey: ["audit", search],
    queryFn: ({ pageParam }) => {
      const qs = new URLSearchParams(search);
      if (pageParam !== null) qs.set("before_id", String(pageParam));
      return apiFetch<AuditListOut>(qs.size ? `/audit?${qs}` : "/audit");
    },
    initialPageParam: null as number | null,
    getNextPageParam: (last) => last.next_before_id,
  });
  const verify = useMutation({ mutationFn: () => apiFetch<AuditVerifyOut>("/audit/verify") });

  const entries = query.data?.pages.flatMap((p) => p.entries) ?? [];
  const result = verify.data;
  const brokenId = result?.broken_row_id;

  function toggle(id: number) {
    setOpen((current) => {
      const next = new Set(current);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  }

  function jumpTo(id: number) {
    // Only the cursor: any other filter could hide the row being looked for.
    setParams({ before_id: String(id + 1) });
    setOpen((current) => new Set(current).add(id));
  }

  return (
    <div>
      <PageHeader
        title="Audit log"
        description="Append-only, hash-chained record of what was done, by whom and to what."
        actions={
          <Button loading={verify.isPending} loadingLabel="Verifying…" onClick={() => verify.mutate()}>
            Verify chain
          </Button>
        }
      />

      <div className="mb-4 flex flex-col gap-1">
        <div role="status">
          {result?.ok && !verify.isPending && (
            <p className="flex items-center gap-2 font-medium text-ok">
              <CheckCircle size={16} strokeWidth={1.5} aria-hidden="true" />
              Chain intact · {formatNumber(result.rows_checked)} rows checked
            </p>
          )}
        </div>
        {result && !result.ok && !verify.isPending && (
          <div role="alert" className="flex flex-wrap items-center gap-3">
            <p className="flex items-center gap-2 font-medium text-danger">
              <ShieldX size={16} strokeWidth={1.5} aria-hidden="true" />
              Chain broken at row #{brokenId}: {result.reason}
            </p>
            {brokenId != null && (
              <Button size="sm" onClick={() => jumpTo(brokenId)}>
                Show row #{brokenId}
              </Button>
            )}
          </div>
        )}
        {verify.isError && (
          <p role="alert" className="flex items-center gap-2 text-danger">
            <ShieldX size={16} strokeWidth={1.5} aria-hidden="true" />
            Could not verify the chain.{httpSuffix(verify.error)}
          </p>
        )}
        <p className="max-w-[72ch] text-xs text-fg-muted">
          Verification checks that the stored rows are consistent with each other (tamper-evident). It cannot tell
          whether rows were deleted from the end.
        </p>
      </div>

      <Filters params={params} apply={setParams} />

      {query.isLoading && <TableSkeleton rows={8} cols={5} />}

      {query.isError &&
        !query.data &&
        (statusOf(query.error) === 403 ? (
          <ForbiddenState scope={missingScope(query.error) ?? "audit:read"} />
        ) : (
          <ErrorState
            message="Could not load the audit log."
            status={statusOf(query.error)}
            onRetry={() => query.refetch()}
          />
        ))}

      {query.data && entries.length === 0 && (
        <EmptyState title={search ? "No entry matches these filters." : "No audit entries yet."} />
      )}

      {entries.length > 0 && <Entries entries={entries} open={open} toggle={toggle} brokenId={brokenId} />}

      {query.hasNextPage && (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <Button loading={query.isFetchingNextPage} loadingLabel="Loading older…" onClick={() => query.fetchNextPage()}>
            Load older
          </Button>
          {query.isFetchNextPageError && (
            <p role="alert" className="text-danger">
              Could not load older entries.{httpSuffix(query.error)}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
