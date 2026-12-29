import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CodeBlock } from "./CodeBlock";

describe("CodeBlock", () => {
  it("keeps the text as is and is reachable by keyboard so it can be scrolled", () => {
    render(<CodeBlock>{"a\n  b"}</CodeBlock>);
    const pre = screen.getByText(/a/);
    expect(pre.textContent).toBe("a\n  b");
    expect(pre).toHaveAttribute("tabindex", "0");
  });
});
