// verify/runner.py::DiffEvidence. The API serves it as an open dict, so it is read defensively.
interface FileChange {
  path: string;
  change: string;
  additions: number;
  deletions: number;
  binary: boolean;
}

const CHANGE_LABELS: Record<string, string> = { added: "Added", removed: "Removed", modified: "Modified" };

interface Line {
  gutter: string;
  text: string;
  tone: string;
}

/** Splits a unified diff into lines that know whether they add, remove or are just context.
 * A leading "-" is not enough: a removed line "-- note" reads "--- note", exactly like a file
 * header. The "@@ -a,b +c,d @@" header says how many lines of each side its hunk holds, so
 * only lines inside those counts are treated as changes. */
function parsePatch(patch: string): Line[] {
  let oldLeft = 0;
  let newLeft = 0;
  return patch
    .replace(/\n$/, "")
    .split("\n")
    .map((raw) => {
      const hunk = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/.exec(raw);
      if (hunk) {
        oldLeft = Number(hunk[1] ?? 1);
        newLeft = Number(hunk[2] ?? 1);
      } else if (oldLeft > 0 || newLeft > 0) {
        const gutter = raw.slice(0, 1);
        if (gutter === "+") newLeft -= 1;
        else if (gutter === "-") oldLeft -= 1;
        else if (gutter === " ") {
          oldLeft -= 1;
          newLeft -= 1;
        }
        const tone = gutter === "+" ? "text-ok" : gutter === "-" ? "text-danger" : "";
        return { gutter, text: raw.slice(1), tone };
      }
      return { gutter: "", text: raw, tone: "text-fg-muted" };
    });
}

export function DiffView({ payload }: { payload: Record<string, unknown> }) {
  if (payload.status !== "ok") {
    return (
      <p role="alert" className="text-danger">
        Could not collect the diff: {String(payload.error ?? "unknown error")}
      </p>
    );
  }
  const files = Array.isArray(payload.files) ? (payload.files as FileChange[]) : [];
  const patch = typeof payload.patch === "string" ? payload.patch : "";
  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm tabular-nums">
        {Number(payload.files_changed ?? 0)} {Number(payload.files_changed ?? 0) === 1 ? "file" : "files"} <span className="text-ok">+{Number(payload.additions ?? 0)}</span>{" "}
        <span className="text-danger">−{Number(payload.deletions ?? 0)}</span>
      </p>
      {files.length > 0 && (
        <ul className="flex flex-col gap-1">
          {files.map((file) => (
            <li key={file.path} className="flex flex-wrap items-center gap-3">
              <span className="text-xs text-fg-muted">{CHANGE_LABELS[file.change] ?? file.change}</span>
              <code className="font-mono text-xs wrap-anywhere">{file.path}</code>
              {file.binary ? (
                <span className="text-xs text-fg-muted">binary</span>
              ) : (
                <span className="text-xs tabular-nums text-fg-muted">
                  +{file.additions} −{file.deletions}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {patch && (
        // Same box as ui/CodeBlock, which only takes a string and so cannot colour lines.
        <pre
          tabIndex={0}
          aria-label="Patch"
          className="max-h-96 overflow-auto rounded-md border border-border-subtle bg-bg p-3 font-mono text-xs"
        >
          {parsePatch(patch).map((line, index) => (
            <div key={index} className={`flex ${line.tone}`}>
              {line.gutter !== "" && <span className="w-4 shrink-0 select-none">{line.gutter}</span>}
              <span className="whitespace-pre">{line.text}</span>
            </div>
          ))}
        </pre>
      )}
      {payload.patch_truncated === true && (
        <p className="text-xs text-fg-muted">Patch truncated: the file list and counts above are complete.</p>
      )}
    </div>
  );
}
