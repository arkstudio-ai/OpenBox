import { useEffect, useRef, useState, useSyncExternalStore } from "react"
import { useMutation } from "@tanstack/react-query"
import { Paperclip, Sparkles, X } from "lucide-react"
import { http } from "@/shared/api/http"
import { cn } from "@/shared/lib/cn"
import { button, field, primary } from "../shared"
import { workshopPath, type Draft, type Rules, type SamplePlan, type UploadAsset } from "./api"
import type { FilledSample } from "./AssistPanel"
import { Waiting } from "./fields"
import { useWorkshopErrorMessage, useWorkshopText } from "./text"

/** What the step on screen lets the conversation read and fill. */
interface Targets {
  rules?: { read: () => object; fill: (rules: Rules) => void }
  sample?: { read: () => SamplePlan | undefined; fill: (sample: FilledSample) => void }
}
// One workshop dialog is open at a time, so the step on screen registers here.
const targets: Targets = {}
// The panel re-renders when a form comes or goes, so its fill buttons follow the form.
let presence = 0
const listeners = new Set<() => void>()
function announce() {
  presence++
  listeners.forEach((listener) => listener())
}
function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** A step offers its form to the conversation while it is on screen and editable. */
export function useChatTarget<K extends keyof Targets>(kind: K, target: Targets[K] | null) {
  const offered = target !== null
  // The latest closures, every render.
  useEffect(() => {
    if (target) targets[kind] = target
  })
  useEffect(() => {
    if (!offered) return
    announce()
    return () => {
      delete targets[kind]
      announce()
    }
  }, [kind, offered])
}

/** A file the author attached; it lives in the workshop's own session. */
interface Attachment {
  id: string
  name: string
}
// The assistant reads every file of the conversation on each turn, so the count is kept small.
const MAX_FILES = 6
const ACCEPT =
  "image/*,video/*,text/plain,text/markdown,text/csv,application/json,application/pdf,.md,.csv,.txt"

/** A pasted screenshot arrives as "image.png"; give it a name the author can tell apart. */
function named(file: File) {
  if (file.name && file.name !== "image.png") return file
  const stamp = new Date().toTimeString().slice(0, 8).replaceAll(":", "")
  const extension = file.type.split("/")[1]?.replace("jpeg", "jpg") || "png"
  return new File([file], `pasted-${stamp}.${extension}`, { type: file.type })
}

/** Files pasted or dropped in; only the kinds the assistant can read. */
function readable(list: FileList | null | undefined) {
  return [...(list ?? [])].filter(
    (file) =>
      /^(image|video|text)\//.test(file.type) || ["application/pdf", "application/json"].includes(file.type),
  )
}

interface Turn {
  role: "user" | "assistant"
  content: string
  files?: Attachment[]
  rules?: Rules
  sample?: FilledSample
  dropped?: boolean
  applied?: boolean
  /** Clips the assistant has watched by this turn; sent back so it keeps what it saw. */
  seen?: string[]
  /** Audio the assistant has had transcribed: "source", "sample" or an attached video's name. */
  heard?: string[]
}
type Answer = { reply: string } & Pick<Turn, "rules" | "sample" | "dropped" | "seen" | "heard">
const KEPT = 40

function stored(id: string): Turn[] {
  try {
    const turns = JSON.parse(localStorage.getItem(`workshop-chat:${id}`) ?? "[]") as Turn[]
    return Array.isArray(turns) ? turns : []
  } catch {
    return []
  }
}

/** The running conversation beside the form: it remembers what was said and can fill the step on screen. */
export function ChatPanel({
  draft,
  step,
  sampleId,
  upload,
}: {
  draft: Draft
  step: string
  sampleId?: string
  upload?: UploadAsset
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const [turns, setTurns] = useState(() => stored(draft.id))
  useSyncExternalStore(subscribe, () => presence)
  const [words, setWords] = useState("")
  // Files waiting to go with the next message; a picture keeps a local preview until it is sent.
  const [files, setFiles] = useState<(Attachment & { preview?: string })[]>([])
  const [uploading, setUploading] = useState(0)
  const [uploadFailed, setUploadFailed] = useState(false)
  const used = turns.reduce((total, turn) => total + (turn.files?.length ?? 0), 0) + files.length
  const attach = async (chosen: File[]) => {
    setUploadFailed(false)
    for (const picked of chosen.slice(0, Math.max(0, MAX_FILES - used))) {
      if (!upload) return
      const file = named(picked)
      setUploading((count) => count + 1)
      try {
        const id = await upload(file, () => {})
        const preview = file.type.startsWith("image/") ? URL.createObjectURL(file) : undefined
        setFiles((existing) => [...existing, { id, name: file.name, preview }])
      } catch {
        setUploadFailed(true)
      } finally {
        setUploading((count) => count - 1)
      }
    }
  }
  const end = useRef<HTMLDivElement>(null)
  const kind = step === "rules" ? "rules" : step === "samples" ? "sample" : null
  useEffect(() => {
    localStorage.setItem(`workshop-chat:${draft.id}`, JSON.stringify(turns.slice(-KEPT)))
    end.current?.scrollIntoView?.({ block: "end" })
  }, [draft.id, turns])
  const ask = useMutation({
    mutationFn: (said: Turn[]) =>
      http.post<Answer>(`${workshopPath(draft.id)}/chat`, {
        messages: said.slice(-KEPT).map(({ role, content, files }) => ({
          role,
          content,
          ...(files?.length ? { attachments: files.map(({ id }) => id) } : {}),
        })),
        step,
        sample_id: sampleId ?? null,
        on_screen: (kind && targets[kind]?.read()) ?? null,
        seen: [...new Set(said.flatMap((turn) => turn.seen ?? []))],
        heard: [...new Set(said.flatMap((turn) => turn.heard ?? []))],
      }),
    onSuccess: ({ reply, ...suggested }) =>
      setTurns((existing) => [...existing, { role: "assistant", content: reply, ...suggested }]),
  })
  const send = () => {
    const content = words.trim()
    if (!content || ask.isPending || uploading) return
    const sent = files.map(({ id, name }) => ({ id, name }))
    files.forEach(({ preview }) => preview && URL.revokeObjectURL(preview))
    const said: Turn[] = [...turns, { role: "user", content, ...(sent.length ? { files: sent } : {}) }]
    setTurns(said)
    setWords("")
    setFiles([])
    ask.mutate(said)
  }
  const apply = (index: number) => {
    const turn = turns[index]
    if (turn.rules && targets.rules) targets.rules.fill(turn.rules)
    else if (turn.sample && targets.sample) targets.sample.fill(turn.sample)
    else return
    setTurns((existing) => existing.map((item, at) => (at === index ? { ...item, applied: true } : item)))
  }
  return (
    <aside
      aria-label={t("chatTitle")}
      className="border-hair bg-card flex min-h-0 w-full min-w-0 flex-col overflow-hidden border-t lg:w-[22rem] lg:shrink-0 lg:border-t-0 lg:border-l"
    >
      <header className="border-hair flex items-center justify-between gap-2 border-b px-4 py-3">
        <p className="text-ink flex items-center gap-1.5 text-sm font-semibold">
          <Sparkles size={15} className="text-a700" aria-hidden="true" />
          {t("chatTitle")}
        </p>
        {!!turns.length && (
          <button type="button" className="text-n600 hover:text-ink text-xs" onClick={() => setTurns([])}>
            {t("chatClear")}
          </button>
        )}
      </header>
      <div className="scr grid min-h-0 flex-1 content-start gap-3 overflow-y-auto px-4 py-3" role="log">
        {!turns.length && <p className="text-n600 text-sm leading-relaxed">{t("chatEmpty")}</p>}
        {turns.map((turn, index) => {
          const onStep = turn.rules ? kind === "rules" : turn.sample ? kind === "sample" : false
          // On the right step the form may still refuse: a job is running, or the sample is split into segments.
          const fits = onStep && !!(turn.rules ? targets.rules : targets.sample)
          return (
            <div
              key={index}
              className={cn(
                "grid max-w-[92%] gap-2 rounded-xl px-3 py-2 text-sm leading-relaxed break-words whitespace-pre-wrap",
                turn.role === "user"
                  ? "bg-ink text-bg justify-self-end"
                  : "bg-hairsoft text-ink justify-self-start",
              )}
            >
              {turn.content}
              {!!turn.files?.length && (
                <span className="text-xs opacity-80">
                  {t("chatFiles", { names: turn.files.map(({ name }) => name).join("、") })}
                </span>
              )}
              {(turn.rules || turn.sample) && (
                <div className="border-hair grid gap-1 border-t pt-2">
                  <button
                    type="button"
                    className={`${button} border-a700 text-a700 justify-self-start`}
                    disabled={!fits}
                    onClick={() => apply(index)}
                  >
                    {t(turn.applied ? "chatApplyAgain" : turn.rules ? "chatApplyRules" : "chatApplySample")}
                  </button>
                  <span className="text-n600 text-xs">
                    {t(
                      turn.applied
                        ? "chatApplied"
                        : fits
                          ? "chatApplyHint"
                          : onStep
                            ? "chatNotEditable"
                            : turn.rules
                              ? "chatGoRules"
                              : "chatGoSamples",
                    )}
                  </span>
                </div>
              )}
              {turn.dropped && <span className="text-n600 text-xs">{t("chatDropped")}</span>}
              {!!turn.seen?.length && (
                <span className="text-n600 text-xs">
                  {t("chatSaw", { clips: turn.seen.map((clip) => t(`chatClip.${clip}`)).join("、") })}
                </span>
              )}
              {!!turn.heard?.length && (
                <span className="text-n600 text-xs">
                  {t("chatHeard", {
                    clips: turn.heard
                      .map((clip) => (clip === "source" || clip === "sample" ? t(`chatClip.${clip}`) : clip))
                      .join("、"),
                  })}
                </span>
              )}
            </div>
          )
        })}
        {ask.isPending && <Waiting text={t("chatThinking")} />}
        {ask.error && (
          <p role="alert" className="text-dangerink text-sm">
            {message(ask.error)}
          </p>
        )}
        <div ref={end} />
      </div>
      <form
        className="border-hair grid gap-2 border-t px-4 py-3"
        onDragOver={(event) => {
          if (upload && event.dataTransfer.types.includes("Files")) event.preventDefault()
        }}
        onDrop={(event) => {
          const dropped = readable(event.dataTransfer.files)
          if (!dropped.length || !upload) return
          event.preventDefault()
          void attach(dropped)
        }}
        onSubmit={(event) => {
          event.preventDefault()
          send()
        }}
      >
        <textarea
          aria-label={t("chatInput")}
          placeholder={t("chatPlaceholder")}
          className={`${field} min-h-20 resize-none`}
          value={words}
          maxLength={4000}
          onChange={(event) => setWords(event.target.value)}
          onPaste={(event) => {
            const pasted = readable(event.clipboardData?.files)
            if (!pasted.length || !upload) return
            // A copied picture comes alone; text copied alongside a picture still pastes as text.
            if (!event.clipboardData.getData("text/plain")) event.preventDefault()
            void attach(pasted)
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault()
              send()
            }
          }}
        />
        {(!!files.length || !!uploading || uploadFailed) && (
          <ul className="flex flex-wrap gap-1.5" aria-label={t("chatAttached")}>
            {files.map((file) => (
              <li
                key={file.id}
                className="bg-hairsoft text-ink flex max-w-full items-center gap-1 rounded-full py-0.5 pr-1 pl-2.5 text-xs"
              >
                {file.preview && (
                  <img src={file.preview} alt="" className="size-6 shrink-0 rounded object-cover" />
                )}
                <span className="truncate">{file.name}</span>
                <button
                  type="button"
                  className="text-n600 hover:text-ink rounded-full p-0.5"
                  aria-label={t("chatRemoveFile", { name: file.name })}
                  onClick={() => {
                    if (file.preview) URL.revokeObjectURL(file.preview)
                    setFiles((existing) => existing.filter((item) => item.id !== file.id))
                  }}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              </li>
            ))}
            {!!uploading && (
              <li role="status" className="text-n600 text-xs">
                {t("chatUploading")}
              </li>
            )}
            {uploadFailed && (
              <li role="alert" className="text-dangerink text-xs">
                {t("chatUploadFailed")}
              </li>
            )}
          </ul>
        )}
        <div className="flex items-start justify-between gap-3">
          {upload && (
            <label
              className={`${button} min-h-9 shrink-0 cursor-pointer px-2.5 ${used >= MAX_FILES ? "pointer-events-none opacity-50" : ""}`}
              title={t(used >= MAX_FILES ? "chatFilesFull" : "chatAttach")}
            >
              <Paperclip size={15} aria-hidden="true" />
              <span className="sr-only">{t("chatAttach")}</span>
              <input
                type="file"
                multiple
                accept={ACCEPT}
                className="sr-only"
                disabled={used >= MAX_FILES}
                onChange={(event) => {
                  const chosen = [...(event.target.files ?? [])]
                  event.currentTarget.value = ""
                  void attach(chosen)
                }}
              />
            </label>
          )}
          <span className="text-n600 min-w-0 flex-1 text-xs leading-relaxed">{t("chatSeesText")}</span>
          <button
            type="submit"
            className={`${primary} shrink-0 whitespace-nowrap`}
            disabled={!words.trim() || ask.isPending || !!uploading}
          >
            {t("chatSend")}
          </button>
        </div>
      </form>
    </aside>
  )
}
