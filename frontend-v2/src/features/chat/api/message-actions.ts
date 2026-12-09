// Per-message actions backed by the OpenBox agent API: reactions and forking,
// plus the single-session read the meta bar uses to resolve the model name.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ApiError, http } from "@/shared/api/http"
import type { MessageReaction, ReactionReason, Session } from "@/shared/types/api"
import { isBusyStatus, useStreamStore } from "../stores/stream"
import { chatKeys } from "./keys"
import { useUserId } from "./messages"
import { useChatPollInterval } from "../hooks/useChatPollInterval"

/** One session by id. Shares the ["session", userId, id] cache with the
 *  workspace layer, so both read the same fetched entry. Only the conversation
 *  view owns the live timer; each historical badge is a passive subscriber. */
export function useSessionQuery(sessionId: string, { poll = false }: { poll?: boolean } = {}) {
  const userId = useUserId()
  const interval = useChatPollInterval(poll && Boolean(sessionId))
  const qc = useQueryClient()
  return useQuery({
    queryKey: ["session", userId, sessionId],
    queryFn: async () => {
      const before = useStreamStore.getState()
      const session = await http.get<Session>(`/api/agent/session/${sessionId}`)
      const after = useStreamStore.getState()
      const latest = after.status.get(sessionId)
      // An in-flight fallback read must not restart a settled run's timer
      // or overwrite a newer generation's status in either cache.
      if (latest && after.statusRevision.get(sessionId) !== before.statusRevision.get(sessionId)) {
        return { ...session, status: latest }
      }
      after.setStatus(sessionId, session.status)
      // The live delta timer stops with the run. Repair the final transcript
      // even when HTTP saw the terminal edge before the socket did.
      const ended = (isBusyStatus(latest) || latest === "queued") && latest !== session.status && !isBusyStatus(session.status)
      if (ended) {
        void qc.invalidateQueries({ queryKey: chatKeys.messages(userId, sessionId) }, { cancelRefetch: false })
      }
      if (session.status === "waiting_input" && latest !== "waiting_input") {
        // The first list read may still hold a pre-card snapshot on a cold mount.
        // Start a fresh read even if that initial query has no cached data yet.
        void qc.resetQueries({ queryKey: chatKeys.questions(userId) })
      } else if (ended) {
        // An approval card the run stopped waiting on (expiry, Stop) may have left while the socket was down.
        void qc.invalidateQueries({ queryKey: chatKeys.questions(userId) })
      }
      return session
    },
    enabled: sessionId.length > 0,
    staleTime: 30_000,
    refetchOnMount: poll ? "always" : true,
    // The DB status is the recovery source when WebSocket events were missed.
    // Keep polling only while it says work is live; the idle response stops
    // the timer, so completed conversations stay quiet.
    refetchInterval: (query) => (isBusyStatus(query.state.data?.status) || query.state.data?.status === "queued") && interval,
  })
}

/** Assistant task evidence is retained; continuation is a new durable input. */
export function usePreserveAssistantEvidence(sessionId: string) {
  const { data } = useSessionQuery(sessionId)
  return data?.kind === "assistant" || data?.assistant_managed === true
}

/** Why a thumbs-down was given, in the order they are offered. The personal assistant learns how to
 *  talk from the ones that keep coming back (backend assistant/style.py). */
export const REACTION_REASONS: readonly ReactionReason[] = ["too_long", "too_short", "off_topic", "wrong", "tone"]

interface ReactionVars {
  messageId: string
  reaction: MessageReaction
  /** Only with "down". */
  reason?: ReactionReason | null
}

/** POST a thumbs up/down (or `null` to clear) for one assistant message, and why for a down. */
export function useSetReaction(sessionId: string) {
  return useMutation({
    mutationFn: ({ messageId, reaction, reason }: ReactionVars) =>
      http.post<{ ok: boolean; reaction: MessageReaction; reason: ReactionReason | null }>(
        `/api/agent/session/${sessionId}/message/${messageId}/reaction`,
        reason ? { reaction, reason } : { reaction },
      ),
  })
}

/** A refusal saying this tab's transcript is out of date: the turn is already
 *  gone (404), or the server could not remove it as the tab sees it (409, for
 *  example `TRANSCRIPT_CONFLICT`). Reloading drops an action that no longer
 *  applies instead of leaving it to be pressed again. */
function staleTranscript(error: unknown) {
  return error instanceof ApiError && (error.status === 404 || error.status === 409)
}

/** Discard the local snapshot and read the transcript again. The stream
 *  store is cleared rather than merged: its merge keeps whichever copy has
 *  more parts, which would resurrect exactly the messages that were deleted. */
function useReloadTranscript(sessionId: string) {
  const userId = useUserId()
  const qc = useQueryClient()
  return () => {
    useStreamStore.getState().clearMessages(sessionId)
    void qc.invalidateQueries({ queryKey: chatKeys.messages(userId, sessionId) })
    void qc.invalidateQueries({ queryKey: ["session", userId, sessionId] })
  }
}

/** Answer the same prompt again, discarding this assistant turn.
 *
 *  The server deletes the turn, so the local snapshot is stale the moment this
 *  succeeds, and the transcript is read again.
 */
export function useRegenerate(sessionId: string) {
  const reload = useReloadTranscript(sessionId)
  return useMutation({
    mutationFn: ({ messageId, model }: { messageId: string; model?: string }) =>
      http.post<{ ok: boolean; from_message: string }>(
        `/api/agent/session/${sessionId}/regenerate/${messageId}`,
        model ? { model } : {},
      ),
    onSuccess: reload,
    onError: (error) => {
      if (staleTranscript(error)) reload()
    },
  })
}

/** Drop a turn that failed, once the user has moved past it.
 *
 *  Same reload as {@link useRegenerate}, and for the same reason: the server
 *  removed messages, so the local snapshot has to be read again.
 */
export function useDismissFailedTurn(sessionId: string) {
  const reload = useReloadTranscript(sessionId)
  return useMutation({
    mutationFn: (messageId: string) =>
      http.delete<{ ok: boolean; removed: number }>(
        `/api/agent/session/${sessionId}/message/${messageId}`,
      ),
    onSuccess: reload,
    onError: (error) => {
      if (staleTranscript(error)) reload()
    },
  })
}

/** Fork the conversation at a message into a fresh session. */
export function useForkMessage(sessionId: string) {
  const userId = useUserId()
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (messageId: string) =>
      http.post<Session>(`/api/agent/session/${sessionId}/fork`, { message_id: messageId }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["sessions", userId] }),
  })
}
