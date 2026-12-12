import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { Sparkles } from "lucide-react"
import { Dialog, DialogActions, DialogBody, DialogTitle } from "@/shared/ui/Dialog"
import { button, field } from "../shared"
import { sampleImageRole, useWorkshopErrorMessage, useWorkshopText } from "./text"
import type { Action, DialogueOverride, Draft, DraftPatch, Job, SampleImageError, UploadAsset } from "./api"

export const panel = "border-hair bg-card min-w-0 rounded-xl border p-4 sm:p-5"
export const label = "text-n700 grid min-w-0 gap-1.5 text-sm font-medium"

export interface StageProps {
  draft: Draft
  busy: boolean
  /** Saves the patch; `then` is sent right after with the revision the save returned. */
  save: (patch: DraftPatch, then?: Action) => Promise<boolean>
  run: (action: Action) => void
  /** Registers what "save and continue" does on this step; it answers whether the author may move on. */
  commit: (save: Commit | null) => void
  /** Whether this step is the one on screen. */
  current: boolean
  /** A save is on its way to the server. */
  saving?: boolean
  /** The action on its way to the server, so its own button can say so. */
  running?: Action | null
}

/** Whether the action being sent is this one (and, where given, for this sample or this verdict). */
export function doing(running: Action | null | undefined, name: Action["action"], also: object = {}) {
  if (running?.action !== name) return false
  const sent = running as unknown as Record<string, unknown>
  return Object.entries(also).every(([key, value]) => sent[key] === value)
}

const spin =
  "inline-block size-3.5 shrink-0 animate-spin-arc rounded-full border-2 border-current border-t-transparent"

/** A button's label while its request is out: a spinner, and what is happening where the label alone would not say. */
export function Busy({
  on,
  text,
  children,
}: {
  on: boolean | undefined
  text?: string
  children: ReactNode
}) {
  if (!on) return <>{children}</>
  return (
    <>
      <span className={spin} aria-hidden="true" />
      {text ?? children}
    </>
  )
}

/** A wait of more than a moment: what is being waited for, and for how long so far. */
export function Waiting({ text }: { text: string }) {
  const t = useWorkshopText()
  const [seconds, setSeconds] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => setSeconds((value) => value + 1), 1000)
    return () => clearInterval(timer)
  }, [])
  return (
    <p role="status" className="text-n700 flex flex-wrap items-center gap-2 text-sm">
      <span className={`${spin} text-a700`} aria-hidden="true" />
      {text}
      <span className="text-n600 text-xs">{t("waitElapsed", { seconds })}</span>
    </p>
  )
}

export type Commit = () => Promise<boolean> | boolean

/** Keeps the footer's "save and continue" pointed at this step's latest values. */
export function useCommit(register: (save: Commit | null) => void, active: boolean, save: Commit) {
  useEffect(() => {
    if (!active) return
    register(save)
    return () => register(null)
  })
}

/** The footer's side of "save and continue": holds the step's save and reports whether it went through. */
export function useSaveAndContinue() {
  const saver = useRef<Commit | null>(null)
  const [moving, setMoving] = useState(false)
  const register = useCallback((save: Commit | null) => {
    saver.current = save
  }, [])
  const saved = useCallback(async () => {
    const save = saver.current
    setMoving(true)
    try {
      return !save || (await save())
    } finally {
      setMoving(false)
    }
  }, [])
  return { register, moving, saved }
}

/** A named part of a step: what it is for, then its fields. */
export function Block({
  title,
  hint,
  aside,
  assisted,
  fresh,
  children,
}: {
  title: string
  hint?: string
  aside?: ReactNode
  /** The model can fill this block; it carries the same mark as the assist band. */
  assisted?: boolean
  /** The model has just filled it and the author has not saved yet. */
  fresh?: boolean
  children: ReactNode
}) {
  const t = useWorkshopText()
  return (
    <section
      className={`bg-card grid min-w-0 content-start gap-3 rounded-xl border p-4 ${fresh ? "border-a700" : "border-hair"}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="grid min-w-0 gap-0.5">
          <h3 className="text-ink flex flex-wrap items-center gap-1.5 text-sm font-semibold">
            {assisted && <Sparkles size={14} className="text-a700" aria-label={t("assistCanFill")} />}
            {title}
            {fresh && (
              <span role="status" className="bg-a100 text-a700 rounded-full px-2 py-0.5 text-xs font-medium">
                {t("assistFilled")}
              </span>
            )}
          </h3>
          {hint && <p className="text-n600 text-xs">{hint}</p>}
        </div>
        {aside}
      </div>
      {children}
    </section>
  )
}

/** Two columns of blocks on a wide dialog, one on a narrow one. */
export function Columns({ left, right }: { left: ReactNode; right: ReactNode }) {
  return (
    <div className="@container min-w-0">
      <div className="grid min-w-0 items-start gap-4 @4xl:grid-cols-2">
        <div className="grid min-w-0 content-start gap-4">{left}</div>
        <div className="grid min-w-0 content-start gap-4">{right}</div>
      </div>
    </div>
  )
}

/** What this step is for, above its blocks. */
export function StageHead({ title, hint, aside }: { title: string; hint?: string; aside?: ReactNode }) {
  return (
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div className="grid min-w-0 gap-1">
        <SectionHeading>{title}</SectionHeading>
        {hint && <p className="text-n600 text-sm">{hint}</p>}
      </div>
      {aside}
    </header>
  )
}

/** A step's own action (generate, approve): strong, but second to the footer's "save and continue". */
export const action = "border-ink text-ink hover:bg-hairsoft"

export function TextField({
  name,
  value,
  onChange,
  required,
  maxLength,
  rows,
}: {
  name: string
  value: string
  onChange: (value: string) => void
  required?: boolean
  maxLength?: number
  rows?: number
}) {
  return (
    <label className={label}>
      {name}
      {rows ? (
        <textarea
          className={field}
          rows={rows}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          required={required}
          maxLength={maxLength}
        />
      ) : (
        <input
          className={field}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          required={required}
          maxLength={maxLength}
        />
      )}
    </label>
  )
}

export function SectionHeading({ children }: { children: ReactNode }) {
  return <h2 className="text-ink text-lg font-semibold tracking-tight">{children}</h2>
}

export function JobStatus({ job }: { job: Job }) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm" role="status">
      <span className="bg-hairsoft text-n700 rounded-full px-2.5 py-0.5">
        {t(`job.${job.approved ? "approved" : job.status}`)}
      </span>
      {job.error && <p className="text-dangerink break-words">{message(job.error)}</p>}
    </div>
  )
}

export function SampleImageFailure({ error }: { error: SampleImageError }) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  return (
    <p role="alert" className="text-dangerink text-sm break-words">
      {t("sampleImageFailure", { image: sampleImageRole(t, error.role), reason: message(error.reason) })}
    </p>
  )
}

export function DialogueOverrideDetails({ override }: { override: DialogueOverride }) {
  const t = useWorkshopText()
  return (
    <div className="text-n700 grid gap-1 text-sm">
      <p className="font-medium">{t("dialogueOverridden")}</p>
      <p className="break-words whitespace-pre-wrap">{override.reason}</p>
      <p className="text-n600 text-xs">
        {t("overrideBy", {
          operator: override.operator_id,
          time: new Date(override.created_at).toLocaleString(),
        })}
      </p>
    </div>
  )
}

export function ConfirmArtifactClear({
  notice,
  cancel,
  confirm,
}: {
  notice: string | null
  cancel: () => void
  confirm: () => void
}) {
  const t = useWorkshopText()
  return (
    <Dialog label={t("clearArtifactsTitle")} open={notice !== null} onClose={cancel}>
      <DialogTitle>{t("clearArtifactsTitle")}</DialogTitle>
      <DialogBody>{notice}</DialogBody>
      <DialogActions>
        <button type="button" className={button} onClick={cancel}>
          {t("keepArtifacts")}
        </button>
        <button type="button" className="bg-danger text-bg rounded-full px-4 py-2" onClick={confirm}>
          {t("confirmClearArtifacts")}
        </button>
      </DialogActions>
    </Dialog>
  )
}

export function FileUploadField({
  accept,
  name,
  value,
  onChange,
  upload,
  disabled,
  hideLabel,
  onFile,
}: {
  accept: string
  name: string
  value?: string | null
  onChange: (id: string) => void
  upload: UploadAsset
  disabled: boolean
  /** The caller already shows the name next to the field. */
  hideLabel?: boolean
  onFile?: (file: File) => void
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const latest = useRef(0)
  const [progress, setProgress] = useState<number>()
  const [failure, setFailure] = useState<unknown>()
  const [uploaded, setUploaded] = useState<{ id: string; name: string }>()
  const change = async (file: File) => {
    const run = ++latest.current
    setProgress(0)
    setFailure(undefined)
    try {
      const id = await upload(file, (value) => {
        if (latest.current === run) setProgress(value)
      })
      if (latest.current === run) {
        setUploaded({ id, name: file.name })
        onChange(id)
      }
    } catch (error) {
      if (latest.current === run) setFailure(error)
    } finally {
      if (latest.current === run) setProgress(undefined)
    }
  }
  return (
    <div className="grid gap-1.5">
      <label className={label}>
        {!hideLabel && name}
        <span className="flex flex-wrap items-center gap-3">
          <span
            className={`${button} focus-within:ring-ink cursor-pointer focus-within:ring-2 ${disabled || progress !== undefined ? "opacity-50" : ""}`}
          >
            {t(value ? "replaceFile" : "chooseFile")}
            <input
              type="file"
              aria-label={name}
              accept={accept}
              disabled={disabled || progress !== undefined}
              className="sr-only"
              onChange={(event) => {
                const file = event.target.files?.[0]
                event.currentTarget.value = ""
                if (file) {
                  onFile?.(file)
                  void change(file)
                }
              }}
            />
          </span>
          {progress !== undefined ? (
            <span role="status" className="text-n700 text-sm">
              {t("uploadProgress", { percent: Math.round(progress * 100) })}
            </span>
          ) : (
            <span className={value ? "text-ink text-sm" : "text-n600 text-sm"}>
              {value
                ? uploaded?.id === value
                  ? t("assetUploadedNamed", { name: uploaded.name })
                  : t("assetSelected")
                : t("noFileYet")}
            </span>
          )}
        </span>
      </label>
      {!!failure && (
        <p role="alert" className="text-dangerink text-sm">
          {message(failure)}
        </p>
      )}
    </div>
  )
}
