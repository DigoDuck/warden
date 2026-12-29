import { CircleAlert } from "lucide-react";
import { Button } from "./Button";

export function ErrorState({ message, status, onRetry }: { message: string; status?: number; onRetry: () => void }) {
  return (
    <div role="alert" className="flex flex-col items-start gap-3">
      <p className="flex items-center gap-2 text-danger">
        <CircleAlert size={16} strokeWidth={1.5} aria-hidden="true" />
        {message}
        {status !== undefined && ` (HTTP ${status})`}
      </p>
      <Button size="sm" onClick={onRetry}>
        Try again
      </Button>
    </div>
  );
}
