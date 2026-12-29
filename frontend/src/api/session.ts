import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "./client";
import { getToken } from "./token";
import type { MeOut } from "./types";

export const SESSION_KEY = ["session"];

/** Who is signed in, as `GET /me` tells it. `can` only decides what to show: the API is what
 * authorizes. */
export function useSession() {
  const query = useQuery({
    queryKey: SESSION_KEY,
    queryFn: () => apiFetch<MeOut>("/me"),
    enabled: getToken() !== null,
  });
  const user = query.data;
  return { user, can: (scope: string) => user?.scopes.includes(scope) ?? false, query };
}

export function loginPath({ pathname, search }: { pathname: string; search: string }, reason?: "expired"): string {
  const params = new URLSearchParams({ next: pathname + search });
  if (reason) params.set("reason", reason);
  return `/login?${params}`;
}

/** Open-redirect guard: `next` comes from the URL, so only a path on this origin is followed.
 * Resolving it catches what a prefix test misses: browsers read `/\host` and `/<tab>/host`
 * as `//host`. */
export function safeNext(next: string | null): string {
  if (!next?.startsWith("/")) return "/";
  return new URL(next, window.location.origin).origin === window.location.origin ? next : "/";
}
