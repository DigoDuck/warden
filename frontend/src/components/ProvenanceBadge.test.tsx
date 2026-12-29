import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ProvenanceBadge } from "./ProvenanceBadge";

// Model output and deterministic evidence must never read as the same kind of thing.
describe("ProvenanceBadge", () => {
  it("labels model output as Generated", () => {
    render(<ProvenanceBadge kind="generated" />);
    expect(screen.getByText("Generated")).toBeInTheDocument();
  });

  it("labels deterministic evidence as Verified", () => {
    render(<ProvenanceBadge kind="verified" />);
    expect(screen.getByText("Verified")).toBeInTheDocument();
  });

  it("narrows the source in the same label when given a detail", () => {
    render(<ProvenanceBadge kind="generated" detail="independent reviewer" />);
    expect(screen.getByText("Generated · independent reviewer")).toBeInTheDocument();
  });
});
