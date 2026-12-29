import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, apiFetch } from "../../api/client";
import type { components } from "../../api/schema";
import { formatDateTime, formatUsd } from "../../lib/format";
import { EffectBadge } from "../EffectBadge";
import { ProvenanceBadge } from "../ProvenanceBadge";
import { Button, Card, CodeBlock, ConfirmDialog, DescriptionList, FormField, JsonView, useToast } from "../ui";

export type Approval = components["schemas"]["ApprovalDetailOut"];

// Longer patches start collapsed, so the decision and the note stay on screen.
const OPEN_DIFF_LINES = 30;
// What `core/events.py::redact_args` leaves where it cut a long argument.
const CUT_MARKER = /\[truncated: \d+ chars\]$/;

function asText(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value) && value.every((item) => typeof item === "string")) return value.join("\n");
  return JSON.stringify(value);
}

function Arguments({ approval }: { approval: Approval }) {
  const { title, body, ...others } = approval.args_safe;
  const pullRequest = approval.tool === "github.open_pr" && typeof title === "string" && typeof body === "string";
  const items = Object.entries(pullRequest ? others : approval.args_safe).map(([label, value]) => ({
    label,
    value: <span className="whitespace-pre-wrap">{asText(value)}</span>,
    mono: true,
  }));

  return (
    <div className="flex flex-col gap-3">
      {!approval.is_publication && (
        <div>
          <ProvenanceBadge kind="generated" detail="arguments written by the agent" />
        </div>
      )}
      {pullRequest && (
        <div className="flex max-w-[72ch] flex-col gap-2 wrap-anywhere">
          <p className="font-medium">{title}</p>
          {/* Model and control plane text: rendered as text, never as markup. */}
          <div className="text-sm whitespace-pre-wrap">{body}</div>
          {CUT_MARKER.test(body) && (
            <p className="text-xs text-warn">
              The body is cut here. The full text is in the publish.requested event on the task page.
            </p>
          )}
        </div>
      )}
      {items.length > 0 && <DescriptionList items={items} />}
      <details>
        <summary className="cursor-pointer text-xs text-fg-muted">Raw</summary>
        <JsonView value={approval.args_safe} />
      </details>
    </div>
  );
}

function Diff({ diff }: { diff: Approval["diff"] }) {
  if (!diff) {
    return <p className="text-sm text-warn">No diff preview for this pull request. Check the task before deciding.</p>;
  }
  return (
    <details open={diff.patch.split("\n").length <= OPEN_DIFF_LINES}>
      <summary className="cursor-pointer text-sm font-medium tabular-nums">
        Diff preview: {diff.files_changed} {diff.files_changed === 1 ? "file" : "files"}, +{diff.additions} −
        {diff.deletions}
      </summary>
      <div className="mt-2 flex flex-col gap-2">
        <ProvenanceBadge kind="verified" detail="against the workspace the task started from" />
        <CodeBlock>{diff.patch}</CodeBlock>
        {diff.truncated && (
          <p className="text-xs text-warn">The preview is cut. The task page has the recorded diff evidence.</p>
        )}
      </div>
    </details>
  );
}

export function ApprovalCard({ approval, onStale }: { approval: Approval; onStale: (message: string) => void }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const noteRef = useRef<HTMLTextAreaElement>(null);
  const [note, setNote] = useState("");
  const [noteError, setNoteError] = useState<string>();
  const [failure, setFailure] = useState<string>();
  const [confirming, setConfirming] = useState<"approve" | "reject">();

  const decide = useMutation({
    mutationFn: (action: "approve" | "reject") =>
      apiFetch(`/approvals/${approval.id}/${action}`, { method: "POST", json: { note: note.trim() || null } }),
    onSuccess: (_data, action) => {
      // Names the decision: "Approval recorded" after a rejection reads as the opposite.
      toast.show(action === "approve" ? "Approved." : "Rejected.");
      return queryClient.invalidateQueries({ queryKey: ["approvals"] });
    },
    onError: (error) => {
      const status = error instanceof ApiError ? error.status : undefined;
      if (status === 409) {
        // Told to the page, not the card: the refetch takes this card off the screen.
        onStale(
          `The ${approval.tool} approval for task ${approval.task_id} is no longer pending: it was already ` +
            "decided, or the task was cancelled. Your decision was not recorded.",
        );
        void queryClient.invalidateQueries({ queryKey: ["approvals"] });
      } else if (status === 422) {
        const detail = error instanceof ApiError ? (error.body as { detail?: unknown } | null)?.detail : undefined;
        setNoteError(typeof detail === "string" ? detail : "The API refused this note.");
      } else if (status === 403) {
        setFailure("Not recorded: you need the approvals:decide scope.");
      } else {
        setFailure(`Could not record the decision${status ? ` (HTTP ${status})` : ""}. Try again.`);
      }
    },
    onSettled: () => setConfirming(undefined),
  });

  function ask(action: "approve" | "reject") {
    setFailure(undefined);
    if (action === "reject" && !note.trim()) {
      setNoteError("A note is required to reject.");
      noteRef.current?.focus();
      return;
    }
    setNoteError(undefined);
    setConfirming(action);
  }

  const scopes = approval.released_scopes.join(", ");
  const ttl = `${approval.token_ttl_seconds}s`;
  const publication = approval.is_publication;
  const what = publication ? "pull request" : `${approval.tool} call`;

  return (
    <Card title={approval.tool}>
      <div className="flex flex-col gap-4">
        <div className="flex flex-col gap-1">
          <EffectBadge effect="require_approval" />
          <p>{approval.reason}</p>
          <p className="font-mono text-xs text-fg-muted">{approval.matched_rules.join(", ")}</p>
        </div>

        <Arguments approval={approval} />
        {publication && <Diff diff={approval.diff} />}

        <DescriptionList
          items={[
            { label: "Task", value: <Link to={`/tasks/${approval.task_id}`}>{approval.task_id}</Link>, mono: true },
            { label: "Cost so far", value: formatUsd(approval.task_cost_usd) },
            { label: "Approving releases", value: scopes, mono: true },
            { label: "Token lifetime", value: ttl },
            { label: "Requested", value: formatDateTime(approval.requested_at) },
          ]}
        />

        <div className="max-w-[72ch]">
          <FormField label="Note" hint="Required to reject, optional to approve." error={noteError}>
            {(control) => (
              <textarea
                {...control}
                ref={noteRef}
                // The API's own bound (ApprovalDecisionIn).
                maxLength={2000}
                value={note}
                onChange={(event) => {
                  setNote(event.target.value);
                  setNoteError(undefined);
                }}
              />
            )}
          </FormField>
        </div>

        {failure && (
          <p role="alert" className="text-sm text-danger">
            {failure}
          </p>
        )}

        {/* Far apart on purpose: the destructive action is not next to the primary one. */}
        <div className="flex justify-between gap-3">
          <Button variant="primary" onClick={() => ask("approve")} disabled={decide.isPending}>
            Approve
          </Button>
          <Button variant="danger" onClick={() => ask("reject")} disabled={decide.isPending}>
            Reject
          </Button>
        </div>
      </div>

      <ConfirmDialog
        open={confirming !== undefined}
        title={`${confirming === "reject" ? "Reject" : "Approve"} this ${what}?`}
        confirmLabel={`${confirming === "reject" ? "Reject" : "Approve"} ${publication ? "pull request" : "call"}`}
        cancelLabel="Keep waiting"
        tone={confirming === "reject" ? "danger" : "primary"}
        busy={decide.isPending}
        onCancel={() => setConfirming(undefined)}
        onConfirm={() => confirming && decide.mutate(confirming)}
      >
        {confirming === "reject" ? (
          <p>
            {publication
              ? "The pull request is not opened and the task ends as Cancelled."
              : `${approval.tool} does not run. The task resumes and the agent reads your note.`}
          </p>
        ) : (
          <p>
            {publication
              ? "The task resumes and the control plane opens the pull request on GitHub"
              : `The task resumes and runs ${approval.tool}`}
            , with a token for <span className="font-mono text-xs">{scopes}</span> valid for {ttl}. The policy is
            checked again first; a new deny still stops it. Cost so far: {formatUsd(approval.task_cost_usd)}.
          </p>
        )}
      </ConfirmDialog>
    </Card>
  );
}
