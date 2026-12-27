import { CheckCircle, TimerOff, XCircle } from "lucide-react";
import { Badge } from "./Badge";

/** The outcome of one control-plane check (verify/runner.py). `ok` is the diff's, which has
 * nothing to pass or fail: it was either collected or not. */
export function CheckStatusBadge({ status }: { status: string }) {
  switch (status) {
    case "passed":
      return <Badge tone="ok" icon={CheckCircle} label="Passed" />;
    case "ok":
      return <Badge tone="ok" icon={CheckCircle} label="Collected" />;
    case "failed":
      return <Badge tone="danger" icon={XCircle} label="Failed" />;
    case "timeout":
      return <Badge tone="caution" icon={TimerOff} label="Timed out" />;
    default:
      return <Badge tone="danger" icon={XCircle} label="Error" />;
  }
}
