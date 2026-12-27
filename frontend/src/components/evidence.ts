import { useQuery } from "@tanstack/react-query";
import { apiFetch } from "../api/client";
import type { EvidenceListOut } from "../api/types";

/** Shared by the Evidence and Diff tabs: one query, one cache entry. `live` keeps polling while
 * the task can still produce more. It is part of the key so that the task ending forces one
 * last fetch, instead of leaving whatever the last poll happened to see. */
export function useEvidence(taskPath: string, live: boolean) {
  return useQuery({
    queryKey: ["task-evidence", taskPath, live],
    queryFn: () => apiFetch<EvidenceListOut>(`/tasks/${taskPath}/evidence`),
    refetchInterval: live ? 4000 : false,
    placeholderData: (previous) => previous,
  });
}
