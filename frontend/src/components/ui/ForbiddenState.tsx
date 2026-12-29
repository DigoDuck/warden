import { Lock } from "lucide-react";

export function ForbiddenState({ scope }: { scope?: string }) {
  return (
    <div className="flex flex-col items-start gap-2 rounded-md border border-border-subtle bg-surface p-4">
      <p className="flex items-center gap-2 font-medium">
        <Lock size={16} strokeWidth={1.5} aria-hidden="true" />
        You don't have permission to see this.
      </p>
      {scope && (
        <p className="text-sm text-fg-muted">
          Missing scope: <code className="font-mono text-xs">{scope}</code>
        </p>
      )}
    </div>
  );
}
