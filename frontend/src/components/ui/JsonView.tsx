import { CodeBlock } from "./CodeBlock";

// Event payloads come from models and tools: never let a strange one take the page down.
function format(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2) ?? String(value);
  } catch {
    return "This value cannot be shown as JSON.";
  }
}

export function JsonView({ value }: { value: unknown }) {
  return <CodeBlock>{format(value)}</CodeBlock>;
}
