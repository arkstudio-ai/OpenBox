// Preview one semantic resource group. Computer-use evidence is handled by
// WorkLogTrace; this gallery therefore preserves producer order instead of
// reversing a whole turn's unrelated media into a contact sheet.
import { useCallback, useEffect, useRef, useState } from "react"
import { createPortal } from "react-dom"
import { ChevronDown, Download, Play, X } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/shared/lib/cn"
import { http } from "@/shared/api/http"
import { formatBytes } from "@/shared/lib/format"
import { keepFocusInside, pushOverlay } from "@/shared/ui/overlay-stack"
import type { FilePart } from "@/shared/types/api"
import { isGeneratedMedia, isVideoPart } from "../lib/media"
import { useAssetUrl } from "../api/assets"
import { AiGeneratedLabel, AiWatermark } from "./AiDisclosure"

const VISIBLE_BY_DEFAULT = 6

function baseName(path: string): string {
  return path.split("/").pop() ?? path
}

function Thumb({ part, generated, coverVideo, onOpen }: {
  part: FilePart
  generated: boolean
  coverVideo: boolean
  onOpen: () => void
}) {
  const { t } = useTranslation("chat")
  const { data } = useAssetUrl(part.asset_id)
  const [broken, setBroken] = useState(false)
  const name = baseName(part.path)

  return (
    <button
      type="button"
      onClick={onOpen}
      title={name}
      aria-label={t("gallery.open", { name })}
      className="border-hair hover:border-n400 group/thumb relative aspect-video overflow-hidden rounded-lg border transition-colors"
    >
      {data?.url && !broken ? (
        isVideoPart(part) ? (
          <>
            <video
              src={`${data.url}#t=0.001`}
              preload="metadata"
              muted
              playsInline
              onError={() => setBroken(true)}
              className={cn("bg-n900 size-full", coverVideo ? "object-cover" : "object-contain")}
            />
            <span className="bg-bg/90 text-ink absolute inset-0 m-auto flex size-8 items-center justify-center rounded-full">
              <Play size={16} strokeWidth={2.2} className="translate-x-px" />
            </span>
          </>
        ) : (
          <img
            src={data.url}
            alt={name}
            loading="lazy"
            onError={() => setBroken(true)}
            className="size-full object-cover"
          />
        )
      ) : (
        <span className="bg-n200/50 text-n600 text-2xs flex size-full items-center justify-center">
          {broken ? t("gallery.failed") : ""}
        </span>
      )}
      {data?.url && !broken && generated && <AiWatermark />}
    </button>
  )
}

function Lightbox({ part, generated, onClose }: { part: FilePart; generated: boolean; onClose: () => void }) {
  const { t } = useTranslation("chat")
  const { data } = useAssetUrl(part.asset_id)
  const name = baseName(part.path)
  const dialog = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const release = pushOverlay()
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    dialog.current?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (!release.isTop()) return
      if (e.key === "Escape") onClose()
      else if (e.key === "Tab" && dialog.current) keepFocusInside(e, dialog.current)
    }
    window.addEventListener("keydown", onKey)
    return () => {
      window.removeEventListener("keydown", onKey)
      release()
      if (opener?.isConnected) opener.focus()
    }
  }, [onClose])

  const download = async () => {
    if (!part.asset_id) return
    // A fresh URL with content-disposition, so the browser saves rather than
    // navigates — the preview URL renders inline.
    const { url } = await http.get<{ url: string }>(`/api/assets/${part.asset_id}/url?download=true`)
    window.open(url, "_blank", "noopener")
  }

  return createPortal(
    <div
      className="bg-n900/70 fixed inset-0 z-50 flex flex-col items-center justify-center gap-3 p-6"
      onClick={onClose}
      role="presentation"
    >
      <div
        ref={dialog}
        tabIndex={-1}
        className="flex max-h-full min-h-0 max-w-full flex-col gap-2.5 outline-none"
        role="dialog"
        aria-modal="true"
        aria-label={name}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="text-bg flex flex-none items-center gap-3">
          <span className="min-w-0 flex-1 truncate font-mono text-sm">{name}</span>
          {generated && <AiGeneratedLabel className="text-bg/80 shrink-0" />}
          {part.size ? <span className="text-2xs flex-none opacity-70">{formatBytes(part.size)}</span> : null}
          <button
            type="button"
            onClick={download}
            disabled={!part.asset_id}
            title={t("gallery.download")}
            aria-label={t("gallery.download")}
            className="hover:bg-bg/20 flex size-8 flex-none items-center justify-center rounded-full disabled:opacity-40"
          >
            <Download size={16} strokeWidth={2.2} />
          </button>
          <button
            type="button"
            onClick={onClose}
            title={t("gallery.close")}
            aria-label={t("gallery.close")}
            className="hover:bg-bg/20 flex size-8 flex-none items-center justify-center rounded-full"
          >
            <X size={16} strokeWidth={2.2} />
          </button>
        </div>
        {data?.url && (
          <div className="relative flex min-h-0 max-w-full items-center justify-center overflow-hidden rounded-xl">
            {isVideoPart(part) ? (
              <video
                src={data.url}
                controls
                autoPlay
                playsInline
                className="max-h-[80dvh] min-h-0 max-w-full object-contain"
              />
            ) : (
              <img src={data.url} alt={name} className="max-h-[80dvh] min-h-0 max-w-full object-contain" />
            )}
            {generated && <AiWatermark className={isVideoPart(part) ? "bottom-14" : undefined} />}
          </div>
        )}
      </div>
    </div>,
    document.body,
  )
}

interface Props {
  parts: FilePart[]
  className?: string
  /** Verified origin from the content projection; never inferred from a filename or layout. */
  artifactKind?: string
  /** Full-width treatment for a final deliverable. */
  hero?: boolean
  /** Small checkpoint/group treatment inside another card. */
  compact?: boolean
  /** Fill a grid preview while keeping the viewer at the original aspect ratio. */
  coverVideo?: boolean
}

export function AttachmentGallery({
  parts, className, artifactKind, hero = false, compact = false, coverVideo = false,
}: Props) {
  const { t } = useTranslation("chat")
  const [expanded, setExpanded] = useState(false)
  const [openIndex, setOpenIndex] = useState<number | null>(null)
  const close = useCallback(() => setOpenIndex(null), [])

  if (parts.length === 0) return null
  const ordered = parts
  const visibleLimit = compact ? 3 : VISIBLE_BY_DEFAULT
  const shown = expanded ? ordered : ordered.slice(0, visibleLimit)
  const hidden = ordered.length - shown.length
  // One or two images are the subject, not a contact sheet — don't shrink
  // them into a third of the column just to keep the grid uniform.
  const columns =
    hero || parts.length === 1 ? "grid-cols-1" : parts.length === 2 ? "grid-cols-2" : "grid-cols-3"

  return (
    <div
      className={cn(
        "flex flex-col gap-1.5",
        hero || compact ? "w-full max-w-full" : parts.length === 1 ? "max-w-90" : "max-w-165",
        className,
      )}
    >
      <div className={cn("grid gap-1.5", columns)}>
        {shown.map((part, i) => (
          <Thumb
            key={part.id}
            part={part}
            generated={isGeneratedMedia(part, artifactKind)}
            coverVideo={coverVideo}
            onOpen={() => setOpenIndex(i)}
          />
        ))}
      </div>
      {(hidden > 0 || expanded) && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="text-n600 hover:text-ink inline-flex items-center gap-1 self-start text-xs transition-colors"
        >
          <ChevronDown
            className={cn("size-3.5 transition-transform", expanded && "rotate-180")}
            strokeWidth={2}
          />
          {expanded ? t("gallery.less") : t("gallery.more", { count: hidden })}
        </button>
      )}
      {openIndex !== null && ordered[openIndex] && (
        <Lightbox
          part={ordered[openIndex]}
          generated={isGeneratedMedia(ordered[openIndex], artifactKind)}
          onClose={close}
        />
      )}
    </div>
  )
}
