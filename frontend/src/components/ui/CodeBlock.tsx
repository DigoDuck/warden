export function CodeBlock({ children }: { children: string }) {
  return (
    // Focusable so a keyboard user can scroll it.
    <pre
      tabIndex={0}
      className="max-h-96 overflow-auto rounded-md border border-border-subtle bg-bg p-3 font-mono text-xs"
    >
      {children}
    </pre>
  );
}
