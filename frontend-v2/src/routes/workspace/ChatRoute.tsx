import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react"
import { Navigate, useParams, useSearchParams } from "react-router"
import { Spinner } from "@/shared/ui/Spinner"
import { toast } from "@/shared/ui/Toast"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { ApiError } from "@/shared/api/http"
import type { MessageWithParts, PermissionRequest, QuestionRequest, Session, SessionStatus, SuggestionsPart } from "@/shared/types/api"
import {
  ChatFlow,
  MediaTemplateComposer,
  Composer,
  ExecutionEffectNotice,
  StopTaskNotice,
  TaskRoomBanner,
  RunErrorNotice,
  PermissionCard,
  QuestionDock,
  isBusyStatus,
  latestSuggestions,
  mergeTurns,
  useAbortSession,
  type SendRequest,
  useChatEvents,
  usePendingStore,
  usePermissionsQuery,
  useQuestionsQuery,
  useSendChat,
  useStreamStore,
} from "@/features/chat"
import { useSessionQuery } from "@/features/chat/api/message-actions"
import { useChatHistory } from "@/features/chat/hooks/useChatHistory"
import { useStopWithConfirm } from "@/features/chat/hooks/useStopWithConfirm"
import { useVoiceInputEcho } from "@/features/chat/hooks/useVoiceInputEcho"
import { useChatAgents, type ChatAgent } from "@/features/chat/api/agents"
import { useResourceMention } from "@/features/resources"
import { usePanelStore } from "@/features/workbench"
import { CONTROL_PARAM, PANEL_PARAM, readPanelRequest, paths } from "@/shared/router/paths"
import { useAuthStore } from "@/shared/api/auth-store"
import { useTranslation } from "react-i18next"

const EMPTY_MESSAGES: MessageWithParts[] = []
const EMPTY_PERMS: PermissionRequest[] = []
const EMPTY_QUESTIONS: QuestionRequest[] = []
const EMPTY_AGENTS: ChatAgent[] = []

function allowsTodoEdits(session: Session | undefined, readOnly: boolean, assistant: boolean) {
  return Boolean(session) && !readOnly && !assistant && !session?.assistant_managed
}

function isReadOnlySession(ownerId: string | undefined, currentUserId: string | undefined) {
  return Boolean(ownerId && currentUserId && ownerId !== currentUserId)
}

function attachmentSession(session: Session | undefined, error: unknown) {
  return error ? undefined : session
}

export function ComposerAccess({ readOnly, children }: { readOnly: boolean; children: ReactNode }) {
  const { t } = useTranslation("workspace")
  if (!readOnly) return children
  return (
    <div className="border-t border-hair px-5 py-3 text-center text-sm text-n600">
      {t("readOnlySession")}
    </div>
  )
}

function effectiveAgent(assistant: boolean, picked: string | undefined, server: string) {
  return assistant ? "assistant" : picked ?? server
}

function isAwaitingInput(status?: SessionStatus) {
  return status === "waiting_input" || status === "queued"
}

function WaitingForInput({ status, onCancel }: { status?: SessionStatus; onCancel: () => void }) {
  const { t } = useTranslation("chat")
  if (!isAwaitingInput(status)) return null
  return (
    <div className="text-n600 mx-auto flex w-full max-w-190 items-center justify-between px-4 py-2 text-xs" role="status">
      <span>{t(status === "waiting_input" ? "question.agentWaiting" : "question.queued")}</span>
      <button type="button" className="underline" onClick={onCancel}>{t("question.cancelWaiting")}</button>
    </div>
  )
}

/** A deleted conversation, or one outside the current workspace, answers 404/410. */
export function isGoneSession(error: unknown) {
  return error instanceof ApiError && (error.status === 404 || error.status === 410)
}

/** Not a crash: refreshing the same URL would fail again, so say why once and go home. */
export function GoneSession() {
  const { t } = useTranslation("common")
  useEffect(() => { toast("info", t("pageLoad.sessionGone")) }, [t])
  return <Navigate to={paths.app} replace />
}

export default function ChatRoute() {
  const { sessionId = "" } = useParams()
  const session = useSessionQuery(sessionId)
  if (isGoneSession(session.error)) return <GoneSession />
  if (session.error) throw session.error
  if (!session.data) return <div className="flex flex-1 items-center justify-center"><Spinner /></div>
  if (session.data.kind === "assistant") return <Navigate to={paths.assistant} replace />
  return <ChatSessionView key={sessionId} sessionId={sessionId} />
}

/** Quick prompts under a quiet personal-assistant conversation, for when the
 *  last answer offered none: the three things people most often come back for. */
function useAssistantQuickPrompts(turnKey: string | undefined): SuggestionsPart {
  const { t } = useTranslation("chat")
  return useMemo(() => ({
    type: "suggestions" as const,
    // A new answer brings the chips back after one was used.
    id: `assistant-quick:${turnKey ?? "start"}`,
    status: "completed" as const,
    items: (["progress", "waiting", "remember"] as const).map((key) => ({
      label: t(`assistant.quick.${key}.label`),
      prompt: t(`assistant.quick.${key}.prompt`),
      mode: key === "remember" ? "draft" as const : "send" as const,
    })),
  }), [t, turnKey])
}

interface AssistantExtrasInput {
  assistant: boolean
  welcome?: (fill: (prompt: string) => void) => ReactNode
  turns: ReturnType<typeof mergeTurns>
  status?: SessionStatus
  /** Suggestions the last answer offered; they win over the quick prompts. */
  modelSuggestions?: SuggestionsPart
  /** Read-only, failed, or waiting on a card: no prompts then. */
  readOnly: boolean
  runError: unknown
  pendingCards: number
  loading: boolean
  busy: boolean
  hasMore: boolean
}

/** The personal assistant's additions to an ordinary conversation view: the
 *  welcome page on an empty transcript, quick prompts when it is quiet, and a
 *  way for the welcome cards to fill the composer. */
function useAssistantExtras({ assistant, welcome, turns, status, modelSuggestions, readOnly, runError, pendingCards, loading, busy, hasMore }: AssistantExtrasInput) {
  const quickPrompts = useAssistantQuickPrompts(turns[turns.length - 1]?.key)
  const [draft, setDraft] = useState<{ text: string; nonce: number }>()
  const fill = useCallback((prompt: string) => {
    setDraft((previous) => ({ text: prompt, nonce: (previous?.nonce ?? 0) + 1 }))
  }, [])
  const blocked = readOnly || Boolean(runError) || pendingCards > 0
  const offerQuick = assistant && !blocked && status === "idle" && turns.length > 0
  const empty = !loading && turns.length === 0 && !busy && !hasMore
  return {
    suggestions: modelSuggestions ?? (offerQuick ? quickPrompts : undefined),
    draft,
    fill,
    // Settled after an answer: the person's own words alone are not yet a quiet moment.
    quiet: offerQuick && turns[turns.length - 1]?.kind === "assistant",
    welcomeView: welcome && empty ? welcome(fill) : null,
  }
}

/** The transcript, or what stands in for it: a spinner while the first page
 *  loads, the assistant's welcome on an empty conversation. */
function TranscriptArea({ loading, welcome, children }: { loading: boolean; welcome: ReactNode; children: ReactNode }) {
  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center">
        <Spinner className="size-6" />
      </div>
    )
  }
  return welcome ?? children
}

function chatEventSurface(assistant: boolean, override?: "assistant" | "workspace") {
  return override ?? (assistant ? "assistant" : "workspace")
}

/** A task's own conversation (the work), as opposed to the assistant's or an ordinary chat. */
function isRoom(session: Session | undefined, assistant: boolean): boolean {
  return !assistant && !!session?.task_control
}

export function ChatSessionView({ sessionId, assistant = false, sendRequest, welcome, extraFooter, aside, onSend, realtimeSurface, compact }: {
  sessionId: string; assistant?: boolean; sendRequest?: SendRequest
  realtimeSurface?: "assistant" | "workspace"
  compact?: boolean
  /** Shown instead of the empty transcript; `fill` puts a prompt into the composer. */
  welcome?: (fill: (prompt: string) => void) => ReactNode
  /** More pending cards after this conversation's own (the assistant's "needs you"). */
  extraFooter?: ReactNode
  /** Right above the composer; `quiet` once an answer has come and nothing runs or waits. */
  aside?: (context: { fill: (prompt: string) => void; quiet: boolean }) => ReactNode
  /** Every message the person sends; `empty` when it is the conversation's first. */
  onSend?: (context: { empty: boolean }) => void
}) {
  const { t: templateText } = useTranslation("skills")
  const { t } = useTranslation("chat")
  const currentUserId = useAuthStore((state) => state.user?.id)
  useChatEvents(sessionId, chatEventSurface(assistant, realtimeSurface))
  // A voice call's words land here before the assistant gets to them.
  useVoiceInputEcho(sessionId, assistant)

  // `?panel=desktop&control=1` is the URL form of a takeover card's link
  // (paths.desktopTakeover): open the panel on arrival, then drop the params
  // so a refresh or a copied link does not re-open it. The store is called
  // directly rather than through the bus: the layout's listener mounts after
  // this child effect on a cold load.
  const [searchParams, setSearchParams] = useSearchParams()
  useEffect(() => {
    const request = readPanelRequest(searchParams)
    if (!request || assistant) return
    usePanelStore.getState().openKind(request.kind, { desktopControl: request.control })
    const next = new URLSearchParams(searchParams)
    next.delete(PANEL_PARAM)
    next.delete(CONTROL_PARAM)
    setSearchParams(next, { replace: true })
  }, [searchParams, setSearchParams, assistant])

  const session = useSessionQuery(sessionId, { poll: true })
  const liveStatus = useStreamStore((s) => s.status.get(sessionId))
  const retry = useStreamStore((s) => s.retry.get(sessionId))
  const runError = useStreamStore((s) => s.runError.get(sessionId))
  const recoveredStatus = liveStatus ?? session.data?.status
  const sessionBusy = isBusyStatus(recoveredStatus)
  const chatHistory = useChatHistory(sessionId, sessionBusy)
  const messagesQ = chatHistory.messagesQ
  const permsQ = usePermissionsQuery(sessionBusy)
  const questionsQ = useQuestionsQuery()
  const errorMessage = useApiErrorMessage()

  useEffect(() => {
    if (permsQ.data) usePendingStore.getState().setPermissions(permsQ.data)
  }, [permsQ.data])
  useEffect(() => {
    if (questionsQ.data?.items) usePendingStore.getState().setQuestions(questionsQ.data.items, questionsQ.data.read)
  }, [questionsQ.data])
  useEffect(() => {
    if (messagesQ.error) toast("error", errorMessage(messagesQ.error))
  }, [messagesQ.error, errorMessage])

  const messages = useStreamStore((s) => s.messages.get(sessionId) ?? EMPTY_MESSAGES)
  const paused = chatHistory.pausedInputs
  const turns = useMemo(() => mergeTurns(messages), [messages])
  const historyScrollRef = useRef<HTMLDivElement>(null)
  // A tool part left as "running" is the fallback signal for busy, but only
  // while the session's real status is still unknown — a session opened
  // mid-run reads as busy from this before its first session.status event.
  // Once status is known it is authoritative: pressing stop sets it to idle,
  // and the button must flip at once rather than waiting for the backend to
  // finish tearing down and report the tool aborted. Reading a stale running
  // part as busy after an explicit idle is exactly what made stop feel dead.
  const hasRunningTool = useMemo(
    () =>
      messages.some((m) =>
        m.parts.some((p) => p.type === "tool" && (p.status === "running" || p.status === "pending")),
      ),
    [messages],
  )
  const busy = recoveredStatus === undefined ? hasRunningTool : sessionBusy

  const send = useSendChat(sessionId, sendRequest)
  const abort = useAbortSession(sessionId, session.data)
  const stopping = useStopWithConfirm(session.data, busy, () => {
    if (!abort.isPending) abort.mutate(undefined, { onError: (error) => toast("error", errorMessage(error)) })
  })
  const stop = stopping.stop

  // Which agent this conversation answers as. The session record is the
  // truth — the backend writes it on every switch, including the model's own
  // plan_enter/plan_exit — with an unsent pick layered on top so the picker
  // reacts before the next message goes out.
  //
  // The pick is dropped by comparing during render rather than in an effect:
  // an effect would render once with the stale pick still showing, which for
  // a mode indicator means briefly claiming the wrong mode.
  const { data: agents } = useChatAgents()
  const serverAgent = session.data?.agent ?? "build"
  const [pickedAgent, setPickedAgent] = useState<string | undefined>(undefined)
  const [seenAgent, setSeenAgent] = useState({ sessionId, serverAgent })
  if (seenAgent.sessionId !== sessionId || seenAgent.serverAgent !== serverAgent) {
    setSeenAgent({ sessionId, serverAgent })
    setPickedAgent(undefined)
  }
  const sessionAgent = effectiveAgent(assistant, pickedAgent, serverAgent)

  // Composition layer: the resource centre owns this data, the composer owns
  // the menu that shows it, and they meet here (ENGINEERING_SPEC §4.2).
  const resourceScope = useResourceMention(sessionId)

  const permissions = usePendingStore((s) => s.permissions.get(sessionId) ?? EMPTY_PERMS)
  const questions = usePendingStore((s) => s.questions.get(sessionId) ?? EMPTY_QUESTIONS)

  const loading = messagesQ.isLoading && messages.length === 0
  const readOnly = isReadOnlySession(session.data?.user_id, currentUserId)
  const modelSuggestions = latestSuggestions(turns, recoveredStatus, {
    readOnly, hasError: Boolean(runError), permissionCount: permissions.length, questionCount: questions.length,
  })
  const extras = useAssistantExtras({ assistant, welcome, turns, status: recoveredStatus, modelSuggestions,
    readOnly, runError, pendingCards: permissions.length + questions.length,
    loading, busy, hasMore: chatHistory.hasMore })

  // The task list used to live here, as a card pinned under the last turn,
  // fed by a REST query and thrown away when the run ended. It renders inside
  // the turn now (TodoCard), where the calls it organises actually are.
  //
  // The question dock sits here too, at the end of the transcript, because it
  // reads as the next turn in the conversation. It used to hang below the
  // scroll area as a sibling of the message list, and a tall one — a segment
  // approval carries three scripts and their prompts — took the whole column:
  // the list is `flex-1 min-h-0`, so it was free to shrink to 0px and the
  // conversation could not be scrolled at all while the run waited. Inside the
  // scroller a card of any height costs nothing but scrolling.
  const editableChat = !readOnly && !assistant
  const footer = (
    <>
      {permissions.map((p) => (
        <PermissionCard key={p.id} request={p} />
      ))}
      {questions.map((q) => (
        <QuestionDock key={q.id} request={q} resourceScope={resourceScope} />
      ))}
      {extraFooter}
    </>
  )

  return (
    <div className="flex h-full min-h-0 flex-col">
      <TaskRoomBanner session={session.data} />
      <TranscriptArea loading={loading} welcome={extras.welcomeView}>
        <MediaTemplateComposer.Provider value={!editableChat ? null : (assetId) => {
          extras.fill(templateText("mediaTemplates.makePrompt", { assetId }))
        }}>
        <ChatFlow key={sessionId} turns={turns} sessionId={sessionId} busy={busy} compact={compact}
          historyScrollRef={historyScrollRef}
          awaitingInput={isAwaitingInput(recoveredStatus)}
          footer={footer} onStop={stop} retry={retry}
          allowTodoEdits={allowsTodoEdits(session.data, readOnly, assistant)}
          allowAnalysisRetry={editableChat}
          hasMore={chatHistory.hasMore}
          loadingOlder={chatHistory.loadingOlder}
          onLoadOlder={chatHistory.loadOlder} />
        </MediaTemplateComposer.Provider>
      </TranscriptArea>
      {/* One line, and it must survive until the next send, so it stays
          above the composer rather than scrolling away with the transcript. */}
      <WaitingForInput status={recoveredStatus} onCancel={stop} />
      <StopTaskNotice open={stopping.showConfirm} pending={abort.isPending} onConfirm={stopping.confirm} onKeep={stopping.keep} />
      <ExecutionEffectNotice sessionId={sessionId} session={session.data} />
      {runError && (
        <RunErrorNotice
          message={runError}
          onDismiss={() => useStreamStore.getState().clearRunError(sessionId)}
        />
      )}
      {!assistant && !readOnly && (searchParams.has("templateAsset") || searchParams.has("reviseTemplate")) &&
        <div className="mx-auto w-full max-w-190 px-4 py-2">
          <button type="button" className="text-a700 text-sm underline" onClick={() => {
            const editionId = searchParams.get("reviseTemplate")
            const assetId = searchParams.get("templateAsset")
            extras.fill(editionId ? templateText("mediaTemplates.revisePrompt", { editionId })
              : templateText("mediaTemplates.makePrompt", { assetId }))
            const next = new URLSearchParams(searchParams)
            next.delete("templateAsset")
            next.delete("reviseTemplate")
            setSearchParams(next, { replace: true })
          }}>{templateText(searchParams.has("reviseTemplate") ? "mediaTemplates.revise" : "mediaTemplates.make")}</button>
        </div>}
      {aside?.({ fill: extras.fill, quiet: extras.quiet })}
      {!readOnly && paused && paused.length > 0 && (
        <section className="mx-auto max-h-36 w-full max-w-3xl overflow-y-auto px-4 text-sm">
          <p className="text-muted-foreground">{t("pausedInput.label")}</p>
          {paused.map((item) => <div key={item.id} className="flex items-center justify-between gap-3 py-1">
            <span className="min-w-0 whitespace-pre-wrap break-words">{item.text}</span>
            <button type="button" className="shrink-0 underline" onClick={() => void chatHistory.withdraw(item)}>{t("pausedInput.withdraw")}</button>
          </div>)}
        </section>
      )}
      <ComposerAccess readOnly={readOnly}>
        <Composer
          key={sessionId}
          assistant={assistant}
          compact={compact}
          busy={busy}
          suggestions={compact ? undefined : extras.suggestions}
          historyScrollRef={historyScrollRef}
          onSubmit={(text, opts) => {
            onSend?.({ empty: turns.length === 0 })
            return send(text, { ...opts, agent: sessionAgent })
          }}
          onStop={stop}
          stopTask={stopping.stopsTask}
          room={isRoom(session.data, assistant)}
          sessionModel={session.data?.model}
          sessionVariant={session.data?.variant}
          sessionVideoModel={session.data?.video_model}
          sessionVideoResolution={session.data?.video_resolution}
          sessionId={sessionId}
          attachmentSession={attachmentSession(session.data, session.error)}
          contextTokens={session.data?.token_usage?.context ?? 0}
          contextLimit={session.data?.token_usage?.limit ?? 0}
          agents={agents ?? EMPTY_AGENTS}
          sessionAgent={sessionAgent}
          onPickAgent={setPickedAgent}
          resourceScope={resourceScope}
          draft={extras.draft}
        />
      </ComposerAccess>
    </div>
  )
}
