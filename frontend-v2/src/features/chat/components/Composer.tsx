import type { RecordedVoice } from "../api/recorded-voice"
import {
  useEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react"
import { useTranslation } from "react-i18next"
import { ArrowUp, Square, X } from "lucide-react"
import { cn } from "@/shared/lib/cn"
import { useCreditBalance } from "@/shared/api/billing"
import { GptQuotaStatus, gptQuotaExhausted } from "@/shared/ui/GptQuotaStatus"
import { toast } from "@/shared/ui/Toast"
import { useConfigQuery } from "../api/config"
import { useComposerAttachments } from "../hooks/useComposerAttachments"
import { useMentionMenu } from "../hooks/useMentionMenu"
import { useSendShortcut } from "../hooks/useSendShortcut"
import { useComposerModels } from "../hooks/useComposerModels"
import { useComposerSuggestions } from "../hooks/useComposerSuggestions"
import { useComposerDrop } from "../hooks/useComposerDrop"
import { useMentionTrigger } from "../hooks/useMentionTrigger"
import { modelCompactionThreshold, modelContextLimit } from "../lib/model"
import { ContextRing } from "./composer/ContextRing"
import { InputGroup } from "./composer/InputGroup"
import { AttachmentRow } from "./composer/AttachmentRow"
import { ComposerActions } from "./composer/ComposerActions"
import { ModelControls } from "./composer/ModelControls"
import { ShortcutPicker } from "./composer/ShortcutPicker"
import { MentionMenu } from "./composer/MentionMenu"
import { ModePicker } from "./composer/ModePicker"
import { SuggestionChips } from "./composer/SuggestionChips"
import { SuggestionDock } from "./composer/SuggestionDock"
import { AiDisclosure } from "./AiDisclosure"
import { RecordedVoiceInput } from "./RecordedVoiceInput"
import type { Session, SuggestionsPart } from "@/shared/types/api"
import type { ChatAgent } from "../api/agents"
import type { MentionScope } from "../hooks/useMentionMenu"
import type { RestoredDraft } from "../lib/returned-input"

export interface ComposerSubmit {
  voiceMessage?: RecordedVoice
  /** Video model, only when the user actually picked one this turn. */
  videoModel?: string
  videoResolution?: string
  /** The agent to answer as, when the user changed it before sending. */
  agent?: string
  /** OSS asset ids of the message's attachments. */
  attachments?: string[]
  selectedSkills?: string[]
}

interface Props {
  assistant?: boolean
  compact?: boolean
  busy: boolean
  suggestions?: SuggestionsPart
  historyScrollRef?: RefObject<HTMLDivElement | null>
  /** May return a promise; the draft is only discarded once it resolves. */
  onSubmit: (text: string, opts: ComposerSubmit) => void | Promise<void>
  onStop?: () => void
  /** Stopping cancels an assistant task (not just this generation). */
  stopTask?: boolean
  /** A task's own conversation (the work): the placeholder says what typing here does. */
  room?: boolean
  autoFocus?: boolean
  /** Changes when the user moves to another conversation, which resets the
   *  picker — an unsent choice belongs to the chat it was made in. */
  draftKey?: string
  /** Persisted ID from the route, including while its metadata is loading. */
  sessionId?: string
  /** Current persisted owner/audience; required before an existing chat uploads. */
  attachmentSession?: Session
  /** Tokens the next request will carry, for the context ring. Absent on a
   *  chat that does not exist yet, where the answer is simply zero. */
  contextTokens?: number
  /** The window the backend actually used on this session's last run. Covers
   *  the case where the session is pinned to a model the config no longer
   *  lists, which would otherwise leave the ring with nothing to measure. */
  contextLimit?: number
  /** G2's mention/command menu mounts here — it renders inside the relative
   *  anchor that wraps the textarea, so it can position against the input. */
  mentionSlot?: ReactNode
  /** Agents a person may pick — build, plan, and any they defined. */
  agents?: ChatAgent[]
  /** The video model this conversation generates with. */
  sessionVideoModel?: string
  sessionVideoResolution?: string
  /** The agent this conversation is on. */
  sessionAgent?: string
  onPickAgent?: (name: string) => void
  /** Resource centre for the "@" menu, handed down by the workspace route —
   *  features do not reach across to each other (§4.2). Without it the menu
   *  falls back to sandbox files and skills only. */
  resourceScope?: MentionScope
  /** Text put into the box from outside; each new nonce applies once and
   *  focuses the box. */
  draft?: ComposerDraft
}

/** A welcome card's prompt replaces the draft. Messages a Stop handed back
 *  (`restored`) go in front of what is being typed, with their skills and files. */
export interface ComposerDraft {
  text: string
  nonce: number
  restored?: RestoredDraft
}

const EMPTY_AGENTS: ChatAgent[] = []
// Attachments upload straight from the browser to OSS, so they do not consume
// backend memory or WUYING tunnel bandwidth. Keep this in sync with the
// server-side asset ceiling in backend/api/assets.py.
const MAX_UPLOAD = 1024 * 1024 * 1024
/** A file still uploading, or one that failed, holds the send: sending would
 *  quietly leave it out of the message. */
function canSubmitText(text: string, attachmentCount: number, attachmentsHeld: boolean) {
  return (text.trim().length > 0 || attachmentCount > 0) && !attachmentsHeld
}

const EMPTY_DRAFT = { text: "", selectedSkills: [] as string[] }
const MAX_SELECTED_SKILLS = 32
const MAX_HEIGHT = 200 // matches max-h-50

/** The single round button that morphs between send and stop. */
function SendButton({ stop, stopTask, disabled, onClick }: { stop: boolean; stopTask?: boolean; disabled: boolean; onClick?: () => void }) {
  const { t } = useTranslation("chat")
  // In a task-linked conversation stop cancels the whole task, so the stop
  // state is red and named for what it does, not the same black square as
  // "stop generating".
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      aria-label={stop ? t(stopTask ? "composer.stopTask" : "composer.stop") : t("send")}
      className={cn("text-bg ms-auto flex size-10 flex-none items-center justify-center rounded-full transition-opacity disabled:opacity-40 sm:ms-0",
        stop && stopTask ? "bg-danger" : "bg-ink")}
    >
      {stop ? (
        <Square className="size-3.5 fill-current" strokeWidth={0} />
      ) : (
        <ArrowUp className="size-4.5" strokeWidth={2.75} />
      )}
    </button>
  )
}


function placeholderKey(dragging: boolean, busy: boolean, assistant: boolean, room = false): string {
  if (dragging) return "composer.dropTitle"
  if (room && !busy) return "composer.placeholderRoom"
  const prefix = assistant ? "assistant.composer" : "composer"
  return `${prefix}.${busy ? "placeholderRunning" : "placeholder"}`
}

/** Design composer: a single focus-owning shell (InputGroup) holding the
 *  attachment strip, the chromeless textarea, and one action row whose sole
 *  round button morphs between send and stop. */
export function Composer({
  assistant = false,
  compact = false,
  busy,
  suggestions,
  historyScrollRef,
  onSubmit,
  onStop,
  stopTask = false,
  room = false,
  autoFocus,
  mentionSlot,
  sessionVideoModel,
  sessionVideoResolution,
  draftKey,
  sessionId,
  attachmentSession,
  contextTokens = 0,
  contextLimit = 0,
  agents = EMPTY_AGENTS,
  sessionAgent = "build",
  onPickAgent,
  resourceScope,
  draft: externalDraft,
}: Props) {
  const { t } = useTranslation("chat")
  const { data: config } = useConfigQuery()
  const { data: balance } = useCreditBalance()
  const quotaBlocked = gptQuotaExhausted(balance?.gpt_quota, balance?.mode)
  const [draft, setDraft] = useState(EMPTY_DRAFT)
  const { text, selectedSkills } = draft
  const editText = (text: string) => setDraft((current) => ({ ...current, text }))
  const [caret, setCaret] = useState(0)
  const taRef = useRef<HTMLTextAreaElement>(null)
  const composing = useRef(false)

  const sessionKey = sessionId ?? draftKey
  const { attachments, containerId, canAttach } = useComposerAttachments(assistant, sessionId, attachmentSession)
  const shortcut = useSendShortcut()

  const choices = useComposerModels({
    config,
    sessionVideoModel,
    sessionVideoResolution,
    sessionKey,
  })
  const { video } = choices
  const models = config?.models
  const activeId = config?.default_model

  const pickFiles = (files: File[]) => {
    const ok = files.filter((f) => {
      if (f.size > MAX_UPLOAD) {
        toast("error", t("attachTooLarge"))
        return false
      }
      return true
    })
    attachments.addFiles(ok)
  }

  const drop = useComposerDrop({ enabled: canAttach, onFiles: pickFiles })

  const mention = useMentionMenu({
    assistant,
    sessionId,
    text,
    caret,
    textareaRef: taRef,
    containerId,
    onReplace: (nextText, nextCaret) => {
      editText(nextText)
      setCaret(nextCaret)
    },
    scope: resourceScope,
    onPickResource: attachments.addResource,
    onPickSkill: (name) => {
      if (selectedSkills.includes(name)) return true
      if (selectedSkills.length >= MAX_SELECTED_SKILLS) {
        toast("info", t("composer.skillSelectionLimit", { limit: MAX_SELECTED_SKILLS }))
        return false
      }
      setDraft({ ...draft, selectedSkills: [...selectedSkills, name] })
      return true
    },
  })

  const openResources = useMentionTrigger({
    text,
    textareaRef: taRef,
    onReplace: (nextText, nextCaret) => {
      editText(nextText)
      setCaret(nextCaret)
    },
  })

  useEffect(() => {
    const ta = taRef.current
    if (!ta) return
    ta.style.height = "auto"
    // Let CSS size an empty field; only a draft needs a measured height.
    if (text) ta.style.height = `${Math.min(ta.scrollHeight, MAX_HEIGHT)}px`
  }, [text])

  const appliedDraft = useRef<number | undefined>(undefined)
  useEffect(() => {
    if (!externalDraft || appliedDraft.current === externalDraft.nonce) return
    appliedDraft.current = externalDraft.nonce
    const restored = externalDraft.restored
    setDraft((current) => restored
      ? {
          text: [externalDraft.text, current.text].filter(Boolean).join("\n"),
          selectedSkills: [...new Set([...restored.selectedSkills, ...current.selectedSkills])].slice(0, MAX_SELECTED_SKILLS),
        }
      : { text: externalDraft.text, selectedSkills: [] })
    restored?.attachments.forEach(attachments.addResource)
    setCaret(externalDraft.text.length)
    const ta = taRef.current
    if (ta) {
      ta.focus()
      ta.setSelectionRange(externalDraft.text.length, externalDraft.text.length)
    }
  }, [externalDraft, attachments.addResource])

  const hasAttachments = attachments.items.length > 0
  const canSend = !quotaBlocked && canSubmitText(text, attachments.items.length + selectedSkills.length,
    attachments.uploading || attachments.failed)
  const showStop = busy && !!onStop

  const submitRequest = (request: string, assetIds?: string[], skills?: string[]) =>
    onSubmit(request, {
      videoModel: video.pending,
      videoResolution: video.pendingResolution,
      attachments: assetIds,
      ...(skills?.length ? { selectedSkills: skills } : {}),
    })

  const suggestionChips = useComposerSuggestions({
    busy: busy || quotaBlocked,
    draft: text,
    hasAttachments: hasAttachments || selectedSkills.length > 0,
    suggestions,
    sessionKey,
    onSend: submitRequest,
    onFill: (prompt) => {
      editText(prompt)
      setCaret(prompt.length)
      taRef.current?.focus()
    },
    onFailure: (prompt) => {
      setDraft((current) => current.text || current.selectedSkills.length ? current : { ...current, text: prompt })
      taRef.current?.focus()
    },
  })

  const submit = () => {
    if (!canSend) return
    const prompt = [...selectedSkills.map((name) => `@skill:${name}`), text.trim()].join(" ").trim()
    const decorated = assistant ? prompt || t("assistant.attachedRequest", { count: attachments.items.length })
      : attachments.decorate(prompt)
    const assetIds = attachments.assetIds()
    const savedAttachments = attachments.items
    // Clear optimistically so the composer feels immediate, but keep the draft
    // and put it back if the send never lands. Discarding it up front meant a
    // rejected send — a quota, a dropped connection — silently ate what the
    // person had typed, with the empty box reading as success.
    setDraft(EMPTY_DRAFT)
    attachments.clear()

    // `video.pending`, not `video.activeId`: sending the resolved default
    // would pin every conversation to it, including ones that never chose.
    const result = submitRequest(decorated, assetIds, selectedSkills)
    if (result && typeof result.then === "function") {
      void result.catch(() => {
        setDraft((current) => current === EMPTY_DRAFT ? draft : current)
        attachments.restore(savedAttachments)
      })
    }
  }

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // IME double-guard: React's composing flag plus the legacy 229 keyCode.
    if (composing.current || e.nativeEvent.isComposing || e.keyCode === 229) return
    // The open menu owns ↑↓/Enter/Tab/Esc so picking an item never sends.
    if (mention.onKeyDown(e)) return
    if (shortcut.matches(e)) {
      e.preventDefault()
      submit()
    }
  }

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const files = [...e.clipboardData.files]
    if (files.length === 0 || !canAttach) return
    // Let a genuine text paste through; only intercept pure file payloads.
    if (!e.clipboardData.getData("text/plain")) e.preventDefault()
    pickFiles(files)
  }

  const placeholder = t(placeholderKey(drop.dragging, busy, assistant, room))

  return (
    <div className={cn(
      "flex-none pt-1",
      compact ? "px-4 pb-1" : "px-3 pb-[max(0.25rem,env(safe-area-inset-bottom))] sm:px-6.5",
    )}>
      <div className="mx-auto w-full max-w-190">
        {quotaBlocked && (
          <div className="mb-2 rounded-lg border border-hair bg-card px-4 py-2">
            <GptQuotaStatus quota={balance?.gpt_quota} mode={balance?.mode} />
          </div>
        )}
        {(suggestionChips.visible || suggestionChips.loading) && (
          <SuggestionDock historyScrollRef={historyScrollRef}>
            <SuggestionChips
              items={suggestionChips.visible?.items ?? []}
              loading={suggestionChips.loading}
              onSelect={suggestionChips.select}
            />
          </SuggestionDock>
        )}
        <InputGroup dragging={drop.dragging} {...drop.dragHandlers}>
          {selectedSkills.length > 0 && <div className="scr flex gap-1 overflow-x-auto px-4 pt-2">
            {selectedSkills.map((name) => <button key={name} type="button"
              aria-label={`${t("common:action.delete")} @skill:${name}`}
              className="inline-flex shrink-0 items-center gap-1 rounded-full border border-hair px-2 py-0.5 text-xs"
              onClick={() => setDraft((current) => ({
                ...current, selectedSkills: current.selectedSkills.filter((item) => item !== name),
              }))}>
              @skill:{name}<X className="size-3" aria-hidden="true" />
            </button>)}
          </div>}
          <AttachmentRow items={attachments.items} onRemove={attachments.remove} />
          {attachments.failed && (
            <p role="status" className="text-danger px-5 pt-1.5 text-2xs">{t("attachFailedHint")}</p>
          )}

          {/* Mention-menu anchor: relative so G2 can absolutely-position its
              popover against the textarea. */}
          <div className="relative">
            <textarea
              ref={taRef}
              value={text}
              autoFocus={autoFocus}
              rows={1}
              onChange={(e) => {
                editText(e.target.value)
                setCaret(e.target.selectionStart ?? e.target.value.length)
              }}
              onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
              onKeyDown={onKeyDown}
              onPaste={onPaste}
              onCompositionStart={() => (composing.current = true)}
              onCompositionEnd={() => (composing.current = false)}
              placeholder={placeholder}
              className={cn(
                "scr text-ink placeholder:text-n700 block max-h-50 min-h-8 w-full resize-none border-none bg-transparent px-5 text-lg leading-6 transition-[height] outline-none",
                attachments.items.length > 0 ? "pt-1.5" : "pt-2",
              )}
            />
            {mention.open && (
              <MentionMenu
                sections={mention.sections}
                activeIndex={mention.activeIndex}
                onActiveIndexChange={mention.setActiveIndex}
                onSelect={mention.select}
                scope={resourceScope}
              />
            )}
            {mentionSlot}
          </div>

          <div className="flex flex-wrap items-center gap-1 px-3">
            <RecordedVoiceInput draftKey={sessionKey ?? "new"} disabled={quotaBlocked || hasAttachments || selectedSkills.length > 0}
              onSend={(text, voiceMessage) => onSubmit(text, {
                videoModel: video.pending,
                videoResolution: video.pendingResolution, voiceMessage,
              })} />
            <ComposerActions
              disabled={!canAttach}
              title={canAttach ? t("attach") : t("attachUnavailable")}
              onFiles={pickFiles}
              onBrowseResources={openResources}
              hasResources={!!resourceScope}
            />

            {!assistant && (
              <ModePicker agents={agents} activeId={sessionAgent} onPick={onPickAgent} disabled={busy} />
            )}
            <span className="flex-1" aria-hidden />
            <ModelControls choices={choices} chatOnly={assistant} />
            {!assistant && <>
              <ContextRing
                used={contextTokens}
                limit={modelContextLimit(activeId, models, contextLimit)}
                compactionThreshold={modelCompactionThreshold(activeId, models, "medium")}
              />
              <ShortcutPicker shortcut={shortcut.shortcut} onChange={shortcut.setShortcut} />
            </>}
            <SendButton
              stop={showStop}
              stopTask={stopTask}
              disabled={!showStop && !canSend}
              onClick={showStop ? onStop : submit}
            />
          </div>

          <AiDisclosure />
        </InputGroup>
      </div>
    </div>
  )
}
