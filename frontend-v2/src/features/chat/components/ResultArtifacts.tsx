import { useContext, useId, useState, type ReactNode } from "react"
import {
  ChevronDown,
  CheckCircle2,
  ChevronRight,
  CircleAlert,
  FileArchive,
  Film,
  ImageIcon,
  Layers,
  MonitorCheck,
} from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/shared/lib/cn"
import type { ArtifactGroup } from "../lib/content-view"
import { MediaTemplateComposer } from "../lib/media-template-composer"
import type { VideoProductionResult } from "../lib/production-results"
import { isFinalVideoArtifact } from "../lib/video-delivery"
import { isAudioPart, isGalleryMedia, isVideoPart } from "../lib/media"
import { AudioPreview } from "./AudioPreview"
import { ArtifactBrowser } from "./ArtifactBrowser"
import { AttachmentGallery } from "./AttachmentGallery"
import { FileChip } from "./PatchChip"

function metadataString(group: ArtifactGroup, key: string): string | null {
  const value = group.metadata[key]
  return typeof value === "string" && value.trim() ? value.trim() : null
}

function metadataNumber(group: ArtifactGroup, key: string): number | null {
  const value = group.metadata[key]
  return typeof value === "number" && Number.isFinite(value) ? value : null
}

function GroupTitle({ group }: { group: ArtifactGroup }) {
  const { t } = useTranslation("chat")
  if (group.artifactKind === "video_final") return <>{group.label || t("artifacts.finalVideo")}</>
  if (group.artifactKind === "video_segment") {
    const number = group.ordinal
    return <>{number ? t("artifacts.segment", { number }) : t("artifacts.videoSegment")}</>
  }
  if (group.artifactKind === "generated_image") {
    return <>{t("artifacts.generatedImages", { count: group.parts.length })}</>
  }
  return <>{group.label || t("artifacts.result")}</>
}

function ProjectSource({ group }: { group: ArtifactGroup }) {
  const { t } = useTranslation("chat")
  const source = group.metadata.assistant_source
  if (!source || typeof source !== "object" || Array.isArray(source)) return null
  const fields = source as Record<string, unknown>
  if (typeof fields.session_id !== "string" || typeof fields.title !== "string") return null
  const project = typeof fields.project_name === "string" ? fields.project_name : ""
  return (
    <a
      className="text-n600 hover:text-ink mb-2 block text-xs [overflow-wrap:anywhere] underline underline-offset-2"
      href={`/app/s/${encodeURIComponent(fields.session_id)}`}
    >
      {t("artifacts.source")} {project ? `${project} · ` : ""}
      {fields.title}
    </a>
  )
}

function QaBadge({ group }: { group: ArtifactGroup }) {
  const { t } = useTranslation("chat")
  const verdict = metadataString(group, "stt_verdict")
  const similarity = metadataNumber(group, "stt_similarity")
  if (!verdict) return null
  const ok = verdict === "ok"
  return (
    <span
      className={cn(
        "text-2xs inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-medium",
        ok ? "bg-s100 text-s700" : "bg-dangersoft text-dangerink",
      )}
    >
      {ok ? <CheckCircle2 className="size-3" /> : <CircleAlert className="size-3" />}
      {ok ? t("artifacts.sttOk") : t("artifacts.sttReview")}
      {similarity != null ? ` · ${Math.round(similarity * 100)}%` : ""}
    </span>
  )
}

function ArtifactCard({
  group,
  hero = false,
  tile = false,
  segmentNumber,
}: {
  group: ArtifactGroup
  hero?: boolean
  tile?: boolean
  segmentNumber?: number
}) {
  const { t } = useTranslation("chat")
  const { t: templateText } = useTranslation("skills")
  const makeTemplate = useContext(MediaTemplateComposer)
  const media = group.parts.filter(isGalleryMedia)
  const reusable = group.artifactKind === "video_final" || group.artifactKind === "generated_image"
  const audio = group.parts.filter((part) => isAudioPart(part) && Boolean(part.asset_id))
  const files = group.parts.filter(
    (part) => !isGalleryMedia(part) && !(isAudioPart(part) && Boolean(part.asset_id)),
  )
  const transcript = metadataString(group, "transcript")
  const hasNotes = Boolean(group.caption || transcript || metadataString(group, "stt_verdict"))
  const makeTemplateLabel = templateText("mediaTemplates.make")
  const notes = <>
    {group.caption ? (
      <div className="text-n700 mb-2 text-sm leading-6 [overflow-wrap:anywhere]">
        {group.artifactKind === "generated_image" ? (
          <span className="text-n600 me-1.5 text-xs">{t("artifacts.prompt")}</span>
        ) : null}
        {group.caption}
      </div>
    ) : null}
    {transcript && transcript !== group.caption ? (
      <details className="mb-2">
        <summary className="text-n600 hover:text-ink cursor-pointer text-xs">
          {t("artifacts.transcript")}
        </summary>
        <p className="text-n700 mt-1 text-xs leading-5 [overflow-wrap:anywhere]">{transcript}</p>
      </details>
    ) : null}
  </>
  return (
    <section className={cn("border-hair bg-card/45 min-w-0 rounded-xl border", hero ? "p-4" : tile ? "p-2" : "p-3")}>
      <div className="mb-2 flex min-w-0 items-center gap-2">
        <span className="bg-n200 flex size-7 shrink-0 items-center justify-center rounded-full">
          {group.artifactKind === "generated_image" ? (
            <ImageIcon className="text-n700 size-3.5" />
          ) : group.artifactKind === "shared_file" ? (
            <FileArchive className="text-n700 size-3.5" />
          ) : (
            <Film className="text-n700 size-3.5" />
          )}
        </span>
        <h3 className="text-ink min-w-0 flex-1 truncate text-sm font-medium">
          {segmentNumber != null ? <span>{t("artifacts.segment", { number: group.ordinal ?? segmentNumber })}</span> : <GroupTitle group={group} />}
        </h3>
        {group.revision && group.revision > 1 ? (
          <span className="text-n600 bg-n200 text-2xs rounded-full px-2 py-0.5">
            {t("artifacts.revision", { number: group.revision })}
          </span>
        ) : null}
        {!tile && <QaBadge group={group} />}
      </div>
      <ProjectSource group={group} />
      {!tile && notes}
      <AttachmentGallery
        parts={media}
        artifactKind={group.artifactKind}
        hero={hero || group.artifactKind === "video_final"}
        compact={!hero}
      />
      {tile && hasNotes ? (
        <details className="mt-1.5 space-y-1">
          <summary className="text-n600 hover:text-ink cursor-pointer text-xs">{t("artifacts.materialDetails")}</summary>
          <QaBadge group={group} />{notes}
        </details>
      ) : null}
      {reusable && makeTemplate && media.filter((part) => part.asset_id).map((part) => (
        <button type="button" key={part.id} className="text-a700 mt-2 me-3 text-xs underline underline-offset-2"
          onClick={() => makeTemplate(part.asset_id!)}>
          {makeTemplateLabel}{media.length > 1 ? ` · ${part.path.split('/').pop() || part.asset_id}` : ""}
        </button>
      ))}
      {audio.length > 0 ? (
        <div className="space-y-2">
          {audio.map((part) => (
            <AudioPreview key={part.id} part={part} />
          ))}
        </div>
      ) : null}
      {files.length > 0 ? (
        <div className="mt-2 flex flex-wrap gap-2">
          {files.map((part) => (
            <FileChip key={part.id} part={part} />
          ))}
        </div>
      ) : null}
    </section>
  )
}

function VerificationCard({ group }: { group: ArtifactGroup }) {
  const { t } = useTranslation("chat")
  return (
    <section className="border-hair bg-card/35 mt-3 rounded-xl border p-3">
      <div className="text-n700 mb-2 flex items-center gap-2 text-xs font-medium">
        <MonitorCheck className="size-4" />
        {t("artifacts.verification")}
      </div>
      <AttachmentGallery parts={group.parts.filter(isGalleryMedia)} hero />
    </section>
  )
}

function ResultCollection({
  groups, count, production = false, renderGroup = (group) => <ArtifactCard group={group} tile />,
}: {
  groups: ArtifactGroup[]
  count: number
  production?: boolean
  renderGroup?: (group: ArtifactGroup) => ReactNode
}) {
  const { t } = useTranslation("chat")
  const [open, setOpen] = useState(false)
  const title = t(production ? "artifacts.productionResults" : "artifacts.turnResults")
  const previews = groups.flatMap((group) =>
    group.parts.filter(isGalleryMedia).map((part) => ({ group, part })),
  ).slice(0, 5)
  const columns = [
    "", "max-w-72 grid-cols-1", "grid-cols-2", "grid-cols-3",
    "grid-cols-2 @min-[26rem]:grid-cols-4",
    "grid-cols-6 @min-[32rem]:grid-cols-5",
  ][previews.length]
  return (
    <section aria-label={title} className="@container border-hair bg-card/45 min-w-0 rounded-xl border p-3">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-2">
        <h3 className="text-ink flex items-center gap-2 text-sm font-medium">
          <Layers aria-hidden className="text-n600 size-4" />{title}
          <span className="text-n600 text-xs font-normal">
            {t(production ? "artifacts.productionCount" : "artifacts.materialCount", { count })}
          </span>
        </h3>
        <button type="button" aria-haspopup="dialog" onClick={() => setOpen(true)}
          className="text-n700 hover:bg-hairsoft flex min-h-9 items-center gap-1 rounded-lg px-2 text-xs">
          {t("artifacts.viewResults")}<ChevronRight aria-hidden className="size-4 rtl:rotate-180" />
        </button>
      </div>
      {previews.length ? (
        <div className={cn("mt-2 grid gap-2", columns)}>
          {previews.map(({ group, part }, index) => (
            <AttachmentGallery key={`${group.id}:${part.id}`} parts={[part]} artifactKind={group.artifactKind}
              compact coverVideo={production}
              className={cn("min-w-0", previews.length === 5 && (
                index < 3 ? "col-span-2 @min-[32rem]:col-span-1" : "col-span-3 @min-[32rem]:col-span-1"
              ))} />
          ))}
        </div>
      ) : null}
      {open ? (
        <ArtifactBrowser title={title} groups={groups} searchable grid={!production} onClose={() => setOpen(false)}
          renderGroup={renderGroup} />
      ) : null}
    </section>
  )
}

function productionPreview(production: VideoProductionResult) {
  const group = production.finals.filter(isFinalVideoArtifact).at(-1)
  const video = group?.parts.find((part) => isVideoPart(part) && part.asset_id)
  return group && video ? { group, video } : null
}

function ProductionCard({ production, title }: { production: VideoProductionResult; title: string }) {
  const { t } = useTranslation("chat")
  const [panel, setPanel] = useState<"materials" | "delivery" | null>(null)
  const preview = productionPreview(production)
  const count = production.materials.reduce((total, group) => total + group.parts.length, 0)
  return (
    <article aria-label={title} className="border-hair bg-card/45 overflow-hidden rounded-xl border">
      <div className="flex min-w-0 items-center gap-3 p-2.5">
        <div className="w-24 shrink-0 sm:w-36">
          {preview ? (
            <AttachmentGallery key={preview.video.id} parts={[preview.video]} artifactKind={preview.group.artifactKind} compact />
          ) : (
            <div className="border-hair bg-n200/50 text-n600 flex aspect-video items-center justify-center rounded-lg border">
              <Film aria-hidden className="size-5" />
            </div>
          )}
        </div>
        <div className="min-w-0 flex-1">
          <h3 className="text-ink truncate text-sm font-medium">{title}</h3>
          <p className={cn("mt-0.5 truncate text-xs", production.status === "delivered" ? "text-n700 font-medium"
            : production.status === "failed" ? "text-dangerink" : "text-n600")} role="status">
            {t(`artifacts.productionStatus.${production.status}`)}
          </p>
          <button type="button" disabled={!preview} aria-haspopup="dialog" onClick={() => setPanel("delivery")}
            className={cn("text-a700 mt-0.5 min-h-6 text-xs underline underline-offset-2", !preview && "invisible")}>
            {t("artifacts.deliveryDetails")}
          </button>
        </div>
      </div>
      <button type="button" disabled={!count} aria-haspopup="dialog" onClick={() => setPanel("materials")}
        className="border-hair bg-bg/50 text-n700 enabled:hover:bg-hairsoft flex min-h-10 w-full items-center gap-2 border-t px-3 text-start text-xs disabled:opacity-60">
        <Layers aria-hidden className="size-4 shrink-0" />
        <span className="flex-1">{t("artifacts.turnMaterials")}</span>
        <span>{t("artifacts.materialCount", { count })}</span>
        <ChevronRight aria-hidden className="size-4 shrink-0 rtl:rotate-180" />
      </button>
      {panel === "materials" ? (
        <ArtifactBrowser title={t("artifacts.turnMaterials")} description={title}
          groups={production.materials} searchable onClose={() => setPanel(null)}
          renderGroup={(group) => <ArtifactCard group={group} tile />} />
      ) : panel === "delivery" ? (
        <ArtifactBrowser title={t("artifacts.deliveryDetails")} description={title}
          groups={production.finals} onClose={() => setPanel(null)}
          renderGroup={(group) => <ArtifactCard group={group} hero />} />
      ) : null}
    </article>
  )
}

export function ProductionResults({ productions }: { productions: VideoProductionResult[] }) {
  const { t } = useTranslation("chat")
  if (!productions.length) return null
  const titles = productions.map((production, index) =>
    production.title || t("artifacts.productionNumber", { number: index + 1 }),
  )
  const delivered = productions.flatMap((production, index) => {
    const preview = production.status === "delivered" ? productionPreview(production) : null
    return preview ? [{
      ...preview.group, id: production.id, label: titles[index], parts: [preview.video],
    }] : []
  })
  if (delivered.length > 1 && delivered.length === productions.length) {
    const byId = new Map(productions.map((production, index) => [production.id, { production, title: titles[index] }]))
    return (
      <div className="mb-3">
        <ResultCollection groups={delivered} count={delivered.length} production
          renderGroup={(group) => <ProductionCard {...byId.get(group.id)!} />} />
      </div>
    )
  }
  return (
    <section aria-label={t("artifacts.productionResults")} className="mb-3 space-y-2">
      <div className="text-ink flex items-center justify-between gap-2 text-xs font-medium">
        <h2>{t("artifacts.productionResults")}</h2>
        <span className="text-n600">{t("artifacts.productionCount", { count: productions.length })}</span>
      </div>
      {productions.map((production, index) => (
        <ProductionCard key={production.id} production={production} title={titles[index]} />
      ))}
    </section>
  )
}

function SegmentCollection({ groups, collapsible }: { groups: ArtifactGroup[]; collapsible: boolean }) {
  const { t } = useTranslation("chat")
  const [expanded, setExpanded] = useState(false)
  const panelId = useId()
  const open = !collapsible || expanded
  const title = t("artifacts.segmentCollection", { count: groups.length })
  return (
    <section className="min-w-0">
      {collapsible ? (
        <button
          type="button"
          aria-expanded={open}
          aria-controls={panelId}
          onClick={() => setExpanded((value) => !value)}
          className="text-n600 hover:text-ink focus-visible:ring-n400 flex min-h-11 w-full items-center gap-2 rounded-lg text-start text-xs font-medium focus-visible:ring-2"
        >
          <ChevronDown
            aria-hidden
            className={cn("size-4 shrink-0 transition-transform", !open && "-rotate-90")}
          />
          <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{title}</span>
          <span className="shrink-0">{t(open ? "toolDetail.collapse" : "toolDetail.expand")}</span>
        </button>
      ) : (
        <div className="text-n600 mb-2 text-xs font-medium">{title}</div>
      )}
      <div id={panelId} hidden={!open}>
        {open ? (
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {groups.map((group, index) => (
              <ArtifactCard key={group.id} group={group} segmentNumber={index + 1} />
            ))}
          </div>
        ) : null}
      </div>
    </section>
  )
}

export function ResultArtifacts({
  groups,
  verification,
}: {
  groups: ArtifactGroup[]
  verification: ArtifactGroup | null
}) {
  // Only an attached, displayable final video folds its materials. Final prose,
  // another kind of deliverable, and a pending/failed render are not a final video.
  const finalVideoAssets = groups
    .filter(isFinalVideoArtifact)
    .flatMap((group) =>
      group.parts.filter((part) => isGalleryMedia(part) && isVideoPart(part)).map((part) => part.asset_id!),
    )
    .sort()
  const finalIds = new Set(finalVideoAssets)
  const segments = groups.filter((group) => group.artifactKind === "video_segment" && (
    group.ordinal != null || group.metadata.segment_id || group.metadata.production_id ||
    !group.parts.length || group.parts.some((part) => !part.asset_id || !finalIds.has(part.asset_id))
  ))
  if (groups.length === 0 && !verification) return null
  // Keep action cards such as publishing QR codes visible in the conversation.
  const ordinary = groups.filter((group) => group.artifactKind !== "video_segment")
  const collectable = ordinary.filter((group) => group.artifactKind !== "qr_code")
  const parts = collectable.flatMap((group) => group.parts)
  const images = parts.filter((part) => part.mime_type?.startsWith("image/") && isGalleryMedia(part))
  const collect = images.length > 1 || parts.length > 3
  return (
    <div className="mt-3 flex flex-col gap-3">
      {segments.length > 0 ? (
        <SegmentCollection
          key={JSON.stringify(finalVideoAssets)}
          groups={segments}
          collapsible={finalVideoAssets.length > 0}
        />
      ) : null}
      {collect ? <ResultCollection groups={collectable} count={parts.length} /> : null}
      {(collect ? ordinary.filter((group) => group.artifactKind === "qr_code") : ordinary).map((group) => (
        <ArtifactCard key={group.id} group={group} hero={group.role === "final"} />
      ))}
      {verification ? <VerificationCard group={verification} /> : null}
    </div>
  )
}
