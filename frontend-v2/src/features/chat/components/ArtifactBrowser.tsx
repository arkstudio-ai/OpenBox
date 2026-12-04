import { useRef, useState, type ReactNode } from "react"
import { ChevronLeft, ChevronRight } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Sheet } from "@/shared/ui/Sheet"
import { cn } from "@/shared/lib/cn"
import type { ArtifactGroup } from "../lib/content-view"

const PAGE_SIZE = 8
const filters = ["all", "videos", "images", "files"] as const
type Filter = (typeof filters)[number]

export function ArtifactBrowser({
  groups, title, description, onClose, renderGroup, searchable = false, grid = searchable,
}: {
  groups: ArtifactGroup[]
  title: string
  description?: string
  onClose: () => void
  renderGroup: (group: ArtifactGroup) => ReactNode
  searchable?: boolean
  grid?: boolean
}) {
  const { t } = useTranslation("chat")
  const [filter, setFilter] = useState<Filter>("all")
  const [query, setQuery] = useState("")
  const [requestedPage, setPage] = useState(0)
  const top = useRef<HTMLDivElement>(null)
  let segmentNumber = 0
  const items = groups.flatMap((group) => {
    if (group.artifactKind === "video_segment") segmentNumber++
    const ordinal = group.ordinal ?? (group.artifactKind === "video_segment" ? segmentNumber : null)
    return group.parts.map((part) => ({ ...group, ordinal, parts: [part], part }))
  })
  const term = query.toLowerCase().trim()
  const ordinalQuery = /^(?:第\s*)?(\d+)\s*(?:段)?$/.exec(term)
  const matches = items.filter(({ part, label, ordinal }) => {
    const mime = part.mime_type ?? ""
    const kind = mime.startsWith("video/") ? "videos" : mime.startsWith("image/") ? "images" : "files"
    return (filter === "all" || filter === kind) && (
      !term || (ordinalQuery && ordinal === Number(ordinalQuery[1])) ||
      part.path.split("/").at(-1)?.toLowerCase().includes(term) || label?.toLowerCase().includes(term)
    )
  })
  const lastPage = Math.max(0, Math.ceil(matches.length / PAGE_SIZE) - 1)
  const page = Math.min(requestedPage, lastPage)
  const start = page * PAGE_SIZE
  function changePage(next: number) {
    setPage(next)
    top.current?.scrollIntoView?.({ block: "start" })
  }
  return (
    <Sheet open title={title} description={description} onClose={onClose} closeLabel={t("gallery.close")} footer={
      lastPage > 0 ? (
        <div className="text-n700 flex items-center justify-between gap-2 text-xs">
          <button type="button" disabled={!page} onClick={() => changePage(page - 1)}
            className="hover:bg-hairsoft flex min-h-9 items-center gap-1 rounded-lg px-2 disabled:opacity-40">
            <ChevronLeft aria-hidden className="size-4 rtl:rotate-180" />{t("artifacts.previousPage")}
          </button>
          <span aria-live="polite">{start + 1}–{Math.min(start + PAGE_SIZE, matches.length)} / {matches.length}</span>
          <button type="button" disabled={page === lastPage} onClick={() => changePage(page + 1)}
            className="hover:bg-hairsoft flex min-h-9 items-center gap-1 rounded-lg px-2 disabled:opacity-40">
            {t("artifacts.nextPage")}<ChevronRight aria-hidden className="size-4 rtl:rotate-180" />
          </button>
        </div>
      ) : undefined
    }>
      <div ref={top}>
        {searchable ? (
          <div className="bg-card sticky top-0 z-10 mb-3 space-y-2 py-2">
            <div className="flex flex-wrap gap-1.5">
              {filters.map((kind) => (
                <button key={kind} type="button" aria-pressed={filter === kind}
                  onClick={() => { setFilter(kind); changePage(0) }}
                  className={cn("border-hair min-h-9 rounded-full border px-3 text-xs",
                    filter === kind ? "bg-a100 text-a700" : "text-n700 hover:bg-hairsoft")}>
                  {t(`artifacts.filters.${kind}`)}
                </button>
              ))}
            </div>
            <input type="search" aria-label={t("artifacts.searchMaterials")}
              placeholder={t("artifacts.searchMaterials")} value={query}
              className="bg-bg border-hair text-ink placeholder:text-n500 w-full rounded-lg border px-3 py-2 text-sm"
              onChange={(event) => { setQuery(event.target.value); changePage(0) }} />
          </div>
        ) : null}
        <div className={grid ? "grid grid-cols-2 items-start gap-2" : "space-y-2"}>
          {matches.slice(start, start + PAGE_SIZE).map((item) => (
            <div key={`${item.id}:${item.part.id}`}>{renderGroup(item)}</div>
          ))}
          {!matches.length ? <p className="text-n600 py-4 text-sm">{t("artifacts.noMatches")}</p> : null}
        </div>
      </div>
    </Sheet>
  )
}
