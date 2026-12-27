import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { JsonView } from "./JsonView";

function text(value: unknown): string {
  return render(<JsonView value={value} />).container.textContent ?? "";
}

describe("JsonView", () => {
  it("pretty-prints", () => {
    expect(text({ a: 1 })).toBe('{\n  "a": 1\n}');
  });

  it("does not crash on circular input or undefined", () => {
    const circular: Record<string, unknown> = {};
    circular.self = circular;
    expect(text(circular)).toMatch(/cannot be shown/i);
    expect(text(undefined)).toBe("undefined");
  });
});
