import { useRef, useState, type ReactNode } from "react"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { field } from "../shared"
import { useWorkshopText } from "./text"
import type { Action, Draft, DraftPatch, Job, UploadAsset } from "./api"

export const panel = "border-hair bg-card min-w-0 rounded-xl border p-4 sm:p-5"
export const label = "text-n700 grid min-w-0 gap-1.5 text-sm font-medium"

export interface StageProps {
  draft: Draft
  busy: boolean
  save: (patch: DraftPatch) => Promise<boolean>
  run: (action: Action) => void
}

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
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm" role="status">
      <span className="bg-hairsoft text-n700 rounded-full px-2.5 py-0.5">
        {t(`job.${job.approved ? "approved" : job.status}`)}
      </span>
      {job.error && <p className="text-dangerink break-words">{job.error}</p>}
    </div>
  )
}

export function FileUploadField({
  accept,
  name,
  value,
  onChange,
  upload,
  disabled,
}: {
  accept: string
  name: string
  value?: string | null
  onChange: (id: string) => void
  upload: UploadAsset
  disabled: boolean
}) {
  const t = useWorkshopText()
  const message = useApiErrorMessage()
  const latest = useRef(0)
  const [progress, setProgress] = useState<number>()
  const [failure, setFailure] = useState<unknown>()
  const change = async (file: File) => {
    const run = ++latest.current
    setProgress(0)
    setFailure(undefined)
    try {
      const id = await upload(file, (value) => {
        if (latest.current === run) setProgress(value)
      })
      if (latest.current === run) onChange(id)
    } catch (error) {
      if (latest.current === run) setFailure(error)
    } finally {
      if (latest.current === run) setProgress(undefined)
    }
  }
  return (
    <div className="grid gap-1.5">
      <label className={label}>
        {name}
        <input
          type="file"
          accept={accept}
          disabled={disabled || progress !== undefined}
          className={field}
          onChange={(event) => {
            const file = event.target.files?.[0]
            event.currentTarget.value = ""
            if (file) void change(file)
          }}
        />
      </label>
      {progress !== undefined && (
        <span role="status" className="text-n700 text-xs">
          {t("uploadProgress", { percent: Math.round(progress * 100) })}
        </span>
      )}
      {value && <p className="text-n600 text-xs">{t("assetSelected")}</p>}
      {!!failure && (
        <p role="alert" className="text-dangerink text-sm">
          {message(failure)}
        </p>
      )}
    </div>
  )
}
