import { useRef, type KeyboardEvent, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";

export interface TabDef {
  id: string;
  label: string;
  panel: ReactNode;
}

/** WAI-ARIA APG "tabs" pattern: roving tabindex (only the selected tab is a Tab stop),
 * ArrowLeft/ArrowRight move focus and select (wrapping at the ends), Home/End jump to the
 * first/last tab. The active tab lives in `?tab=` (DESIGN.md "Abas"), so a tab can be linked and
 * survives a reload. Kept as its own component so the keyboard behaviour has its own test. */
export function Tabs({
  label,
  tabs,
  defaultTabId,
}: {
  label: string;
  tabs: TabDef[];
  /** Tab shown when the URL names none (or one that does not exist). Defaults to the first. */
  defaultTabId?: string;
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("tab");
  const activeId = tabs.some((tab) => tab.id === requested) ? requested : (defaultTabId ?? tabs[0]?.id);
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  function select(id: string, focus: boolean) {
    const next = new URLSearchParams(searchParams);
    next.set("tab", id);
    // Replace: Back should leave the task, not walk back through every tab looked at.
    setSearchParams(next, { replace: true });
    if (focus) {
      tabRefs.current[id]?.focus();
    }
  }

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let nextIndex: number;
    switch (event.key) {
      case "ArrowRight":
        nextIndex = (index + 1) % tabs.length;
        break;
      case "ArrowLeft":
        nextIndex = (index - 1 + tabs.length) % tabs.length;
        break;
      case "Home":
        nextIndex = 0;
        break;
      case "End":
        nextIndex = tabs.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const next = tabs[nextIndex];
    if (next) {
      select(next.id, true);
    }
  }

  return (
    <div>
      <div role="tablist" aria-label={label} className="flex flex-wrap gap-1 border-b border-border-subtle">
        {tabs.map((tab, index) => {
          const isSelected = tab.id === activeId;
          return (
            <button
              key={tab.id}
              ref={(el) => {
                tabRefs.current[tab.id] = el;
              }}
              type="button"
              role="tab"
              id={`tab-${tab.id}`}
              aria-selected={isSelected}
              aria-controls={`panel-${tab.id}`}
              tabIndex={isSelected ? 0 : -1}
              // Only the bottom edge is coloured: the base button style has a 1px border on
              // every side, and colouring them all drew a box instead of an underline.
              className={`rounded-none border-b-2 px-3 py-2 text-sm ${
                isSelected ? "border-b-accent text-fg" : "text-fg-muted hover:text-fg"
              }`}
              onClick={() => select(tab.id, false)}
              onKeyDown={(event) => handleKeyDown(event, index)}
            >
              {tab.label}
            </button>
          );
        })}
      </div>
      {tabs
        .filter((tab) => tab.id === activeId)
        .map((tab) => (
          // Only the active panel is mounted: the alternative (mount all, `hidden` on the
          // rest) would keep an idle SSE-driven Timeline tab subscribed in the background
          // for no reason while another tab is showing.
          <div
            key={tab.id}
            role="tabpanel"
            id={`panel-${tab.id}`}
            aria-labelledby={`tab-${tab.id}`}
            // A panel with no control of its own still has to be reachable and scrollable.
            tabIndex={0}
            className="pt-4"
          >
            {tab.panel}
          </div>
        ))}
    </div>
  );
}
