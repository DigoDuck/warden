import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { Button, ButtonLink } from "./Button";

describe("Button", () => {
  it("is a type=button by default, so it never submits a form by accident", async () => {
    const onClick = vi.fn();
    render(<Button onClick={onClick}>Approve</Button>);
    const button = screen.getByRole("button", { name: "Approve" });
    expect(button).toHaveAttribute("type", "button");
    await userEvent.click(button);
    expect(onClick).toHaveBeenCalledOnce();
  });

  it("swaps the label and disables while loading", async () => {
    const onClick = vi.fn();
    render(
      <Button loading loadingLabel="Approving…" onClick={onClick}>
        Approve
      </Button>,
    );
    const button = screen.getByRole("button", { name: "Approving…" });
    expect(button).toBeDisabled();
    await userEvent.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("renders a router link for navigation", () => {
    render(
      <MemoryRouter>
        <ButtonLink to="/tasks/new">New task</ButtonLink>
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: "New task" })).toHaveAttribute("href", "/tasks/new");
  });
});
