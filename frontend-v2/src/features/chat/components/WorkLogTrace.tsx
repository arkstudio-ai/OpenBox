// Keep the narration in reading order. Video turns can fold it above their
// results, and inspection media is browsed separately from the transcript.
import { lazy, Suspense, useState } from "react"
import { Monitor } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/shared/lib/cn"
import type { WorkEvent, WorkNarration } from "../lib/content-view"
import { isGalleryMedia } from "../lib/media"
import { AttachmentGallery } from "./AttachmentGallery"
import { ArtifactBrowser } from "./ArtifactBrowser"

const Markdown = lazy(() => import("./Markdown"))
interface Props {
  events: WorkEvent[]
  streaming: boolean
  compact?: boolean
}

export function WorkLogTrace({ events, streaming, compact = false }: Props) {
  const { t } = useTranslation("chat")
  const [open, setOpen] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const displayed = events.filter((event): event is WorkNarration => event.kind === "narration")
  const captures = events.flatMap((event) => {
    if (event.kind !== "artifact") return []
    const parts = event.parts.filter(isGalleryMedia)
    return parts.length ? [{ ...event, parts }] : []
  })
  const count = captures.reduce((total, group) => total + group.parts.length, 0)

  if (displayed.length === 0 && count === 0 && !open && !compact) return null

  const title = streaming ? t("trace.work.titleActive") : t("trace.work.titleDone")

  return (
    <section aria-label={title} className="mb-3">
      <div className={cn("mb-1 flex flex-wrap items-center justify-between gap-x-2", compact && "min-h-9")}>
        {compact && displayed.length > 0 ? (
          <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}
            className="text-n600 hover:text-ink min-h-9 text-xs font-medium">
            {title} <span aria-hidden>{expanded ? "⌃" : "⌄"}</span>
          </button>
        ) : (
          <span className={cn("text-xs font-medium", streaming ? "text-shimmer" : "text-n600")}>{title}</span>
        )}
        {count > 0 || open ? (
          <button type="button" aria-haspopup="dialog" onClick={() => setOpen(true)}
            className="text-n600 hover:bg-hairsoft hover:text-ink flex min-h-9 items-center gap-1.5 rounded-lg px-2 text-xs">
            <Monitor aria-hidden className="size-3.5" />
            {t("trace.work.captures")} · {t("trace.work.captureCount", { count })}
          </button>
        ) : null}
      </div>
      {!compact || expanded ? <ol className="space-y-2">
        {displayed.map((event, index) => (
          <li key={event.id} className="grid grid-cols-[0.875rem_minmax(0,1fr)] gap-x-2 text-xs leading-5">
            <div className="relative flex justify-center">
              {index > 0 && <span className="bg-hair absolute -top-2 bottom-1/2 w-px" />}
              {index < displayed.length - 1 && <span className="bg-hair absolute top-1/2 -bottom-2 w-px" />}
              <span className="bg-n500 ring-bg relative z-10 mt-[0.45rem] size-1.5 rounded-full ring-4" />
            </div>
            <div className="text-n700 min-w-0 pb-1">
              <Suspense fallback={<span className="whitespace-pre-wrap">{event.text}</span>}>
                <Markdown text={event.text} streaming={streaming} variant="thinking" />
              </Suspense>
            </div>
          </li>
        ))}
      </ol> : null}
      {open ? (
        <ArtifactBrowser groups={captures} grid title={t("trace.work.captures")} onClose={() => setOpen(false)}
          description={t("trace.work.captureCount", { count })}
          renderGroup={(group) => (
            <div className="space-y-1">
              <p className="text-n700 text-xs [overflow-wrap:anywhere]">
                {group.label || group.sourceTool?.title || t("trace.work.checkpoint")}
              </p>
              <AttachmentGallery parts={group.parts} compact />
            </div>
          )} />
      ) : null}
    </section>
  )
}
