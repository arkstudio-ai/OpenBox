import { useQuery } from "@tanstack/react-query"
import type { Session } from "@/shared/types/api"
import { useAuthStore } from "./auth-store"
import { http } from "./http"
import { useWorkspaceStore } from "./workspace-store"

export const sessionListKey = (userId: string, workspaceId: string | null) => ["sessions", userId, workspaceId] as const

export function useSessionsQuery() {
  const userId = useAuthStore((state) => state.user?.id ?? "anonymous")
  const workspaceId = useWorkspaceStore((state) => state.currentId)
  return useQuery({
    queryKey: sessionListKey(userId, workspaceId),
    // Fetch all sessions once; the sidebar groups by project client-side so
    // switching projects never refetches.
    queryFn: () => http.get<Session[]>("/api/agent/session"),
    staleTime: 30_000,
  })
}

export function useSessionProject(sessionId: string | null): string | null {
  const { data } = useSessionsQuery()
  return data?.find((session) => session.id === sessionId)?.project_id ?? null
}
