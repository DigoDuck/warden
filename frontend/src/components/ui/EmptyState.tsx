import type { ReactNode } from "react";

export function EmptyState({ title, description, action }: { title: string; description?: string; action?: ReactNode }) {
  return (
    <div className="flex flex-col items-start gap-2 rounded-md border border-border-subtle bg-surface p-4">
      <p className="font-medium">{title}</p>
      {description && <p className="max-w-[72ch] text-sm text-fg-muted">{description}</p>}
      {action}
    </div>
  );
}
