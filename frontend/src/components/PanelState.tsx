import { ApiError } from "../api/client";
import { ErrorState, ForbiddenState, Skeleton } from "./ui";

export function PanelLoading() {
  return (
    <div>
      <span role="status" className="sr-only">
        Loading…
      </span>
      <Skeleton className="h-40" />
    </div>
  );
}

/** The error and no-permission states of a panel that loads from a `tasks:read` endpoint. */
export function PanelProblem({ error, message, onRetry }: { error: unknown; message: string; onRetry: () => void }) {
  const status = error instanceof ApiError ? error.status : undefined;
  if (status === 403) return <ForbiddenState scope="tasks:read" />;
  return <ErrorState message={message} status={status} onRetry={onRetry} />;
}
