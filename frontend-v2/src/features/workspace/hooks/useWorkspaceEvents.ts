// WS → session-list bridge: keeps sidebar/topbar session state fresh.
import { useEffect } from "react"
import { useQueryClient } from "@tanstack/react-query"
import { wsClient } from "@/shared/ws/client"
import type { Session } from "@/shared/types/api"
import { useAuthStore } from "@/shared/api/auth-store"
import { workspaceKeys } from "../api/keys"
import { useWorkspaceStore } from "@/shared/api/workspace-store"

export function useWorkspaceEvents(surface: "assistant" | "workspace" = "workspace") {
  const qc = useQueryClient()
  const userId = useAuthStore((s) => s.user?.id ?? "anonymous")
  const workspaceId = useWorkspaceStore((s) => s.currentId)

  useEffect(() => {
    void wsClient.connect(surface)
    const sessions = workspaceKeys.sessions(userId, workspaceId)
    const balance = ["billing", userId, workspaceId, "balance"] as const
    // A create/send burst emits several distinct events. Reconcile the list
    // once per burst, including metadata the status frames do not carry.
    let pending: ReturnType<typeof setTimeout> | undefined
    const refreshSessions = () => {
      if (pending !== undefined) return
      pending = setTimeout(() => {
        pending = undefined
        void qc.invalidateQueries({ queryKey: sessions })
      }, 250)
    }
    const refreshBalance = () => void qc.invalidateQueries({ queryKey: balance }, { cancelRefetch: false })
    const refreshSearch = () => void qc.invalidateQueries({ queryKey: ["session-search", userId, workspaceId] })
    const subs = [
      wsClient.on("session.status", (data) => {
        if (data.recovery) return
        refreshSessions()
        if (["idle", "error", "waiting_input"].includes(data.status)) refreshBalance()
      }),
      wsClient.on("session.title", ({ sessionId, title }) => {
        const rows = qc.getQueryData<Session[]>(sessions)
        if (rows?.some((row) => row.id === sessionId)) {
          qc.setQueryData(sessions, rows.map((row) => row.id === sessionId ? { ...row, title } : row))
        } else {
          refreshSessions()
        }
        refreshSearch()
      }),
      wsClient.on("session.deleted", (data) => {
        if (data.workspaceId === workspaceId) { refreshSessions(); refreshSearch() }
      }),
      wsClient.on("session.updated", (data) => {
        if (!data.token_usage || data.agent || data.planUpdated) refreshSessions()
      }),
      wsClient.on("__connected", () => {
        refreshSessions()
        refreshBalance()
      }),
    ]
    return () => {
      clearTimeout(pending)
      subs.forEach((off) => off())
    }
  }, [qc, userId, workspaceId, surface])

  useEffect(() => {
    return () => {
      // Disconnect only when the workspace unmounts entirely (sign-out).
      wsClient.disconnect()
    }
  }, [])
}
