/** Static on purpose: DESIGN.md allows no pulsing. */
export function Skeleton({ className = "h-10" }: { className?: string }) {
  return <div aria-hidden="true" className={`rounded-md bg-surface ${className}`} />;
}

export function TableSkeleton({ rows, cols }: { rows: number; cols: number }) {
  return (
    <div>
      <span role="status" className="sr-only">
        Loading…
      </span>
      <div className="flex flex-col gap-1">
        {Array.from({ length: rows }, (_, row) => (
          <div key={row} className="flex gap-1">
            {Array.from({ length: cols }, (_, col) => (
              <Skeleton key={col} className="h-10 flex-1" />
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
