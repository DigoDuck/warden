import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Skeleton, TableSkeleton } from "./Skeleton";

describe("Skeleton", () => {
  it("is hidden from assistive tech", () => {
    const { container } = render(<Skeleton />);
    expect(container.firstChild).toHaveAttribute("aria-hidden", "true");
  });

  it("announces loading for a table placeholder without showing the text", () => {
    render(<TableSkeleton rows={3} cols={2} />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading…");
    expect(screen.getByRole("status")).toHaveClass("sr-only");
  });
});
