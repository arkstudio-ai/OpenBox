// Data hooks for the composer mention menu. Components never fetch directly —
// they consume these (ENGINEERING_SPEC §7). Every key carries the user id so an
// account switch can't serve another user's cache (§7.2).
import { useQuery } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"

export interface FileSearchResult {
  files: string[]
  total?: number
}

export interface MentionSkill {
  name?: string
  description?: string
  user_invocable?: boolean
  model_invocable?: boolean
  /** Installed copy replaced by a built-in of the same name. */
  shadowed_by?: string | null
}

/** The skills a mention can name: a replaced package is not one the agent loads,
 *  and listing it would show the same name twice. */
export function mentionableSkills(skills: MentionSkill[]): MentionSkill[] {
  return skills.filter((skill) => !skill.shadowed_by && skill.user_invocable !== false)
}

export interface MentionCommand {
  name?: string
  description?: string
}

function useUserId(): string {
  return useAuthStore((s) => s.user?.id ?? "anonymous")
}

/**
 * Sandbox file search for "@" mentions. Caller gates `enabled` (no sandbox /
 * empty query → don't fire); results go stale fast so fresh keystrokes refetch.
 */
export function useFileSearch(containerId: string | null, query: string, enabled: boolean) {
  const userId = useUserId()
  return useQuery({
    queryKey: ["mention-files", userId, containerId, query] as const,
    queryFn: () =>
      http.get<FileSearchResult>(
        `/api/containers/${containerId}/files/search?q=${encodeURIComponent(query)}&limit=20`,
      ),
    enabled: enabled && containerId !== null,
    staleTime: 5_000,
  })
}

export function useSkills(assistant = false, sessionId?: string) {
  const userId = useUserId()
  const workspaceId = useWorkspaceStore((state) => state.currentId)
  const scope = assistant ? "surface=assistant" : "surface=mention" + (sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : "")
  return useQuery({
    queryKey: ["mention-skills", userId, workspaceId, scope] as const,
    queryFn: ({ signal }) => http.get<MentionSkill[]>(`/api/agent/skill?${scope}`,
      { signal, headers: workspaceId ? { "X-Workspace-Id": workspaceId } : undefined }),
    select: mentionableSkills,
    staleTime: 60_000,
  })
}

// Currently the backend returns []; the menu handles the empty list gracefully.
export function useCommands() {
  const userId = useUserId()
  return useQuery({
    queryKey: ["mention-commands", userId] as const,
    queryFn: () => http.get<MentionCommand[]>("/api/agent/command"),
    staleTime: 60_000,
  })
}
