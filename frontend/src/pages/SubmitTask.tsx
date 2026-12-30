import { useMutation } from "@tanstack/react-query";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ApiError, apiFetch } from "../api/client";
import type { HTTPValidationError, TaskCreate, TaskOut } from "../api/types";
import { Button, FormField, PageHeader } from "../components/ui";
import { STRATEGIES, STRATEGY_NAMES, type Strategy } from "../lib/strategies";

function submitTask(body: TaskCreate): Promise<TaskOut> {
  return apiFetch<TaskOut>("/tasks", {
    method: "POST",
    json: body,
    // One key per submit attempt: crypto.randomUUID() is a native platform feature
    // (Web Crypto API), no uuid dependency needed for this.
    headers: { "Idempotency-Key": crypto.randomUUID() },
  });
}

// Mirrors BudgetIn in warden/api/schemas.py. `key` is also the last part of the API's error `loc`.
const LIMITS = [
  {
    key: "max_usd",
    label: "Max cost (USD)",
    mode: "decimal",
    rule: "Enter a number greater than 0.",
    valid: (n: number) => n > 0,
  },
  {
    key: "max_iterations",
    label: "Max iterations",
    mode: "numeric",
    rule: "Enter a whole number from 1 to 1000.",
    valid: (n: number) => Number.isInteger(n) && n > 0 && n <= 1000,
  },
  {
    key: "max_seconds",
    label: "Max duration (seconds)",
    mode: "decimal",
    rule: "Enter a number greater than 0 and at most 86400.",
    valid: (n: number) => n > 0 && n <= 86_400,
  },
] as const;

type LimitKey = (typeof LIMITS)[number]["key"];
type Errors = Record<string, string>;

// The API's own bound on `experiment_id`.
const LABEL_PATTERN = /^[A-Za-z0-9._-]{1,64}$/;

const FIELDS = ["spec", "target_repo", "routing_strategy", "experiment_id", ...LIMITS.map((limit) => limit.key)];

/** The 422 list this API answers with (warden.api.app's handler), split by the field it names.
 * A message about anything that has no field here is kept apart so it is still shown. */
function serverErrors(error: unknown): { fields: Errors; other: string[] } {
  const fields: Errors = {};
  const other: string[] = [];
  if (error instanceof ApiError && error.status === 422) {
    for (const item of (error.body as HTTPValidationError | null)?.detail ?? []) {
      const field = String(item.loc.at(-1));
      if (item.loc[0] === "body" && FIELDS.includes(field)) fields[field] = item.msg;
      else other.push(item.msg);
    }
  }
  return { fields, other };
}

export function SubmitTask() {
  const navigate = useNavigate();
  const form = useRef<HTMLFormElement>(null);
  const [spec, setSpec] = useState("");
  const [targetRepo, setTargetRepo] = useState("");
  // Text inputs, not type="number": a number input reports "" for something like "1e", which
  // would drop the limit silently and submit the task without it.
  const [limits, setLimits] = useState<Record<LimitKey, string>>({
    max_usd: "",
    max_iterations: "",
    max_seconds: "",
  });
  const [strategy, setStrategy] = useState<Strategy | "">("");
  const [label, setLabel] = useState("");
  const [clientErrors, setClientErrors] = useState<Errors>({});

  const { mutate, reset, isPending, error } = useMutation({
    mutationFn: submitTask,
    onSuccess: (task) => navigate(`/tasks/${task.id}`),
  });

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const errors: Errors = {};
    const trimmedSpec = spec.trim();
    if (trimmedSpec.length === 0) errors.spec = "Describe the task before submitting.";

    const budget: NonNullable<TaskCreate["budget"]> = {};
    for (const { key, rule, valid } of LIMITS) {
      const text = limits[key].trim();
      if (!text) continue;
      const value = Number(text);
      if (Number.isFinite(value) && valid(value)) budget[key] = value;
      else errors[key] = rule;
    }

    const trimmedLabel = label.trim();
    if (trimmedLabel && !LABEL_PATTERN.test(trimmedLabel))
      errors.experiment_id = "Use up to 64 letters, digits, dots, hyphens or underscores, with no spaces.";

    setClientErrors(errors);
    if (Object.keys(errors).length > 0) {
      reset(); // a previous answer from the server no longer describes what is on screen
      return;
    }
    mutate({
      spec: trimmedSpec,
      target_repo: targetRepo.trim() || undefined,
      budget: Object.keys(budget).length > 0 ? budget : undefined,
      routing_strategy: strategy || undefined,
      experiment_id: trimmedLabel || undefined,
    });
  }

  const server = serverErrors(error);
  const errors = { ...server.fields, ...clientErrors };
  const hasFieldErrors = Object.keys(errors).length > 0;
  // 429 is the spend cap (warden.api.routes_tasks.submit_task): a known state with its own message.
  const isSpendCapped = error instanceof ApiError && error.status === 429;
  const isUnexpectedError =
    error !== null && !(error instanceof ApiError && (error.status === 422 || error.status === 429));

  // Move to the first field in error, so its message is read out and it can be fixed at once.
  useEffect(() => {
    form.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
  }, [clientErrors, error]);

  return (
    <div className="max-w-[720px]">
      <PageHeader title="New task" />
      <form ref={form} onSubmit={handleSubmit} noValidate className="flex flex-col gap-4">
        <FormField label="Task description" error={errors.spec}>
          {(control) => (
            <textarea {...control} required rows={8} value={spec} onChange={(e) => setSpec(e.target.value)} />
          )}
        </FormField>
        <FormField label="Target repository" hint="Optional." error={errors.target_repo}>
          {(control) => (
            <input {...control} type="text" value={targetRepo} onChange={(e) => setTargetRepo(e.target.value)} />
          )}
        </FormField>

        <FormField
          label="Model strategy"
          hint={strategy ? STRATEGIES[strategy].hint : "The worker's configured model does the task."}
          error={errors.routing_strategy}
        >
          {(control) => (
            <select {...control} value={strategy} onChange={(e) => setStrategy(e.target.value as Strategy | "")}>
              <option value="">Default</option>
              {STRATEGY_NAMES.map((name) => (
                <option key={name} value={name}>
                  {STRATEGIES[name].label}
                </option>
              ))}
            </select>
          )}
        </FormField>
        <FormField
          label="Experiment label"
          hint="Optional. Shown on the task, to recognize the ones made for the same comparison."
          error={errors.experiment_id}
        >
          {(control) => <input {...control} type="text" value={label} onChange={(e) => setLabel(e.target.value)} />}
        </FormField>

        <fieldset className="flex flex-col gap-2">
          <legend className="font-semibold">Budget</legend>
          <p className="text-sm text-fg-muted">
            All optional. A limit here can only tighten the server's own limits, never raise them.
          </p>
          <div className="grid gap-3 sm:grid-cols-3">
            {LIMITS.map(({ key, label, mode }) => (
              <FormField key={key} label={label} error={errors[key]}>
                {(control) => (
                  <input
                    {...control}
                    type="text"
                    inputMode={mode}
                    className="w-full"
                    value={limits[key]}
                    onChange={(e) => setLimits({ ...limits, [key]: e.target.value })}
                  />
                )}
              </FormField>
            ))}
          </div>
        </fieldset>

        {(hasFieldErrors || server.other.length > 0 || isSpendCapped || isUnexpectedError) && (
          <div role="alert" className="text-danger">
            {hasFieldErrors && <p>The task was not created. Check the highlighted fields.</p>}
            {server.other.map((message) => (
              <p key={message}>{message}</p>
            ))}
            {isSpendCapped && (
              <p>
                The spend cap for the last 24 hours was reached. The task was not created; try again later.
              </p>
            )}
            {isUnexpectedError && <p>Could not submit the task. Try again.</p>}
          </div>
        )}

        <Button type="submit" variant="primary" className="self-start" loading={isPending} loadingLabel="Submitting…">
          Submit task
        </Button>
      </form>
    </div>
  );
}
