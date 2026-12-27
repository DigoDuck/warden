import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { EmptyState } from "./EmptyState";

describe("EmptyState", () => {
  it("shows title, description and action", () => {
    render(
      <EmptyState title="No tasks yet." description="Submit one." action={<button type="button">New task</button>} />,
    );
    expect(screen.getByText("No tasks yet.")).toBeInTheDocument();
    expect(screen.getByText("Submit one.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New task" })).toBeInTheDocument();
  });
});
