import { Fragment } from "react"
import { cn } from "@/shared/lib/cn"
import type { Draft } from "./api"
import { useWorkshopText } from "./text"

function ReferenceClip({ name, url, active }: { name: string; url?: string | null; active?: boolean }) {
  const t = useWorkshopText()
  return (
    <figure className={cn("grid gap-1 rounded-lg p-1", active && "ring-a700 ring-2")}>
      <figcaption className="text-n700 text-xs font-semibold">{name}</figcaption>
      {url ? (
        <video
          key={url}
          controls
          preload="metadata"
          src={url}
          aria-label={name}
          className="bg-n900 max-h-56 w-full rounded-lg"
        />
      ) : (
        <p className="bg-hairsoft text-n600 grid min-h-16 place-items-center rounded-lg p-2 text-center text-xs">
          {t("refNotYet")}
        </p>
      )}
    </figure>
  )
}

/** Every reference in fixed places, whatever the step: the source, each segment's whitebox and each sample. */
export function ReferencePane({ draft, sampleId }: { draft: Draft; sampleId?: string }) {
  const t = useWorkshopText()
  const boxes = draft.whiteboxes?.length ? draft.whiteboxes : [draft.whitebox ?? null]
  const shownId = sampleId ?? draft.sample_plans[0]?.id
  return (
    <aside
      className="grid content-start gap-3 lg:sticky lg:top-0 lg:max-h-[calc(100dvh-13rem)] lg:overflow-y-auto"
      aria-label={t("refLabel")}
    >
      <ReferenceClip name={t("refSource")} url={draft.source_media_url} />
      {draft.duration_sec != null && draft.aspect_ratio && (
        <p className="text-n600 -mt-2 px-1 text-xs">
          {t("refFacts", { seconds: draft.duration_sec, ratio: draft.aspect_ratio })}
        </p>
      )}
      {boxes.map((box, index) => (
        <ReferenceClip
          key={`box-${index}`}
          name={boxes.length > 1 ? t("refWhiteboxN", { number: index + 1 }) : t("refWhitebox")}
          url={box?.media_url}
        />
      ))}
      {draft.sample_plans.map((plan, index) => {
        const sample = draft.samples.find((row) => row.sample_id === plan.id)
        const clips = sample?.submitted?.filter((take) => take.output_url) ?? []
        return (
          <Fragment key={plan.id}>
            <ReferenceClip
              name={t("refSampleN", { number: index + 1, idea: plan.idea })}
              url={sample?.media_url}
              active={plan.id === shownId && draft.sample_plans.length > 1}
            />
            {clips.length > 1 &&
              clips.map((take) => (
                <ReferenceClip
                  key={take.job_id}
                  name={t("refSampleSegment", { number: index + 1, segment: take.segment })}
                  url={take.output_url}
                />
              ))}
          </Fragment>
        )
      })}
    </aside>
  )
}
