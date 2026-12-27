// Where the browser opens a trace (ADR-033). Read when the frontend is built, and opened by the
// browser, so it is the host's address of Jaeger (Compose publishes it on WARDEN_JAEGER_PORT).
const JAEGER_URL = (import.meta.env.VITE_JAEGER_URL ?? "http://localhost:16686").replace(/\/$/, "");

export function traceUrl(traceId: string): string {
  return `${JAEGER_URL}/trace/${encodeURIComponent(traceId)}`;
}
