import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BarChart3,
  ClipboardCheck,
  FlaskConical,
  ListChecks,
  Menu,
  Plus,
  ScrollText,
  Shield,
  Users,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { NavLink, Outlet, useLocation, useNavigate } from "react-router-dom";
import { apiFetch } from "../api/client";
import { useSession } from "../api/session";
import { clearToken } from "../api/token";
import type { ApprovalOut } from "../api/types";
import { ErrorBoundary } from "./ErrorBoundary";
import { Button, ButtonLink } from "./ui/Button";

interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  end?: boolean;
  badge?: boolean;
  /** Without it the link is left out. */
  scope?: string;
}

/** "New task" is not a destination: it is the button above. `scope` only hides what would be a
 * dead end; authorization is the API's, and each page keeps its own 403 state. */
export const NAV_GROUPS: { label: string; items: NavItem[] }[] = [
  {
    label: "Operate",
    items: [
      { to: "/", label: "Tasks", icon: ListChecks, end: true },
      { to: "/approvals", label: "Approvals", icon: ClipboardCheck, badge: true, scope: "approvals:read" },
    ],
  },
  {
    label: "Govern",
    items: [
      { to: "/policies", label: "Policies", icon: Shield, scope: "policies:read" },
      { to: "/audit", label: "Audit", icon: ScrollText, scope: "audit:read" },
      { to: "/metrics", label: "Metrics", icon: BarChart3 },
      { to: "/evals", label: "Evals", icon: FlaskConical },
      { to: "/users", label: "Users", icon: Users, scope: "users:manage" },
    ],
  },
];

function NavItemLink({ item, pendingCount }: { item: NavItem; pendingCount: number }) {
  const { to, label, icon: Icon, end, badge } = item;
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) =>
        `flex h-10 items-center gap-3 rounded-md px-3 text-sm ${
          isActive ? "bg-surface-raised text-fg [&>svg]:text-accent" : "text-fg-muted hover:text-fg"
        }`
      }
    >
      <Icon size={20} strokeWidth={1.5} aria-hidden={true} />
      {label}
      {badge && pendingCount > 0 && (
        // Named via visually-hidden text, not aria-label on a bare <span>: a <span> has no
        // ARIA role of its own to carry that label reliably.
        <span className="ml-auto flex items-center rounded-full bg-warn px-2 text-xs font-semibold text-bg">
          <span aria-hidden="true">{pendingCount}</span>
          <span className="sr-only">
            {pendingCount} pending {pendingCount === 1 ? "approval" : "approvals"}
          </span>
        </span>
      )}
    </NavLink>
  );
}

function UserChip() {
  const { user } = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [leaving, setLeaving] = useState(false);

  async function signOut() {
    setLeaving(true);
    // The answer is ignored: whether or not the server could revoke the token, this tab must
    // forget it. A token that was not revoked still expires on its own.
    await apiFetch("/auth/logout", { method: "POST" }).catch(() => {});
    clearToken();
    queryClient.clear();
    navigate("/login");
  }

  if (!user) return null;
  return (
    <div className="mt-auto flex flex-col items-start border-t border-border-subtle pt-3">
      <p className="w-full truncate px-3 text-sm" title={user.email}>
        {user.email}
      </p>
      <p className="px-3 pb-1 text-xs text-fg-muted">{user.role}</p>
      <Button variant="ghost" size="sm" loading={leaving} loadingLabel="Signing out…" onClick={signOut}>
        Sign out
      </Button>
    </div>
  );
}

function NavContent({ pendingCount }: { pendingCount: number }) {
  // Rendered twice (mobile menu and sidebar), so the label ids have to be unique per copy.
  const id = useId();
  const { can } = useSession();
  return (
    <div className="flex flex-1 flex-col gap-4">
      <ButtonLink to="/tasks/new" variant="primary">
        <Plus size={16} strokeWidth={1.5} aria-hidden={true} />
        New task
      </ButtonLink>
      {NAV_GROUPS.map((group) => (
        <div key={group.label}>
          <p id={`${id}-${group.label}`} className="px-3 pb-1 text-xs font-medium text-fg-muted">
            {group.label}
          </p>
          <ul aria-labelledby={`${id}-${group.label}`} className="flex flex-col gap-1">
            {group.items.filter((item) => !item.scope || can(item.scope)).map((item) => (
              <li key={item.to}>
                <NavItemLink item={item} pendingCount={pendingCount} />
              </li>
            ))}
          </ul>
        </div>
      ))}
      <UserChip />
    </div>
  );
}

export function AppShell() {
  const { can } = useSession();
  const approvalsQuery = useQuery({
    queryKey: ["approvals", "pending"],
    queryFn: () => apiFetch<ApprovalOut[]>("/approvals?status=pending"),
    refetchInterval: 5000,
    enabled: can("approvals:read"),
  });
  const pendingCount = approvalsQuery.data?.length ?? 0;

  const location = useLocation();
  // Skipped on the very first render: the browser already places focus sensibly on a
  // fresh page load, and stealing it back to the h1 there would fight the address bar /
  // a restored scroll position. DESIGN.md's rule is about a *route change*, not the load.
  const isFirstRender = useRef(true);
  useEffect(() => {
    if (isFirstRender.current) {
      isFirstRender.current = false;
      return;
    }
    // Child effects (the new page's own) run before a parent's in the same commit, so the
    // new h1 already exists here. tabIndex -1 makes it programmatically focusable without
    // adding a stop to the normal Tab order.
    const heading = document.querySelector<HTMLElement>("#main-content h1");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus();
    }
  }, [location.pathname]);

  // <details> has no built-in "close on navigate": a link inside it changes the route but
  // never closes the disclosure on its own, leaving the mobile menu open over the new page.
  const mobileMenuRef = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    if (mobileMenuRef.current) {
      mobileMenuRef.current.open = false;
    }
  }, [location.pathname]);

  return (
    <div className="min-h-screen lg:flex">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-10 focus:rounded-md focus:bg-surface focus:px-4 focus:py-2"
      >
        Skip to content
      </a>

      <details ref={mobileMenuRef} className="border-b border-border-subtle bg-surface lg:hidden">
        <summary className="flex cursor-pointer list-none items-center justify-between px-4 py-3">
          <span className="font-semibold">Warden</span>
          <Menu size={20} strokeWidth={1.5} aria-hidden={true} />
        </summary>
        <nav aria-label="Main" className="px-2 pb-2">
          <NavContent pendingCount={pendingCount} />
        </nav>
      </details>

      <nav
        aria-label="Main"
        className="hidden lg:sticky lg:top-0 lg:flex lg:h-screen lg:w-[232px] lg:shrink-0 lg:flex-col lg:overflow-y-auto lg:border-r lg:border-border-subtle lg:bg-surface lg:p-4"
      >
        <span className="mb-4 px-3 text-lg font-semibold">Warden</span>
        <NavContent pendingCount={pendingCount} />
      </nav>

      {/* min-w-0: without it a wide table stretches the flex child and scrolls the page. */}
      <main id="main-content" className="min-w-0 flex-1 p-6 lg:p-8">
        <ErrorBoundary key={location.pathname}>
          <Outlet />
        </ErrorBoundary>
      </main>
    </div>
  );
}
