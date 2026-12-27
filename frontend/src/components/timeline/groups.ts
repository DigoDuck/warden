import type { StreamedEvent } from "../../hooks/useTaskEventStream";

export interface Group {
  key: string;
  label: string;
  events: StreamedEvent[];
}

/** Which group an event opens, if it opens one. The only event that carries an iteration number
 * is `iteration.started {n}` (core/loop.py): everything after it, in `seq` order, belongs to that
 * iteration until another boundary. Verification and publication have no number, so their first
 * event marks where they begin. */
function boundary(event: StreamedEvent): { key: string; label: string } | null {
  if (event.type === "iteration.started") {
    const n = String((event.payload as { n?: unknown }).n);
    return { key: `iteration-${n}`, label: `Iteration ${n}` };
  }
  if (event.type === "verify.started") return { key: "verification", label: "Verification" };
  if (event.type.startsWith("publish.")) return { key: "publication", label: "Publication" };
  return null;
}

export function groupEvents(events: StreamedEvent[]): Group[] {
  const groups = new Map<string, Group>();
  let current = { key: "setup", label: "Setup" };
  for (const event of events) {
    current = boundary(event) ?? current;
    // By key, not by position: a worker that resumes after dying repeats iteration.started
    // with the same n, and that is still the same iteration.
    const group = groups.get(current.key) ?? { ...current, events: [] };
    group.events.push(event);
    groups.set(current.key, group);
  }
  return [...groups.values()];
}
