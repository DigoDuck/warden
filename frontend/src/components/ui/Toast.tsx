import { createContext, type ReactNode, useContext, useEffect, useMemo, useState } from "react";

const DURATION_MS = 5000;

const ToastContext = createContext<{ show: (message: string) => void } | null>(null);

export function ToastProvider({ children }: { children: ReactNode }) {
  // An object, not a string: showing the same text twice must restart the timer.
  const [toast, setToast] = useState<{ message: string } | null>(null);
  const api = useMemo(() => ({ show: (message: string) => setToast({ message }) }), []);

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(null), DURATION_MS);
    return () => clearTimeout(timer);
  }, [toast]);

  return (
    <ToastContext.Provider value={api}>
      {children}
      {/* Always in the DOM: a live region inserted together with its text is often not read. */}
      <div role="status" className="fixed right-4 bottom-4 z-10">
        {toast && (
          <p className="rounded-md border border-border-control bg-surface-raised px-4 py-2 text-sm">
            {toast.message}
          </p>
        )}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast() {
  const api = useContext(ToastContext);
  if (!api) throw new Error("useToast needs a <ToastProvider>");
  return api;
}
