import type { ReactNode } from "react";

interface Item {
  label: string;
  value: ReactNode;
  mono?: boolean;
}

export function DescriptionList({ items }: { items: Item[] }) {
  return (
    <dl className="flex flex-col gap-3">
      {items.map(({ label, value, mono }) => (
        <div key={label}>
          <dt className="text-xs font-medium text-fg-muted">{label}</dt>
          {/* Ids, paths and hashes have no spaces to break on. */}
          <dd className={mono ? "font-mono text-xs wrap-anywhere" : "text-sm wrap-anywhere"}>{value}</dd>
        </div>
      ))}
    </dl>
  );
}
