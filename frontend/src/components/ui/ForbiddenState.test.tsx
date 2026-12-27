import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ForbiddenState } from "./ForbiddenState";

describe("ForbiddenState", () => {
  it("says so, naming the missing scope when known", () => {
    render(<ForbiddenState scope="audit:read" />);
    expect(screen.getByText("You don't have permission to see this.")).toBeInTheDocument();
    expect(screen.getByText("audit:read")).toBeInTheDocument();
  });

  it("does not mention a scope it was not given", () => {
    render(<ForbiddenState />);
    expect(screen.queryByText(/missing scope/i)).not.toBeInTheDocument();
  });
});
