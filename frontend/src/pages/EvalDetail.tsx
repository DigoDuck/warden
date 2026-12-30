import { useQuery } from "@tanstack/react-query";
import { ArrowUpRight, CheckCircle, CircleSlash, TriangleAlert, XCircle } from "lucide-react";
import type { ReactNode } from "react";
import { useParams } from "react-router-dom";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { ExperimentOut } from "../api/types";
import { Badge } from "../components/Badge";
import {
  ButtonLink,
  EmptyState,
  ErrorState,
  ForbiddenState,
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
import { formatDateTime, formatNumber, formatPercent, formatSeconds, formatUsd } from "../lib/format";
import { STRATEGIES } from "../lib/strategies";

type Arm = ExperimentOut["arms"][number];
type ItemResult = ExperimentOut["items"][number]["results"][number];

const REVIEWERS: Record<string, string> = {
  independent: "Independent reviewer",
  coder_self: "The coder itself",
};

const armKey = (arm: Pick<Arm, "strategy" | "effort">) => `${arm.strategy}:${arm.effort}`;

function ArmName({ arm }: { arm: Arm }) {
  return (
    <>
      {STRATEGIES[arm.strategy].label} <span className="text-xs text-fg-muted">
        effort {arm.effort}
        {arm.runs > 1 && `, ${arm.runs} rounds`}
      </span>
    </>
  );
}

/** Something that changes how every number on the page should be read. */
function Caveat({ children }: { children: ReactNode }) {
  return (
    <p
      role="note"
      className="mb-4 flex max-w-[72ch] items-start gap-2 rounded-md border border-border-subtle bg-surface p-3 text-sm"
    >
      <TriangleAlert size={16} strokeWidth={1.5} aria-hidden="true" className="mt-0.5 shrink-0 text-warn" />
      <span>{children}</span>
    </p>
  );
}

/** One measure, one color, and the value written beside it: the table is its own chart. */
function CostBar({ cost, max }: { cost: string | null; max: number }) {
  return (
    <div className="flex items-center gap-3">
      <div aria-hidden="true" className="h-2 w-40">
        {/* No success has no price. A bar of length zero would read as "free". */}
        {cost !== null && max > 0 && (
          <div
            data-testid="bar"
            className="h-2 rounded-r-sm bg-chart-1"
            style={{ width: `${(Number(cost) / max) * 100}%` }}
          />
        )}
      </div>
      <span className="tabular-nums">{formatUsd(cost)}</span>
    </div>
  );
}

function Arms({ arms }: { arms: Arm[] }) {
  const max = Math.max(0, ...arms.map((a) => Number(a.cost_per_success ?? 0)));
  return (
    <Table aria-label="Arms compared">
      <THead>
        <Tr>
          <Th>Arm</Th>
          <Th align="right">Succeeded</Th>
          <Th>Cost per success</Th>
          <Th align="right">Cost per task</Th>
          <Th align="right">Latency p50</Th>
          <Th align="right">Escalated</Th>
          <Th align="right">Review share of cost</Th>
        </Tr>
      </THead>
      <TBody>
        {arms.map((arm) => (
          <Tr key={armKey(arm)}>
            <Th scope="row">
              <ArmName arm={arm} />
            </Th>
            <Td align="right">
              <span className="tabular-nums">
                {arm.successes}/{arm.scored}
              </span>
            </Td>
            <Td>
              <CostBar cost={arm.cost_per_success} max={max} />
            </Td>
            <Td align="right">{formatUsd(arm.cost_per_task)}</Td>
            <Td align="right">{formatSeconds(arm.latency_p50_s)}</Td>
            <Td align="right">{formatPercent(arm.escalation_rate)}</Td>
            <Td align="right">{formatPercent(arm.review_share)}</Td>
          </Tr>
        ))}
      </TBody>
    </Table>
  );
}

function Reviewers({ reviewers }: { reviewers: ExperimentOut["reviewers"] }) {
  return (
    <>
      <h2 className="mt-8 mb-1">Reviewers</h2>
      <p className="mb-2 max-w-[72ch] text-sm text-fg-muted">
        Both judged the same changes, including the ones an escalation replaced. An escaped defect passed every check
        and the reviewer, and a hidden test caught it. A false rejection had every check green and passed the hidden
        test.
      </p>
      <Table aria-label="Reviewers compared">
        <THead>
          <Tr>
            <Th>Reviewer</Th>
            <Th align="right">Changes judged</Th>
            <Th align="right">Escaped defects</Th>
            <Th align="right">False rejections</Th>
          </Tr>
        </THead>
        <TBody>
          {reviewers.map((r) => (
            <Tr key={r.verifier}>
              <Th scope="row">{REVIEWERS[r.verifier] ?? r.verifier}</Th>
              <Td align="right">{formatNumber(r.judged)}</Td>
              <Td align="right">{formatNumber(r.escaped_defects)}</Td>
              <Td align="right">{formatNumber(r.false_rejections)}</Td>
            </Tr>
          ))}
        </TBody>
      </Table>
    </>
  );
}

function Outcome({ result }: { result: ItemResult }) {
  if (result.state === "skipped") return <Badge tone="muted" icon={CircleSlash} label="Skipped" />;
  if (result.state === "error") return <Badge tone="caution" icon={TriangleAlert} label="Not scored" />;
  return result.success ? (
    <Badge tone="ok" icon={CheckCircle} label="Passed" />
  ) : (
    <Badge tone="danger" icon={XCircle} label="Failed" />
  );
}

function ItemCell({ results }: { results: ItemResult[] }) {
  if (results.length === 0) return "—";
  return (
    <ul className="flex flex-col gap-1">
      {/* The rounds of an arm are only told apart by their order. */}
      {results.map((r, round) => (
        <li key={round} className="flex flex-wrap items-center gap-x-2">
          <Outcome result={r} />
          {r.state === "done" && <span className="text-xs tabular-nums text-fg-muted">{formatUsd(r.cost_usd)}</span>}
          {r.escalated && (
            <span className="inline-flex items-center gap-0.5 text-xs text-fg-muted">
              <ArrowUpRight size={16} strokeWidth={1.5} aria-hidden="true" />
              escalated
            </span>
          )}
          {r.failure_category && <span className="font-mono text-xs text-fg-muted">{r.failure_category}</span>}
          {/* Why it has no score. For a scored one it is the last line of a test run, which says less. */}
          {r.state !== "done" && <span className="text-xs wrap-anywhere text-fg-muted">{r.detail}</span>}
        </li>
      ))}
    </ul>
  );
}

function Items({ experiment }: { experiment: ExperimentOut }) {
  return (
    <>
      <h2 className="mt-8 mb-2">Results by task</h2>
      <Table aria-label="Results by task">
        <THead>
          <Tr>
            <Th>Task</Th>
            {experiment.arms.map((arm) => (
              <Th key={armKey(arm)}>
                <ArmName arm={arm} />
              </Th>
            ))}
          </Tr>
        </THead>
        <TBody>
          {experiment.items.map(({ item, results }) => (
            <Tr key={item}>
              <Th scope="row">
                <span className="font-mono text-xs whitespace-nowrap">{item}</span>
              </Th>
              {experiment.arms.map((arm) => (
                <Td key={armKey(arm)}>
                  <ItemCell results={results.filter((r) => armKey(r) === armKey(arm))} />
                </Td>
              ))}
            </Tr>
          ))}
        </TBody>
      </Table>
    </>
  );
}

function Experiment({ experiment: e }: { experiment: ExperimentOut }) {
  const total = e.compared.length + e.left_out.length;
  const scored = e.arms[0]?.scored ?? 0;
  return (
    <>
      {e.rehearsal && (
        <Caveat>This is a rehearsal: the model was scripted, so these numbers measure nothing.</Caveat>
      )}
      {!e.finished && <Caveat>A run of this experiment did not finish, so some tasks are missing.</Caveat>}

      <div className="mb-6 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatTile
          label="Tasks compared"
          value={`${e.compared.length} of ${total}`}
          hint="the ones every arm finished"
        />
        <StatTile label="Total cost" value={formatUsd(e.cost_total)} hint="every model call of every arm" />
        <StatTile label="Strongest model" value={e.strong_model} hint="also the reviewer in every arm" />
        <StatTile label="Cheaper model" value={e.cheap_model ?? "—"} />
      </div>

      <h2 className="mb-1">Arms</h2>
      <p className="mb-2 max-w-[72ch] text-sm text-fg-muted">
        {/* The reader's first question is who won. With this few tasks the answer is often nobody. */}
        {scored} scored {scored === 1 ? "result" : "results"} per arm: a difference of one or two successes is noise,
        not a winner.
        {e.left_out.length > 0 && (
          <>
            {" "}
            Left out: <span className="font-mono text-xs">{e.left_out.join(", ")}</span>.
          </>
        )}
      </p>
      <Arms arms={e.arms} />
      {e.reviewers.length > 0 && <Reviewers reviewers={e.reviewers} />}
      <Items experiment={e} />
    </>
  );
}

export function EvalDetail() {
  const { id = "" } = useParams<{ id: string }>();
  const query = useQuery({
    queryKey: ["evals", id],
    // Encoded again, like TaskDetail: a crafted link stays one path segment.
    queryFn: () => apiFetch<ExperimentOut>(`/evals/experiments/${encodeURIComponent(id)}`),
  });
  const status = query.error instanceof ApiError ? query.error.status : undefined;
  const back = <ButtonLink to="/evals">All experiments</ButtonLink>;

  return (
    <div>
      <PageHeader
        title={id}
        description={
          query.data &&
          `${query.data.dataset}, started ${formatDateTime(query.data.started_at)}, commit ${query.data.git_shas.join(", ")}`
        }
        actions={back}
      />

      {query.isLoading && <TableSkeleton rows={6} cols={5} />}

      {status === 404 && <EmptyState title="Experiment not found." />}
      {status === 403 && <ForbiddenState scope={missingScope(query.error) ?? "tasks:read"} />}
      {query.isError && status !== 404 && status !== 403 && (
        <ErrorState message="Could not load the experiment." status={status} onRetry={() => query.refetch()} />
      )}

      {query.data && <Experiment experiment={query.data} />}
    </div>
  );
}
