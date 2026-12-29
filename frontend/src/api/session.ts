import type { MeOut } from "./types";

export function useSession(): { user: MeOut | undefined; can: (scope: string) => boolean } {
  return { user: undefined, can: () => false };
}
