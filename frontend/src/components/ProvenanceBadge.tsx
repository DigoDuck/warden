import { BadgeCheck, Sparkles, type LucideIcon } from "lucide-react";
import { Badge, type BadgeTone } from "./Badge";

export type Provenance = "gerado" | "verificado";

interface ProvenanceEntry {
  tone: BadgeTone;
  icon: LucideIcon;
  label: string;
}

// ADR-010: the badge answers "who produced this",
// never "is the news good". Model output (the coder's summary, the reviewer's verdict) is
// generated; only what the control plane computed deterministically (evidence) is verified.
// A failing check is still verified; an approving verdict is still generated. The `kind` values
// stay Portuguese until the screens that pass them are translated.
const PROVENANCE: Record<Provenance, ProvenanceEntry> = {
  gerado: { tone: "muted", icon: Sparkles, label: "Generated" },
  verificado: { tone: "ok", icon: BadgeCheck, label: "Verified" },
};

/** Marks where a piece of content came from. `detail` narrows the source in the same label,
 * e.g. the reviewer's verdict is "Generated · independent reviewer": still model output, but not
 * the coder's own. */
export function ProvenanceBadge({ kind, detail }: { kind: Provenance; detail?: string }) {
  const entry = PROVENANCE[kind];
  const label = detail ? `${entry.label} · ${detail}` : entry.label;
  return <Badge tone={entry.tone} icon={entry.icon} label={label} />;
}
