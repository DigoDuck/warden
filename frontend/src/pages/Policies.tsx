import { useMutation, useQuery } from "@tanstack/react-query";
import { CircleAlert, Crosshair } from "lucide-react";
import { type FormEvent, useId, useRef, useState } from "react";
import { ApiError, apiFetch, missingScope } from "../api/client";
import type { Decision, HTTPValidationError, PolicyOut, PolicySimulateIn } from "../api/types";
import { EffectBadge } from "../components/EffectBadge";
import {
  Button,
  Card,
  DescriptionList,
  EmptyState,
  ErrorState,
  ForbiddenState,
  FormField,
  PageHeader,
  Table,
  TableSkeleton,
  TBody,
  Td,
  Th,
  THead,
  Tr,
} from "../components/ui";

// The API's own bounds (PolicySimulateIn).
const MAX_ARGS = 32;
const MAX_ARG_NAME = 128;
const MAX_ARG_VALUE = 4096;

type Rule = PolicyOut["rules"][number];

const conditionText = (value: unknown) =>
  Array.isArray(value) ? value.join(", ") : typeof value === "object" ? JSON.stringify(value) : String(value);

/** Every literal value the rules name for `field`, for the form's suggestions. */
function valuesOf(rules: Rule[], field: string): string[] {
  const values = rules.flatMap((rule) => [rule.when[field] ?? []].flat().map(String));
  return [...new Set(values)].filter((v) => v !== "*").sort();
}

const ruleAnchor = (id: string) => `rule-${id}`;

function Rules({ rules, matched }: { rules: Rule[]; matched: string[] }) {
  return (
    // Matched rows get a surface change here and a "Matched" label below: never colour alone.
    <Table aria-label="Policy rules" className="[&_tr[data-matched]]:bg-surface-raised">
      <THead>
        <Tr>
          <Th>Rule</Th>
          <Th>Effect</Th>
          <Th>When</Th>
          <Th>Scopes</Th>
          <Th>Reason</Th>
        </Tr>
      </THead>
      <TBody>
        {rules.map((rule) => {
          const isMatched = matched.includes(rule.id);
          const conditions = Object.entries(rule.when);
          return (
            <Tr key={rule.id} id={ruleAnchor(rule.id)} tabIndex={-1} data-matched={isMatched || undefined}>
              <Td mono>
                {rule.id}
                {isMatched && (
                  <span className="flex items-center gap-1 font-sans font-medium">
                    <Crosshair size={16} strokeWidth={1.5} aria-hidden="true" />
                    Matched
                  </span>
                )}
              </Td>
              <Td>
                <EffectBadge effect={rule.effect} />
              </Td>
              <Td>
                {conditions.length === 0 ? (
                  "Any call"
                ) : (
                  <ul>
                    {conditions.map(([field, value]) => (
                      <li key={field}>
                        {field}: <span className="font-mono text-xs wrap-anywhere">{conditionText(value)}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </Td>
              <Td mono>{rule.scopes.join(", ") || "—"}</Td>
              <Td>{rule.reason}</Td>
            </Tr>
          );
        })}
      </TBody>
    </Table>
  );
}

/** FastAPI's 422 body, grouped by the form field each error is about. */
function fieldErrors(error: unknown): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!(error instanceof ApiError) || error.status !== 422) return errors;
  for (const { loc, msg } of (error.body as HTTPValidationError | null)?.detail ?? []) {
    const [, field, key] = loc.map(String);
    const text = key === undefined ? msg : `${key}: ${msg}`;
    errors[field] = errors[field] ? `${errors[field]}. ${text}` : text;
  }
  return errors;
}

function Result({ decision }: { decision: Decision }) {
  return (
    <div className="mt-4 flex flex-col gap-3 border-t border-border-subtle pt-4">
      <div className="[&>span]:text-2xl [&_svg]:size-6">
        <EffectBadge effect={decision.effect} />
      </div>
      <p>{decision.reason}</p>
      {decision.matched_rules.length === 0 && <p>No rule matched; the default effect applied.</p>}
      <DescriptionList
        items={[
          {
            label: "Matched rules",
            value: decision.matched_rules.length
              ? decision.matched_rules.map((id) => (
                  <a key={id} href={`#${ruleAnchor(id)}`} className="mr-3 underline">
                    {id}
                  </a>
                ))
              : "None",
            mono: true,
          },
          { label: "Scopes released", value: decision.scopes?.join(", ") || "None", mono: true },
          { label: "Decided under policy hash", value: decision.policy_hash, mono: true },
        ]}
      />
      <p className="max-w-[72ch] text-sm text-fg-muted">
        Simulation: this is the engine's answer for exactly this context. The path is taken as written (no
        normalisation) and one path at a time, so a real multi-file call may be decided differently.
      </p>
    </div>
  );
}

interface Arg {
  key: number;
  name: string;
  value: string;
}

function Simulate({ rules, onDecision }: { rules: Rule[]; onDecision: (matched: string[]) => void }) {
  const [tool, setTool] = useState("");
  const [path, setPath] = useState("");
  const [role, setRole] = useState("");
  const [args, setArgs] = useState<Arg[]>([]);
  const [argsError, setArgsError] = useState<string>();
  const nextKey = useRef(0);
  const id = useId();

  const simulate = useMutation({
    mutationFn: (body: PolicySimulateIn) =>
      apiFetch<Decision>("/policies/simulate", { method: "POST", json: body }),
    onSuccess: (decision) => onDecision(decision.matched_rules),
  });

  // A result must never sit next to a context it was not computed for.
  function invalidate() {
    simulate.reset();
    setArgsError(undefined);
    onDecision([]);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const filled = args.filter((a) => a.name || a.value);
    if (filled.some((a) => !a.name)) return setArgsError("Every argument needs a name.");
    // They travel as an object, where a repeated name would silently drop a value.
    if (new Set(filled.map((a) => a.name)).size !== filled.length) {
      return setArgsError("Argument names must be unique.");
    }
    simulate.mutate({
      tool,
      path: path || null,
      user_role: role,
      args: Object.fromEntries(filled.map((a) => [a.name, a.value])),
    });
  }

  function editArg(key: number, change: Partial<Arg>) {
    setArgs(args.map((a) => (a.key === key ? { ...a, ...change } : a)));
  }

  const errors = fieldErrors(simulate.error);
  const argsMessage = argsError ?? errors.args;
  const failed = simulate.isError && Object.keys(errors).length === 0;

  return (
    <Card title="Simulate">
      <form onSubmit={submit} onChange={invalidate} noValidate className="flex max-w-[720px] flex-col gap-3">
        <FormField label="Tool" error={errors.tool}>
          {(control) => (
            <input {...control} list={`${id}-tools`} value={tool} onChange={(e) => setTool(e.target.value)} />
          )}
        </FormField>
        <FormField label="Path (optional)" hint="Workspace-relative, with / separators." error={errors.path}>
          {(control) => <input {...control} value={path} onChange={(e) => setPath(e.target.value)} />}
        </FormField>
        <FormField label="User role" error={errors.user_role}>
          {(control) => (
            <input {...control} list={`${id}-roles`} value={role} onChange={(e) => setRole(e.target.value)} />
          )}
        </FormField>
        <datalist id={`${id}-tools`}>
          {valuesOf(rules, "tool").map((v) => (
            <option key={v} value={v} />
          ))}
        </datalist>
        <datalist id={`${id}-roles`}>
          {[...new Set(["user", ...valuesOf(rules, "user.role")])].sort().map((v) => (
            <option key={v} value={v} />
          ))}
        </datalist>

        <fieldset aria-describedby={argsMessage ? `${id}-args-error` : undefined} className="flex flex-col gap-2">
          <legend className="mb-1 text-xs font-medium">Arguments (optional)</legend>
          {args.map((arg, index) => (
            <div key={arg.key} className="flex flex-wrap items-end gap-2">
              <FormField label={`Argument ${index + 1} name`}>
                {(control) => (
                  <input
                    {...control}
                    maxLength={MAX_ARG_NAME}
                    value={arg.name}
                    onChange={(e) => editArg(arg.key, { name: e.target.value })}
                  />
                )}
              </FormField>
              <FormField label={`Argument ${index + 1} value`}>
                {(control) => (
                  <input
                    {...control}
                    maxLength={MAX_ARG_VALUE}
                    value={arg.value}
                    onChange={(e) => editArg(arg.key, { value: e.target.value })}
                  />
                )}
              </FormField>
              <Button
                variant="ghost"
                size="sm"
                aria-label={`Remove argument ${index + 1}`}
                onClick={() => {
                  setArgs(args.filter((a) => a.key !== arg.key));
                  invalidate();
                }}
              >
                Remove
              </Button>
            </div>
          ))}
          {argsMessage && (
            <p id={`${id}-args-error`} role="alert" className="flex items-center gap-1 text-xs text-danger">
              <CircleAlert size={16} strokeWidth={1.5} aria-hidden="true" />
              {argsMessage}
            </p>
          )}
          <div>
            <Button
              size="sm"
              disabled={args.length >= MAX_ARGS}
              onClick={() => {
                setArgs([...args, { key: nextKey.current++, name: "", value: "" }]);
                invalidate();
              }}
            >
              Add argument
            </Button>
          </div>
        </fieldset>

        <div>
          <Button type="submit" variant="primary" loading={simulate.isPending} loadingLabel="Simulating…">
            Simulate
          </Button>
        </div>
      </form>

      {failed && (
        <p role="alert" className="mt-3 flex items-center gap-2 text-danger">
          <CircleAlert size={16} strokeWidth={1.5} aria-hidden="true" />
          Could not simulate.{simulate.error instanceof ApiError && ` (HTTP ${simulate.error.status})`}
        </p>
      )}
      <div role="status" aria-label="Simulation result">
        {simulate.data && <Result decision={simulate.data} />}
      </div>
    </Card>
  );
}

export function Policies() {
  const [matched, setMatched] = useState<string[]>([]);
  const query = useQuery({ queryKey: ["policies"], queryFn: () => apiFetch<PolicyOut>("/policies") });
  const status = query.error instanceof ApiError ? query.error.status : undefined;
  const policy = query.data;

  return (
    <div>
      <PageHeader
        title="Policies"
        description="What agents may do. Read-only here: the policy changes by commit."
      />

      {query.isLoading && <TableSkeleton rows={6} cols={5} />}

      {query.isError &&
        !policy &&
        (status === 403 ? (
          <ForbiddenState scope={missingScope(query.error) ?? "policies:read"} />
        ) : (
          <ErrorState message="Could not load the policy." status={status} onRetry={() => query.refetch()} />
        ))}

      {policy && (
        <div className="flex flex-col gap-4">
          <Card>
            <DescriptionList
              items={[
                { label: "Default effect", value: <EffectBadge effect={policy.default} /> },
                { label: "Rules loaded", value: policy.rules.length },
                { label: "Policy hash", value: policy.policy_hash, mono: true },
              ]}
            />
            <p className="mt-2 text-xs text-fg-muted">
              Every <code className="font-mono">policy.decided</code> event carries this hash, so a past decision can
              be matched to the rules shown here.
            </p>
          </Card>

          <section>
            <h2 className="mb-1">Rules</h2>
            <p className="text-sm text-fg-muted">Default deny. Rule order does not matter.</p>
            <p className="mb-2 text-sm text-fg-muted">
              Every matching rule is collected and the most restrictive effect wins.
            </p>
            {policy.rules.length === 0 ? (
              <EmptyState title="No rules loaded." description="Every call gets the default effect." />
            ) : (
              <Rules rules={policy.rules} matched={matched} />
            )}
          </section>

          <Simulate rules={policy.rules} onDecision={setMatched} />
        </div>
      )}
    </div>
  );
}
