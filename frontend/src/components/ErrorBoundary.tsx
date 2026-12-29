import { Component, type ReactNode } from "react";
import { Button } from "./ui/Button";

/** Catches a page's render error so the sidebar stays usable. AppShell keys it by path, which
 * is what resets it on a route change. A class because React has no hook for this. */
export class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div role="alert" className="flex flex-col items-start gap-3">
        <h1>This page failed to render.</h1>
        <p className="text-fg-muted">Reload to try again. The rest of the app still works.</p>
        <Button onClick={() => window.location.reload()}>Reload</Button>
      </div>
    );
  }
}
