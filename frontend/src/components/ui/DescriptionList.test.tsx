import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DescriptionList } from "./DescriptionList";

describe("DescriptionList", () => {
  it("pairs each label with its value as terms and definitions", () => {
    render(<DescriptionList items={[{ label: "Trace", value: "abc123", mono: true }]} />);
    expect(screen.getByRole("term")).toHaveTextContent("Trace");
    expect(screen.getByRole("definition")).toHaveTextContent("abc123");
  });
});
