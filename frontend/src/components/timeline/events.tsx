import { CheckCircle, TriangleAlert, XCircle } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { formatNumber, formatSeconds, formatUsd } from "../../lib/format";
import { Badge } from "../Badge";
import { CheckStatusBadge } from "../CheckStatusBadge";
import { EffectBadge } from "../EffectBadge";
import { ProvenanceBadge } from "../ProvenanceBadge";
import { StatusBadge } from "../StatusBadge";
import { CodeBlock, DescriptionList } from "../ui";

// One renderer per event type, over the payloads core/loop.py, core/approvals.py and
// core/cancel.py append. Payloads carry model and tool output, so every field is read
// defensively and a field that is not there is left out, never invented.
type Payload = Record<string, unknown>;

function text(value: unknown): string {
  return typeof value === "string" ? value : String(value ?? "");
}

function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function record(value: unknown): Payload {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as Payload) : {};
}

/** Any payload value as plain text: lists one per line, objects as "key: value". */
function plain(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (Array.isArray(value)) return value.map(plain).join("\n");
  if (typeof value === "object") {
    return Object.entries(value)
      .map(([key, item]) => `${key}: ${plain(item)}`)
      .join("\n");
  }
  return String(value);
}

function Fields({ value }: { value: unknown }) {
  return (
    <DescriptionList
      items={Object.entries(record(value)).map(([label, item]) => ({
        label,
        value: <span className="whitespace-pre-wrap">{plain(item)}</span>,
        mono: true,
      }))}
    />
  );
}

function Mono({ children }: { children: ReactNode }) {
  return <code className="font-mono text-xs wrap-anywhere">{children}</code>;
}

function Muted({ children }: { children: ReactNode }) {
  return <span className="text-xs tabular-nums text-fg-muted">{children}</span>;
}

function Line({ children }: { children: ReactNode }) {
  return <div className="flex flex-wrap items-center gap-x-3 gap-y-1">{children}</div>;
}

function Disclosure({ label, children }: { label: string; children: ReactNode }) {
  return (
    <details>
      <summary className="cursor-pointer text-xs text-fg-muted">{label}</summary>
      <div className="mt-1">{children}</div>
    </details>
  );
}

/** Another provider than the configured one answered (ADR-011), and why. */
function FallbackNote({ p }: { p: Payload }) {
  if (!p.fallback_from) return null;
  return (
    <p className="text-xs text-warn wrap-anywhere">
      Fallback from {text(p.fallback_from)}: {text(p.fallback_reason)}
    </p>
  );
}

const PLAN_PARTS = [
  ["Steps", "steps"],
  ["Likely files", "likely_files"],
  ["Risks", "risks"],
  ["Tests to add", "tests_to_add"],
] as const;

function PlanRecorded({ p }: { p: Payload }) {
  const plan = record(p.plan);
  return (
    <>
      <Line>
        <strong>Plan recorded</strong>
        <ProvenanceBadge kind="generated" />
        {Boolean(p.model) && <Mono>{text(p.model)}</Mono>}
        <Muted>{formatUsd(text(p.cost_usd))}</Muted>
      </Line>
      <FallbackNote p={p} />
      {p.malformed_reason ? (
        <p>The planner's answer was malformed: {text(p.malformed_reason)}</p>
      ) : (
        PLAN_PARTS.map(
          ([title, key]) =>
            list(plan[key]).length > 0 && (
              <div key={key}>
                <p className="text-xs text-fg-muted">{title}</p>
                <ul className="list-disc pl-5">
                  {list(plan[key]).map((item, index) => (
                    <li key={index}>{text(item)}</li>
                  ))}
                </ul>
              </div>
            ),
        )
      )}
    </>
  );
}

// ADR-010: the verdict is a model's answer. It is "Generated" whatever it says.
function VerifyVerdict({ p }: { p: Payload }) {
  return (
    <>
      <Line>
        {p.malformed ? (
          <Badge tone="danger" icon={TriangleAlert} label="Malformed verdict" />
        ) : p.passed === true ? (
          <Badge tone="ok" icon={CheckCircle} label="Approved" />
        ) : (
          <Badge tone="danger" icon={XCircle} label="Rejected" />
        )}
        <ProvenanceBadge kind="generated" detail="independent reviewer" />
        {Boolean(p.model) && <Mono>{text(p.model)}</Mono>}
        <Muted>{formatUsd(text(p.cost_usd))}</Muted>
      </Line>
      <FallbackNote p={p} />
    </>
  );
}

function ToolExecuted({ p }: { p: Payload }) {
  const output = text(p.output);
  const failed = p.ok === false;
  return (
    <>
      <Line>
        {p.effect === "rejected" ? (
          <Badge tone="danger" icon={XCircle} label="Rejected by reviewer" />
        ) : failed ? (
          <Badge tone="danger" icon={XCircle} label="Failed" />
        ) : (
          <Badge tone="ok" icon={CheckCircle} label="Succeeded" />
        )}
        <Mono>{text(p.tool)}</Mono>
        {typeof p.duration_ms === "number" && <Muted>{formatSeconds(p.duration_ms / 1000)}</Muted>}
      </Line>
      {/* A failure's output is the reason (a refusal carries the policy's), so it is not hidden. */}
      {output &&
        (failed ? (
          <CodeBlock>{output}</CodeBlock>
        ) : (
          <Disclosure label="Output">
            <CodeBlock>{output}</CodeBlock>
          </Disclosure>
        ))}
    </>
  );
}

/** The control plane's own choice, made by rules, so it carries no model provenance badge. */
function RouteChosen({ route }: { route: Payload }) {
  return (
    <Line>
      <Muted>Routed to</Muted>
      <Mono>{text(route.model) || "the default model"}</Mono>
      <Muted>{text(route.reason)}</Muted>
    </Line>
  );
}

const RENDERERS: Record<string, (p: Payload) => ReactNode> = {
  "task.created": (p) => (
    <>
      <Line>
        <strong>Task created</strong>
        <Muted>policy</Muted>
        <Mono>{text(p.policy_hash)}</Mono>
      </Line>
      {Boolean(p.route) && <RouteChosen route={record(p.route)} />}
    </>
  ),
  "plan.recorded": (p) => <PlanRecorded p={p} />,
  "iteration.started": (p) => <strong>Iteration {text(p.n)} started</strong>,
  // `raw_content` (the model's turn) stays behind "Raw".
  "model.called": (p) => (
    <>
      <Line>
        <strong>Model called</strong>
        <Mono>{text(p.model)}</Mono>
        <Muted>
          {formatNumber(p.tokens_in as number)} in · {formatNumber(p.tokens_out as number)} out ·{" "}
          {formatUsd(text(p.cost_usd))}
        </Muted>
        {Boolean(p.stop_reason) && <Muted>stop: {text(p.stop_reason)}</Muted>}
      </Line>
      <FallbackNote p={p} />
    </>
  ),
  "model.failed": (p) => (
    <>
      <Line>
        <Badge tone="danger" icon={XCircle} label="Model call failed" />
        <Mono>
          {text(p.provider)} {text(p.model)}
        </Mono>
        <Muted>
          {text(p.purpose)} · {text(p.error_type)}
          {p.status_code ? ` · HTTP ${text(p.status_code)}` : ""} ·{" "}
          {formatSeconds(typeof p.latency_ms === "number" ? p.latency_ms / 1000 : null)} · {formatUsd(text(p.cost_usd))}
        </Muted>
      </Line>
      {Boolean(p.detail) && <p className="wrap-anywhere">{text(p.detail)}</p>}
    </>
  ),
  "tool.requested": (p) => (
    <>
      <Line>
        <strong>Tool requested</strong>
        <Mono>{text(p.tool)}</Mono>
        <ProvenanceBadge kind="generated" />
      </Line>
      <Fields value={p.arguments} />
    </>
  ),
  // The event carries no reason: the rules are what decided.
  "policy.decided": (p) => {
    const rules = list(p.matched_rules).map(text);
    const paths = list(p.paths).filter((path): path is string => typeof path === "string");
    return (
      <>
        <Line>
          <EffectBadge effect={text(p.effect)} />
          {rules.length > 0 ? <Mono>{rules.join(", ")}</Mono> : <Muted>No rule matched</Muted>}
        </Line>
        <Line>
          <Mono>{text(p.tool)}</Mono>
          {paths.map((path, index) => (
            <Mono key={index}>{path}</Mono>
          ))}
          {Boolean(p.policy_hash) && <Muted>policy {text(p.policy_hash)}</Muted>}
        </Line>
      </>
    );
  },
  "tool.executed": (p) => <ToolExecuted p={p} />,
  "approval.requested": (p) => (
    <Line>
      <strong>Waiting for approval</strong>
      <Mono>{text(p.tool)}</Mono>
    </Line>
  ),
  "approval.granted": () => <strong>Approval granted</strong>,
  "approval.rejected": (p) => (
    <Line>
      <strong>Approval rejected</strong>
      {Boolean(p.note) && <span className="wrap-anywhere">{text(p.note)}</span>}
    </Line>
  ),
  "cancel.requested": () => <strong>Cancel requested</strong>,
  "verify.started": (p) => (
    <>
      <Line>
        <strong>Verification started</strong>
        <Muted>after {text(p.iterations)} iterations</Muted>
      </Line>
      {Boolean(p.summary) && (
        <>
          <Line>
            <span className="text-xs text-fg-muted">Agent summary</span>
            <ProvenanceBadge kind="generated" />
          </Line>
          <p className="whitespace-pre-wrap">{text(p.summary)}</p>
        </>
      )}
    </>
  ),
  "verify.recorded": (p) => (
    <Line>
      <strong>Check</strong>
      <Mono>{text(p.kind)}</Mono>
      <CheckStatusBadge status={text(p.status)} />
      <ProvenanceBadge kind="verified" />
    </Line>
  ),
  "verify.verdict": (p) => <VerifyVerdict p={p} />,
  // The body mixes what was measured with what models wrote (and labels each part itself), so
  // the event carries no badge of its own.
  "publish.requested": (p) => {
    const args = record(p.arguments);
    return (
      <>
        <Line>
          <strong>Pull request proposed by the control plane</strong>
          <span className="wrap-anywhere">{text(args.title)}</span>
          <Mono>{text(args.branch_slug)}</Mono>
        </Line>
        <ul>
          {list(args.paths).map((path, index) => (
            <li key={index}>
              <Mono>{text(path)}</Mono>
            </li>
          ))}
        </ul>
        {Boolean(args.body) && (
          <Disclosure label="Pull request body">
            <CodeBlock>{text(args.body)}</CodeBlock>
          </Disclosure>
        )}
      </>
    );
  },
  "publish.skipped": (p) => (
    <Line>
      <strong>Pull request skipped</strong>
      <span className="wrap-anywhere">{text(p.reason)}</span>
    </Line>
  ),
  // A refused publish after the workspace changed has no event of its own: it is this `reason`.
  "task.finished": (p) => (
    <>
      <Line>
        <strong>Task finished</strong>
        <StatusBadge status={text(p.status)} />
        <Muted>
          {text(p.iterations)} iterations · {formatUsd(text(p.cost_usd))}
        </Muted>
      </Line>
      {Boolean(p.reason) && <p className="wrap-anywhere">{text(p.reason)}</p>}
      {Boolean(p.escalated_to) && (
        <p>
          <Link to={`/tasks/${encodeURIComponent(text(p.escalated_to))}`}>Escalated to a stronger model</Link>
        </p>
      )}
    </>
  ),
};

export function EventBody({ type, payload }: { type: string; payload: unknown }) {
  const render = RENDERERS[type];
  if (render) return render(record(payload));
  return (
    <>
      <Mono>{type}</Mono>
      <Fields value={payload} />
    </>
  );
}
