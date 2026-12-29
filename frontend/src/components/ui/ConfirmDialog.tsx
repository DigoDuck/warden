import { type ReactNode, useEffect, useId, useRef } from "react";
import { Button } from "./Button";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  children: ReactNode;
  confirmLabel: string;
  cancelLabel: string;
  tone?: "primary" | "danger";
  onConfirm: () => void;
  onCancel: () => void;
  busy?: boolean;
}

export function ConfirmDialog({
  open,
  title,
  children,
  confirmLabel,
  cancelLabel,
  tone = "primary",
  onConfirm,
  onCancel,
  busy = false,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const bodyId = useId();

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) return;
    const opener = document.activeElement;
    // showModal, not the `open` attribute: it is what gives the focus trap and the backdrop.
    dialog.showModal();
    // The safe choice gets the initial focus, so a stray Enter publishes nothing.
    cancelRef.current?.focus();
    return () => {
      dialog.close();
      if (opener instanceof HTMLElement) opener.focus();
    };
  }, [open]);

  if (!open) return null;

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-describedby={bodyId}
      onCancel={(event) => {
        // The `open` prop owns the state: Esc only asks the caller to close.
        event.preventDefault();
        if (!busy) onCancel();
      }}
      onClose={() => {
        // Browsers close anyway on a repeated Esc. A still-open dialog here is only the late
        // `close` event of a cleanup that was followed by showModal again (StrictMode).
        if (!dialogRef.current?.open) onCancel();
      }}
      className="m-auto w-full max-w-[480px] rounded-md border border-border-control bg-surface p-4 text-fg backdrop:bg-bg/70"
    >
      <h2 id={titleId}>{title}</h2>
      <div id={bodyId} className="mt-2 text-sm">
        {children}
      </div>
      <div className="mt-4 flex justify-end gap-2">
        <Button ref={cancelRef} onClick={onCancel} disabled={busy}>
          {cancelLabel}
        </Button>
        <Button variant={tone} onClick={onConfirm} loading={busy}>
          {confirmLabel}
        </Button>
      </div>
    </dialog>
  );
}
