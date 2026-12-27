import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ErrorState } from "./ErrorState";

describe("ErrorState", () => {
  it("alerts with the cause and the HTTP status, and retries", async () => {
    const onRetry = vi.fn();
    render(<ErrorState message="Could not load metrics." status={500} onRetry={onRetry} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load metrics. (HTTP 500)");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onRetry).toHaveBeenCalledOnce();
  });

  it("omits the status when there was no response", () => {
    render(<ErrorState message="Network error." onRetry={() => {}} />);
    expect(screen.getByRole("alert")).not.toHaveTextContent("HTTP");
  });
});
