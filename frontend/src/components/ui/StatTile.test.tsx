import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { StatTile } from "./StatTile";

describe("StatTile", () => {
  it("shows label, value and hint", () => {
    render(<StatTile label="Success rate" value="75%" hint="succeeded ÷ finished" />);
    expect(screen.getByText("Success rate")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("succeeded ÷ finished")).toBeInTheDocument();
  });
});
