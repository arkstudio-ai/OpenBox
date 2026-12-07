import type { RecordedVoice } from "./recorded-voice"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useAuthStore } from "@/shared/api/auth-store"
import { ApiError, http } from "@/shared/api/http"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import type { MessageWithParts, Session } from "@/shared/types/api"
import { sessionListKey } from "@/shared/api/session-list"
import { chatKeys } from "./keys"
import { usePendingStore } from "../stores/pending"
import { isOptimistic, useStreamStore } from "../stores/stream"
import { pendingTaskStop } from "../lib/session-stop"
import { mergeReturnedInputs, type ReturnedInput } from "../lib/returned-input"
import { confirmPendingSend } from "../lib/pending-send"
import { useReturnedDrafts } from "../stores/returned-drafts"
import { useChatPollInterval } from "../hooks/useChatPollInterval"

export function useUserId(): string {
  return useAuthStore((s) => s.user?.id ?? "anonymous")
}

/** Turns per history page. A turn runs from one user message to the next, so a
 *  run of tool steps never straddles two pages. */
export const HISTORY_TURNS = 8

export interface HistoryPage {
  messages: MessageWithParts[]
  /** Older messages exist before the first one returned (never after a cursor). */
  has_more: boolean
}

export interface HistoryCursor {
  /** The turns before this message. */
  before?: string
  /** This message and everything newer: the part of a chat that can still change. */
  after?: string
  turns?: number
}

/** A page of a conversation, newest turns first. Chats used to be read from
 *  offset 0 to the end on every open and every poll — a megabyte a second for a
 *  350-message conversation while a run was live. */
export function fetchHistory(sessionId: string, cursor: HistoryCursor = {}, signal?: AbortSignal): Promise<HistoryPage> {
  const params = new URLSearchParams({ turns: String(cursor.turns ?? HISTORY_TURNS) })
  if (cursor.before) params.set("before", cursor.before)
  if (cursor.after) params.set("after", cursor.after)
  return http.get<HistoryPage>(`/api/agent/session/${sessionId}/history?${params}`, { signal })
}

/** The message a page was anchored to was deleted (regenerate, dismiss,
 *  revert): drop what is held and start again from the newest turns. */
export function isHistoryCursorGone(error: unknown): boolean {
  return error instanceof ApiError && error.code === "HISTORY_CURSOR_GONE"
}

/** Where live catch-up resumes: the newest message the server has confirmed. */
export function newestPersistedId(messages: readonly MessageWithParts[] | undefined): string | undefined {
  const list = messages ?? []
  for (let i = list.length - 1; i >= 0; i -= 1) {
    if (!isOptimistic(list[i])) return list[i].id
  }
  return undefined
}

/** The newest turns of a conversation. Taken on every route mount and again
 *  whenever an event invalidates it — a terminal status, an answered question,
 *  a reconnect — then merged into any older pages the reader has loaded. */
export function useMessagesQuery(sessionId: string) {
  const userId = useUserId()
  return useQuery({
    queryKey: chatKeys.messages(userId, sessionId),
    queryFn: ({ signal }) => fetchHistory(sessionId, {}, signal),
    enabled: sessionId.length > 0,
    refetchOnMount: "always",
  })
}

export interface LiveHistory extends HistoryPage {
  /** Nothing confirmed was held yet, so this is the newest window, not a catch-up. */
  windowed: boolean
}

/** While a run is live, re-read the newest confirmed message and everything
 *  after it to recover missed updates. A reconnect replays only durable state, not the
 *  frames missed while the page was away, so this is how a reopened page
 *  converges — without downloading the rest of the conversation each time. */
export function useLiveHistory(sessionId: string, live: boolean) {
  const userId = useUserId()
  const interval = useChatPollInterval(live && Boolean(sessionId))
  return useQuery({
    queryKey: chatKeys.liveHistory(userId, sessionId),
    queryFn: async ({ signal }): Promise<LiveHistory> => {
      const after = newestPersistedId(useStreamStore.getState().messages.get(sessionId))
      const page = await fetchHistory(sessionId, after ? { after } : {}, signal)
      return { ...page, windowed: !after }
    },
    enabled: live && sessionId.length > 0,
    refetchInterval: interval,
    // The next tick is the retry; a vanished anchor is handled by the caller.
    retry: false,
    gcTime: 0,
  })
}

/** Put the turns before the oldest confirmed message in front of the view. */
export async function loadOlderHistory(sessionId: string): Promise<void> {
  const store = useStreamStore.getState()
  const before = store.messages.get(sessionId)?.find((m) => !isOptimistic(m))?.id
  if (!before || store.history.get(sessionId)?.loadingOlder) return
  store.setHistoryLoading(sessionId, true)
  try {
    const page = await fetchHistory(sessionId, { before })
    useStreamStore.getState().prependHistory(sessionId, before, page.messages, page.has_more)
  } finally {
    useStreamStore.getState().setHistoryLoading(sessionId, false)
  }
}

export interface SendMessageVars {
  voiceMessage?: RecordedVoice
  text: string
  model?: string
  modelSelected?: boolean
  /** null explicitly clears the conversation override. */
  variant?: string | null
  /** Video model for this turn; the backend records it on the session. */
  videoModel?: string
  /** Video resolution tier for this turn; recorded on the session like the model. */
  videoResolution?: string
  agent?: string
  attachments?: string[]
  selectedSkills?: string[]
  clientMessageId: string
}

export type SendRequest = (vars: SendMessageVars) => Promise<unknown>

export function retryVideoAnalysis(sessionId: string, partId: string) {
  return http.post<{ metadata: { status?: string; retryable?: boolean; analysis?: { topic?: string } } }>(
    `/api/agent/session/${encodeURIComponent(sessionId)}/video-analysis/${encodeURIComponent(partId)}/retry`, {},
  )
}

/** One wire path for both a new conversation's first prompt and later turns. */
export function sendPromptAsync(sessionId: string, vars: SendMessageVars) {
  return http.post<{ ok: boolean }>(`/api/agent/session/${sessionId}/prompt_async`, {
    text: vars.text,
    agent: vars.agent,
    model: vars.model,
    model_selected: vars.modelSelected,
    video_model: vars.videoModel,
    video_resolution: vars.videoResolution,
    variant: vars.variant,
    attachments: vars.attachments?.length ? vars.attachments : undefined,
    client_message_id: vars.clientMessageId,
    voice_asset_id: vars.voiceMessage?.asset_id,
    selected_skills: vars.selectedSkills?.length ? vars.selectedSkills : undefined,
  })
}

export function useSendMessage(sessionId: string, submit?: SendRequest) {
  const qc = useQueryClient()
  const userId = useUserId()
  return useMutation({
    mutationFn: (vars: SendMessageVars) => submit ? submit(vars) : sendPromptAsync(sessionId, vars),
    // The backend records the chosen model on the session, so the cached copy
    // is stale the moment a send goes out — and it is what restores the picker
    // when the user comes back to this conversation.
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["session", userId, sessionId] }),
  })
}

export interface StopReceipt {
  ok: boolean
  /** Queued messages Stop canceled, for the composer; absent on a task stop. */
  returnedInputs?: ReturnedInput[]
  task_control?: { command_id: string }
}

export async function stopSession(sessionId: string, session?: Session): Promise<StopReceipt> {
  if (session?.kind === "assistant" || !session?.assistant_managed) {
    return http.post<StopReceipt>(`/api/agent/session/${sessionId}/abort`)
  }
  const target = session.task_control
  if (!target || session.id !== sessionId) throw new ApiError(409, "ASSISTANT_TASK_CONTROL_REQUIRED",
    "Reload this execution page or use its original task card to stop the task")
  const user = useAuthStore.getState().user?.id
  const workspace = useWorkspaceStore.getState().currentId
  if (!user || !workspace || session.user_id !== user || session.workspace_id !== workspace) {
    throw new ApiError(409, "ASSISTANT_STOP_TARGET_CHANGED", "The task stop target is unavailable; reload this conversation")
  }
  const identity = pendingTaskStop(JSON.stringify([user, workspace, sessionId]), target)
  if (user !== useAuthStore.getState().user?.id || workspace !== useWorkspaceStore.getState().currentId) {
    throw new ApiError(409, "ASSISTANT_STOP_TARGET_CHANGED", "The task stop target is unavailable; reload this conversation")
  }
  try {
    const receipt = await http.post<StopReceipt>(
      `/api/agent/session/${sessionId}/abort`,
      { task_control: identity.body },
      { headers: { "X-Workspace-Id": workspace } })
    if (!receipt.ok || !receipt.task_control?.command_id) throw new Error("Unconfirmed task stop receipt")
    identity.confirmed()
    return receipt
  } catch (error) {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status)) identity.confirmed()
    throw error
  }
}

export function useAbortSession(sessionId: string, session?: Session) {
  const qc = useQueryClient()
  const userId = useUserId()
  return useMutation({
    mutationFn: () => stopSession(sessionId, session),
    onMutate: () => (usePendingStore.getState().questions.get(sessionId) ?? []).map((q) => q.id),
    onSuccess: (result, _vars, oldQuestions) => {
      // Their text goes back into the composer; the queued echoes must not
      // read as messages still on their way. The canceled identity is
      // forgotten so sending the same words again starts a new message.
      for (const input of result.returnedInputs ?? []) {
        if (!input.clientMessageId) continue
        useStreamStore.getState().dropOptimistic(sessionId, input.clientMessageId)
        confirmPendingSend(input.clientMessageId)
      }
      // Held here, not in a mutate() callback: those are dropped when the
      // page unmounts before Stop answers.
      const restored = mergeReturnedInputs(result.returnedInputs)
      if (restored) useReturnedDrafts.getState().hold(sessionId, restored)
      if (!session?.assistant_managed || session.kind === "assistant") {
        for (const id of oldQuestions ?? []) usePendingStore.getState().removeQuestion(id)
      }
      void qc.invalidateQueries({ queryKey: ["session", userId, sessionId] })
      void qc.invalidateQueries({ queryKey: chatKeys.questions(userId) })
      void qc.invalidateQueries({ queryKey: chatKeys.messages(userId, sessionId) })
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["session", userId, sessionId] })
      void qc.invalidateQueries({ queryKey: ["assistant", userId] })
    },
  })
}

export interface CreateSessionVars {
  videoModel?: string
  videoResolution?: string
  projectId?: string
  model?: string
  variant?: string | null
  agent?: string
}

export function useCreateSession() {
  const userId = useUserId()
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (vars: CreateSessionVars) =>
      http.post<Session>("/api/agent/session", {
        project_id: vars.projectId,
        model: vars.model,
        video_model: vars.videoModel,
        video_resolution: vars.videoResolution,
        variant: vars.variant,
        agent: vars.agent,
      }),
    onSuccess: (session) => {
      qc.setQueryData(["session", userId, session.id], session)
      if (session.workspace_id) {
        const list = sessionListKey(userId, session.workspace_id)
        qc.setQueryData<Session[]>(list, (rows) => rows && [session, ...rows.filter((row) => row.id !== session.id)])
      } else {
        void qc.invalidateQueries({ queryKey: ["sessions", userId] }, { cancelRefetch: false })
      }
    },
  })
}
