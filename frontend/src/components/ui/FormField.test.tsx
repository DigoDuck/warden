import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { FormField } from "./FormField";

describe("FormField", () => {
  it("labels the control and describes it with the hint", () => {
    render(
      <FormField label="Token" hint="Paste it here.">
        {(props) => <input {...props} />}
      </FormField>,
    );
    const input = screen.getByLabelText("Token");
    expect(input).toHaveAccessibleDescription("Paste it here.");
    expect(input).not.toHaveAttribute("aria-invalid");
  });

  it("marks the control invalid and adds the error to its description", () => {
    render(
      <FormField label="Token" hint="Paste it here." error="Token is required.">
        {(props) => <input {...props} />}
      </FormField>,
    );
    const input = screen.getByLabelText("Token");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription("Paste it here. Token is required.");
  });
});
