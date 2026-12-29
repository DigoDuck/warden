import type { ComponentProps } from "react";

type Align = "left" | "right";

const ALIGN: Record<Align, string> = { left: "text-left", right: "text-right" };

/** A wide table scrolls inside its own box; the page never scrolls sideways. */
export function Table({ className = "", ...rest }: ComponentProps<"table">) {
  return (
    <div className="overflow-x-auto rounded-md border border-border-subtle bg-surface">
      <table {...rest} className={`w-full text-sm leading-[1.4] ${className}`} />
    </div>
  );
}

export function THead(props: ComponentProps<"thead">) {
  return <thead {...props} className="bg-surface-raised" />;
}

export function TBody(props: ComponentProps<"tbody">) {
  return <tbody {...props} className="[&_tr:hover]:bg-surface-raised" />;
}

export function Tr(props: ComponentProps<"tr">) {
  return <tr {...props} className="h-10 border-b border-border-subtle last:border-b-0" />;
}

export function Th({
  align = "left",
  scope = "col",
  ...rest
}: Omit<ComponentProps<"th">, "align"> & { align?: Align }) {
  // A row header reads as body text; only column headers get the muted label style.
  const tone = scope === "row" ? "font-normal" : "text-xs font-medium text-fg-muted";
  return <th {...rest} scope={scope} className={`px-3 py-2 ${tone} ${ALIGN[align]}`} />;
}

export function Td({
  align = "left",
  mono = false,
  ...rest
}: Omit<ComponentProps<"td">, "align"> & { align?: Align; mono?: boolean }) {
  return <td {...rest} className={`px-3 py-2 ${ALIGN[align]} ${mono ? "font-mono text-xs" : ""}`} />;
}
