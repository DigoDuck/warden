import { ChevronDown, ChevronRight } from "lucide-react";
import { useId, useState } from "react";
import type { StreamedEvent } from "../hooks/useTaskEventStream";
import { formatDateTime, formatTime } from "../lib/format";
import { EventBody } from "./timeline/events";
import { groupEvents } from "./timeline/groups";
import { EmptyState, JsonView } from "./ui";

export function Timeline({ events }: { events: StreamedEvent[] }) {
  const id = useId();
  // Only what the reader toggled; every other group follows the default, so the open one moves
  // to the newest group as the stream grows.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});

  if (events.length === 0) {
    return <EmptyState title="No events yet." />;
  }
  const groups = groupEvents(events);
  const latest = groups.at(-1)?.key;

  return (
    <div className="flex flex-col gap-3">
      {groups.map((group) => {
        const open = toggled[group.key] ?? group.key === latest;
        const Chevron = open ? ChevronDown : ChevronRight;
        return (
          <section key={group.key}>
            <h3>
              <button
                type="button"
                aria-expanded={open}
                aria-controls={`${id}-${group.key}`}
                className="flex w-full items-center gap-2 bg-surface px-3 text-left"
                onClick={() => setToggled({ ...toggled, [group.key]: !open })}
              >
                <Chevron size={16} strokeWidth={1.5} aria-hidden="true" />
                {group.label}
                <span className="ml-auto text-xs font-normal tabular-nums text-fg-muted">
                  {group.events.length} {group.events.length === 1 ? "event" : "events"}
                </span>
              </button>
            </h3>
            {/* Always in the DOM so aria-controls points at something; filled only when open. */}
            <ol id={`${id}-${group.key}`} hidden={!open}>
              {open &&
                group.events.map((event) => (
                  <li key={event.seq} className="flex gap-3 border-b border-border-subtle px-3 py-3 text-sm">
                    <time
                      dateTime={event.created_at}
                      title={formatDateTime(event.created_at)}
                      className="w-16 shrink-0 font-mono text-xs tabular-nums text-fg-muted"
                    >
                      {formatTime(event.created_at)}
                    </time>
                    <div className="flex min-w-0 flex-1 flex-col gap-2">
                      <EventBody type={event.type} payload={event.payload} />
                      <details>
                        <summary className="cursor-pointer text-xs text-fg-muted">Raw</summary>
                        <div className="mt-1">
                          <JsonView value={event.payload} />
                        </div>
                      </details>
                    </div>
                  </li>
                ))}
            </ol>
          </section>
        );
      })}
    </div>
  );
}
