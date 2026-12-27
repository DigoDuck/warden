import { type ReactNode, useEffect } from "react";

interface PageHeaderProps {
  title: string;
  description?: ReactNode;
  actions?: ReactNode;
  documentTitle?: string;
}

export function PageHeader({ title, description, actions, documentTitle = title }: PageHeaderProps) {
  useEffect(() => {
    document.title = `${documentTitle} · Warden`;
    return () => {
      document.title = "Warden";
    };
  }, [documentTitle]);

  return (
    <header className="mb-6 flex flex-wrap items-start justify-between gap-4">
      <div>
        <h1>{title}</h1>
        {description && <p className="mt-1 max-w-[72ch] text-fg-muted">{description}</p>}
      </div>
      {actions && <div className="flex gap-2">{actions}</div>}
    </header>
  );
}
