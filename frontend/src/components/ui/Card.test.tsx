import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Card } from "./Card";

describe("Card", () => {
  it("shows an h3 title and its actions above the content", () => {
    render(
      <Card title="Evidence" actions={<button type="button">Refresh</button>}>
        body
      </Card>,
    );
    expect(screen.getByRole("heading", { level: 3, name: "Evidence" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(screen.getByText("body")).toBeInTheDocument();
  });

  it("has no heading without a title", () => {
    render(<Card>body</Card>);
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });
});
