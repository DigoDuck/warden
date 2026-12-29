import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { ConfirmDialog } from "./ConfirmDialog";

function Harness({ onConfirm = () => {}, busy = false }: { onConfirm?: () => void; busy?: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Reject
      </button>
      <ConfirmDialog
        open={open}
        title="Reject this pull request?"
        confirmLabel="Reject pull request"
        cancelLabel="Keep waiting"
        tone="danger"
        busy={busy}
        onConfirm={onConfirm}
        onCancel={() => setOpen(false)}
      >
        Nothing will be published.
      </ConfirmDialog>
    </>
  );
}

async function openDialog() {
  await userEvent.click(screen.getByRole("button", { name: "Reject" }));
  return screen.getByRole("dialog", { name: "Reject this pull request?" });
}

describe("ConfirmDialog", () => {
  it("renders nothing while closed", () => {
    render(<Harness />);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("opens as a named, described dialog with focus on the safe button", async () => {
    render(<Harness />);
    const dialog = await openDialog();
    expect(dialog).toHaveAccessibleDescription("Nothing will be published.");
    expect(screen.getByRole("button", { name: "Keep waiting" })).toHaveFocus();
  });

  it("returns focus to the opener when cancelled", async () => {
    render(<Harness />);
    await openDialog();
    await userEvent.click(screen.getByRole("button", { name: "Keep waiting" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reject" })).toHaveFocus();
  });

  it("cancels on Esc (the dialog's cancel event)", async () => {
    render(<Harness />);
    const dialog = await openDialog();
    // jsdom does not translate the Escape key into `cancel`; the browser does.
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("confirms only through the confirm button", async () => {
    const onConfirm = vi.fn();
    render(<Harness onConfirm={onConfirm} />);
    await openDialog();
    await userEvent.click(screen.getByRole("button", { name: "Reject pull request" }));
    expect(onConfirm).toHaveBeenCalledOnce();
  });

  it("locks both buttons and ignores Esc while busy", async () => {
    render(<Harness busy />);
    const dialog = await openDialog();
    expect(screen.getByRole("button", { name: "Keep waiting" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Working…" })).toBeDisabled();
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});
