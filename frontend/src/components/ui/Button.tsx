import { type ComponentProps, type ComponentPropsWithoutRef, forwardRef } from "react";
import { Link } from "react-router-dom";

const VARIANT = {
  primary: "bg-accent text-bg",
  secondary: "border-border-control text-fg",
  danger: "bg-danger-solid text-fg",
  ghost: "text-fg hover:bg-surface-raised",
};

const SIZE = { sm: "h-8 px-3 text-sm", md: "h-10 px-4" };

interface Look {
  variant?: keyof typeof VARIANT;
  size?: keyof typeof SIZE;
}

function look({ variant = "secondary", size = "md" }: Look): string {
  return `inline-flex items-center justify-center gap-2 rounded-md border font-medium whitespace-nowrap ${
    variant === "secondary" ? "" : "border-transparent"
  } ${VARIANT[variant]} ${SIZE[size]}`;
}

interface ButtonProps extends ComponentPropsWithoutRef<"button">, Look {
  loading?: boolean;
  loadingLabel?: string;
}

// forwardRef: React 18 does not pass `ref` as a prop, and ConfirmDialog focuses a button.
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    variant,
    size,
    loading = false,
    loadingLabel = "Working…",
    disabled,
    className = "",
    children,
    ...rest
  },
  ref,
) {
  return (
    <button ref={ref} type="button" {...rest} disabled={disabled || loading} className={`${look({ variant, size })} ${className}`}>
      {loading ? loadingLabel : children}
    </button>
  );
});

/** Navigation that looks like a button stays a link, so it can be opened in a new tab. */
export function ButtonLink({ variant, size, className = "", ...rest }: ComponentProps<typeof Link> & Look) {
  return <Link {...rest} className={`${look({ variant, size })} ${className}`} />;
}
