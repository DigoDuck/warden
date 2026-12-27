import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider, useToast } from "./Toast";

function Trigger() {
  const toast = useToast();
  return (
    <>
      <button type="button" onClick={() => toast.show("Task cancelled")}>
        one
      </button>
      <button type="button" onClick={() => toast.show("Token saved")}>
        two
      </button>
    </>
  );
}

describe("Toast", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("shows one message at a time in a status region and dismisses it after 5s", () => {
    render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "one" }));
    expect(screen.getByRole("status")).toHaveTextContent("Task cancelled");

    act(() => vi.advanceTimersByTime(3000));
    fireEvent.click(screen.getByRole("button", { name: "two" }));
    expect(screen.getByRole("status")).toHaveTextContent("Token saved");
    expect(screen.queryByText("Task cancelled")).not.toBeInTheDocument();

    // The second message gets its own full 5s.
    act(() => vi.advanceTimersByTime(4999));
    expect(screen.getByRole("status")).toHaveTextContent("Token saved");
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });
});
