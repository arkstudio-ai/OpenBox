import { useChatTarget } from "./ChatPanel"
import { sampleImageRole, useWorkshopText } from "./text"
import { useRef, useState, type FormEvent, type ReactNode } from "react"
import { Plus, Sparkles, X } from "lucide-react"
import { cn } from "@/shared/lib/cn"
import { useAssetUrl } from "@/shared/api/assets"
import { button, field, Preview, useMediaText } from "../shared"
import {
  Busy,
  doing,
  action,
  Block,
  DialogueOverrideDetails,
  FileUploadField,
  JobStatus,
  label,
  SampleImageFailure,
  StageHead,
  TextField,
  useCommit,
  type StageProps,
} from "./fields"
import {
  RESOLUTIONS,
  segmentCount,
  whiteboxesReady,
  type Action,
  type Resolution,
  type Rules,
  type Sample,
  type SampleImageMode,
  type SampleImageTask,
  type SamplePart,
  type SamplePlan,
  type SkeletonItem,
  type UploadAsset,
} from "./api"

const builtInImages = ["hero_image", "product_image"]

/** How one of the template's pictures is filled in this sample, wherever the plan keeps it. */
function planImage(plan: SamplePlan, role: string): { mode: SampleImageMode; asset?: string | null } {
  if (role === "hero_image" || role === "product_image") {
    const asset = plan[`${role}_id`]
    return { mode: plan[`${role}_mode`] ?? (asset ? "upload" : "generate"), asset }
  }
  const image = plan.extra_images?.[role]
  return { mode: image?.mode ?? "generate", asset: image?.asset_id }
}

function withPlanImage(plan: SamplePlan, role: string, asset: string | null, mode: SampleImageMode) {
  if (builtInImages.includes(role)) return { [`${role}_id`]: asset, [`${role}_mode`]: mode }
  return { extra_images: { ...plan.extra_images, [role]: { mode, asset_id: asset } } }
}

function newPlan(): SamplePlan {
  return { id: crypto.randomUUID(), idea: "", prompt: "", mapping: {}, spoken_lines: [], no_speech: false }
}

const imageModes: SampleImageMode[] = ["upload", "generate", "model"]

/** One reference picture: the author's own, one the workshop makes, or none so the video model casts it. */
function ImageReference({
  name,
  value,
  mode,
  cached,
  upload,
  disabled,
  update,
}: {
  name: string
  value?: string | null
  mode: SampleImageMode
  cached?: SampleImageTask
  upload: UploadAsset
  disabled: boolean
  update: (value: string | null, mode: SampleImageMode) => void
}) {
  const t = useWorkshopText()
  const made = mode === "generate" ? cached?.asset_id : undefined
  const source = useAssetUrl(mode === "upload" ? value : made)
  return (
    <fieldset className="grid content-start gap-2">
      <legend className="text-n700 mb-1 text-sm">{name}</legend>
      <div className="flex flex-wrap gap-1.5">
        {imageModes.map((option) => (
          <button
            key={option}
            type="button"
            aria-pressed={mode === option}
            disabled={disabled}
            onClick={() => update(option === "upload" ? (value ?? null) : null, option)}
            className={`rounded-full border px-3 py-1 text-sm disabled:opacity-50 ${
              mode === option ? "border-ink bg-ink text-bg" : "border-n300 text-n700 hover:border-n500"
            }`}
          >
            {t(`sampleImageMode.${option}`)}
          </button>
        ))}
      </div>
      {mode === "upload" && (
        <FileUploadField
          name={name}
          hideLabel
          value={value}
          accept="image/*"
          disabled={disabled}
          upload={upload}
          onChange={(asset) => update(asset, "upload")}
        />
      )}
      {source.data && (
        <Preview media={{ name, mime: source.data.mime, media_url: source.data.url }} thumbnail />
      )}
      <p className="text-n600 text-xs">
        {t(made ? "sampleImageModeHint.generated" : `sampleImageModeHint.${mode}`)}
      </p>
    </fieldset>
  )
}

function sampleParts(plan: SamplePlan, count: number): SamplePlan {
  const empty: SamplePart = { prompt: "", mapping: {}, spoken_lines: [], no_speech: false }
  if (count === 1) {
    if (!plan.segments?.length) return plan
    const { continuity: _, segments, ...rest } = plan
    return { ...rest, ...segments[0] }
  }
  if (plan.segments?.length === count) return plan
  const segments = Array.from(
    { length: count },
    (_, index) =>
      plan.segments?.[index] ??
      (index === 0
        ? {
            prompt: plan.prompt,
            mapping: plan.mapping,
            spoken_lines: plan.spoken_lines,
            no_speech: plan.no_speech,
          }
        : empty),
  )
  return { ...plan, ...empty, segments }
}

function SamplePartFields({
  part,
  keys,
  update,
}: {
  part: SamplePart
  keys: SkeletonItem[]
  update: (patch: Partial<SamplePart>) => void
}) {
  const t = useWorkshopText()
  const [lines, setLines] = useState(() => part.spoken_lines.map((line) => line.text).join("\n"))
  return (
    <>
      <TextField
        name={t("samplePrompt")}
        value={part.prompt}
        onChange={(prompt) => update({ prompt })}
        required
        rows={6}
        maxLength={7000}
      />
      {keys.length > 0 && (
        <fieldset className="grid gap-2">
          <legend className="text-ink mb-1 text-sm font-medium">{t("sampleMapping")}</legend>
          {keys.map(({ key, fact }) => (
            <TextField
              key={key}
              name={fact}
              value={part.mapping[key] ?? ""}
              onChange={(value) => update({ mapping: { ...part.mapping, [key]: value } })}
              required
              maxLength={1200}
            />
          ))}
        </fieldset>
      )}
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={part.no_speech === true}
          onChange={(event) => update({ no_speech: event.target.checked })}
        />
        {t("sampleSilent")}
      </label>
      {!part.no_speech && (
        <div className="grid gap-2">
          <TextField
            name={t("sampleLines")}
            value={lines}
            onChange={(value) => {
              setLines(value)
              update({
                spoken_lines: value
                  .split("\n")
                  .filter((line) => line.trim())
                  .map((text) => ({ speaker: "hero", text })),
              })
            }}
            required
            rows={3}
          />
          <p className="text-n600 text-sm">{t("sampleLinesHint")}</p>
        </div>
      )}
    </>
  )
}

function SampleEditor({
  plan,
  rules,
  images,
  update,
  upload,
  disabled,
  side,
  fresh,
}: {
  side: ReactNode
  fresh: boolean
  plan: SamplePlan
  rules?: Rules | null
  images?: SampleImageTask[]
  update: (patch: Partial<SamplePlan>) => void
  upload: UploadAsset
  disabled: boolean
}) {
  const t = useWorkshopText()
  const skeleton = rules?.skeleton ?? []
  return (
    <fieldset className="grid min-w-0 items-start gap-4 xl:grid-cols-2" disabled={disabled}>
      <Block assisted fresh={fresh} title={t("blockSampleWrite")} hint={t("blockSampleWriteHint")}>
        <TextField
          name={t("sampleIdea")}
          value={plan.idea}
          onChange={(idea) => update({ idea })}
          required
          maxLength={120}
        />
        {plan.segments?.length ? (
          <>
            <TextField
              name={t("segments.continuity")}
              value={plan.continuity ?? ""}
              onChange={(continuity) => update({ continuity })}
              required
              rows={3}
              maxLength={2000}
            />
            <p className="text-n600 text-sm">{t("segments.continuityHelp")}</p>
            {plan.segments.map((part, index, parts) => (
              <fieldset key={index} className="border-hair grid gap-2 rounded-lg border p-3">
                <legend className="text-ink text-sm font-medium">
                  {t("segments.number", { number: index + 1 })}
                </legend>
                <SamplePartFields
                  part={part}
                  keys={skeleton.filter(({ segment }) => segment == null || segment === index + 1)}
                  update={(patch) =>
                    update({
                      segments: parts.map((value, offset) =>
                        offset === index ? { ...value, ...patch } : value,
                      ),
                    })
                  }
                />
              </fieldset>
            ))}
          </>
        ) : (
          <SamplePartFields part={plan} keys={skeleton} update={update} />
        )}
      </Block>
      <div className="grid min-w-0 content-start gap-4">
        <Block title={t("blockSampleImages")} hint={t("blockSampleImagesHint")}>
          {!Object.keys(rules?.needs ?? {}).length && (
            <p className="text-n600 text-sm">{t("sampleNoImages")}</p>
          )}
          <div className="grid gap-3 sm:grid-cols-2">
            {Object.keys(rules?.needs ?? {}).map((role) => {
              const chosen = planImage(plan, role)
              return (
                <ImageReference
                  key={role}
                  name={sampleImageRole(t, role, rules?.need_names)}
                  value={chosen.asset}
                  mode={chosen.mode}
                  cached={images?.find((image) => image.role === role)}
                  upload={upload}
                  disabled={disabled}
                  update={(assetId, mode) => update(withPlanImage(plan, role, assetId, mode))}
                />
              )
            })}
          </div>
          <label className={label}>
            {t("resolution")}
            <select
              className={field}
              value={plan.resolution ?? ""}
              onChange={(event) =>
                update({ resolution: (event.target.value || undefined) as Resolution | undefined })
              }
            >
              <option value="">{t("defaultResolution")}</option>
              {RESOLUTIONS.map((value) => (
                <option value={value} key={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>
        </Block>
        {side}
      </div>
    </fieldset>
  )
}

/** One button per segment of a finished segmented sample: that segment is made again, the rest are kept. */
function SegmentRemakes({
  sample,
  disabled,
  remake,
}: {
  sample?: Sample
  disabled: boolean
  remake: (segment: number) => void
}) {
  const t = useWorkshopText()
  if (!sample?.segments_kept || sample.status !== "completed") return null
  return (sample.parts ?? []).map(({ segment }) => (
    <button
      key={segment}
      type="button"
      className={button}
      disabled={disabled}
      title={t("segments.rerunOneHint")}
      onClick={() => remake(segment)}
    >
      {t("segments.rerunOne", { number: segment })}
    </button>
  ))
}

/** The prompt and reference files each segment of this sample really sent to the video model. */
function SubmittedTakes({ sample }: { sample?: Sample }) {
  const t = useWorkshopText()
  if (!sample?.submitted?.length) return null
  return (
    <details className="border-hair rounded-lg border p-3 text-sm">
      <summary className="cursor-pointer font-medium">{t("submitted.title")}</summary>
      <div className="mt-3 grid gap-4">
        {sample.submitted.map((take) => (
          <section
            key={take.job_id}
            className="grid gap-2"
            aria-label={t("submitted.segment", { number: take.segment })}
          >
            <p className="text-n700 text-xs font-semibold">
              {t("submitted.segment", { number: take.segment })}
              {" · "}
              {[take.model, take.duration && `${take.duration}s`, take.resolution]
                .filter(Boolean)
                .join(" · ")}
            </p>
            <pre className="bg-hairsoft max-h-72 overflow-auto rounded-lg p-2 text-xs break-words whitespace-pre-wrap">
              {take.prompt}
            </pre>
            <div className="grid grid-cols-3 gap-2">
              {take.inputs.map((item, index) => (
                <figure key={`${item.asset_id}-${index}`} className="grid gap-1">
                  <Preview
                    thumbnail={false}
                    media={{ mime: item.mime, media_url: item.media_url, name: item.name ?? item.role }}
                  />
                  <figcaption className="text-n600 truncate text-xs" title={item.name ?? undefined}>
                    {t(`submitted.roles.${item.role}`, { defaultValue: item.role })}
                  </figcaption>
                </figure>
              ))}
            </div>
          </section>
        ))}
      </div>
    </details>
  )
}

function SampleReview({
  sample,
  enabled,
  showImageError,
  originalSoundtrack,
  plan,
  run,
  running,
}: {
  sample?: Sample
  enabled: boolean
  showImageError: boolean
  originalSoundtrack: boolean
  plan: SamplePlan
  run: (action: Action) => void
  running: StageProps["running"]
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const approveLabel = tx("approve")
  const [watched, setWatched] = useState(false)
  const [reason, setReason] = useState("")
  const sampleId = plan.id
  const lines = plan.segments?.flatMap((part) => part.spoken_lines) ?? plan.spoken_lines
  const silent = plan.segments ? plan.segments.every((part) => part.no_speech) : plan.no_speech
  const mismatch = !originalSoundtrack && sample?.dialogue_matches === false
  const canOverride = mismatch && sample.status === "completed" && !sample.transcription_error
  const unchecked =
    !originalSoundtrack && !!sample?.media_url && !sample.approved && sample.dialogue_matches == null
  const blocked = unchecked
    ? "approveNeedsCheck"
    : mismatch && !sample?.approved
      ? "approveNeedsReason"
      : sample?.media_url && !sample.approved && !watched
        ? "approveNeedsWatch"
        : null

  return (
    <div className="grid gap-3">
      {sample && <JobStatus job={sample.image_error ? { ...sample, error: null } : sample} />}
      {showImageError && sample?.image_error && <SampleImageFailure error={sample.image_error} />}
      {!!sample?.parts?.length && sample.status !== "completed" && (
        <ul aria-label={t("segments.progress")} className="grid gap-2 text-sm">
          {sample.parts.map((part) => (
            <li className="flex items-start justify-between gap-2" key={part.segment}>
              <span>{t("segments.number", { number: part.segment })}</span>
              <JobStatus job={part} />
            </li>
          ))}
        </ul>
      )}
      {sample?.media_url && !!Object.keys(sample.image_sources ?? {}).length && (
        <dl aria-label={t("sampleImageSources")} className="text-n700 flex flex-wrap gap-3 text-xs">
          {Object.entries(sample.image_sources ?? {}).map(([role, source]) => (
            <div key={role} className="flex gap-1">
              <dt className="font-medium">{sampleImageRole(t, role)}</dt>
              <dd>{t(`sampleImageSource.${source}`)}</dd>
            </div>
          ))}
        </dl>
      )}
      {originalSoundtrack && sample?.media_url && (
        <p className={sample.soundtrack_fallback ? "text-dangerink text-sm" : "text-n600 text-sm"}>
          {t(
            sample.soundtrack_fallback ? "originalSoundtrack.unavailable" : "originalSoundtrack.sampleReview",
          )}
        </p>
      )}
      {!originalSoundtrack && sample?.transcription_error && (
        <p role="alert" className="text-dangerink text-sm">
          {sample.transcription_error}
        </p>
      )}
      {!originalSoundtrack && sample?.dialogue_matches != null && (
        <div className="border-hair rounded-lg border p-3 text-sm">
          <p className="font-medium">{t(sample.dialogue_matches ? "dialogueMatches" : "dialogueMismatch")}</p>
          {mismatch ? (
            <div className="mt-2 grid gap-3 sm:grid-cols-2">
              <div className="min-w-0">
                <p className="text-n600">{t("expectedDialogue")}</p>
                <p className="break-words whitespace-pre-wrap">
                  {silent ? t("sampleSilent") : lines.map(({ text }) => text).join("\n")}
                </p>
              </div>
              <div className="min-w-0">
                <p className="text-n600">{t("actualTranscript")}</p>
                <p className="break-words whitespace-pre-wrap">{sample.transcript || t("emptyTranscript")}</p>
              </div>
            </div>
          ) : (
            sample.transcript && <p className="text-n700 mt-1 whitespace-pre-wrap">{sample.transcript}</p>
          )}
        </div>
      )}
      {!originalSoundtrack && sample?.dialogue_override && (
        <DialogueOverrideDetails override={sample.dialogue_override} />
      )}
      {canOverride && enabled && !sample.approved && (
        <TextField name={t("overrideReason")} value={reason} onChange={setReason} rows={2} maxLength={1000} />
      )}
      {sample?.media_url && (
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            disabled={!enabled || sample.approved}
            checked={watched || sample.approved === true}
            onChange={(event) => setWatched(event.target.checked)}
          />
          {t("sampleWatched")}
        </label>
      )}
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className={`${button} ${action}`}
          disabled={!enabled}
          onClick={() => run({ action: "start_sample", sample_id: sampleId })}
        >
          <Busy on={doing(running, "start_sample")} text={t("waitSubmitting")}>
            {t(
              sample?.parts?.length && sample.status !== "completed"
                ? "segments.retry"
                : sample
                  ? "rerunSample"
                  : "generateSample",
            )}
          </Busy>
        </button>
        <SegmentRemakes
          sample={sample}
          disabled={!enabled}
          remake={(segment) => run({ action: "start_sample", sample_id: sampleId, segment })}
        />
        {sample?.media_url && (
          <>
            {!originalSoundtrack && (
              <button
                type="button"
                className={unchecked ? `${button} ${action}` : button}
                disabled={!enabled || sample.approved}
                onClick={() => run({ action: "transcribe_sample", sample_id: sampleId })}
              >
                <Busy on={doing(running, "transcribe_sample")} text={t("waitSubmitting")}>
                  {t("transcribeSample")}
                </Busy>
              </button>
            )}
            <button
              type="button"
              className={button}
              disabled={!enabled}
              onClick={() => run({ action: "review_sample", sample_id: sampleId, approved: false })}
            >
              <Busy on={doing(running, "review_sample", { approved: false })} text={t("waitSubmitting")}>
                {t(sample.approved ? "revokeApproval" : "markRejected")}
              </Busy>
            </button>
            <button
              type="button"
              className={button}
              disabled={
                !enabled ||
                sample.approved ||
                !watched ||
                (originalSoundtrack
                  ? sample.soundtrack_fallback === true
                  : sample.dialogue_matches !== true && !(canOverride && reason.trim()))
              }
              onClick={() =>
                run({
                  action: "review_sample",
                  sample_id: sampleId,
                  approved: true,
                  ...(canOverride ? { override_reason: reason.trim() } : {}),
                })
              }
            >
              <Busy on={doing(running, "review_sample", { approved: true })} text={t("waitSubmitting")}>
                {canOverride ? t("approveOverride") : approveLabel}
              </Busy>
            </button>
          </>
        )}
      </div>
      {blocked && enabled && <p className="text-n600 text-xs">{t(blocked)}</p>}
      <SubmittedTakes sample={sample} />
    </div>
  )
}

export function SamplesStage({
  draft,
  busy,
  save,
  run,
  upload,
  commit,
  current,
  saving,
  running,
  selected,
  select,
}: StageProps & { upload: UploadAsset; selected?: string; select: (id: string) => void }) {
  const t = useWorkshopText()
  const count = segmentCount(draft.duration_sec)
  const [plans, setPlans] = useState(() => draft.sample_plans.map((plan) => sampleParts(plan, count)))
  // The editor keeps the spoken lines as typed text; a fill from the assistant remounts it on the new content.
  const [fills, setFills] = useState<Record<string, number>>({})
  const [filled, setFilled] = useState<string[]>([])
  const form = useRef<HTMLFormElement>(null)
  const editing =
    draft.status === "draft" && !draft.active && !busy && whiteboxesReady(draft) && !!draft.rules
  const changed = JSON.stringify(plans) !== JSON.stringify(draft.sample_plans)
  const shown = plans.find((plan) => plan.id === selected) ?? plans[0]
  const update = (id: string, patch: Partial<SamplePlan>) =>
    setPlans((current) => current.map((item) => (item.id === id ? { ...item, ...patch } : item)))
  useChatTarget(
    "sample",
    // A segmented template's sample comes back with one part per segment.
    editing
      ? {
          read: () => shown,
          fill: (written) => {
            const base = shown ?? newPlan()
            // Pictures the assistant did not set keep what the form has.
            const plan = {
              ...base,
              ...written,
              extra_images: { ...base.extra_images, ...written.extra_images },
            }
            setPlans((current) =>
              shown ? current.map((item) => (item.id === shown.id ? plan : item)) : [...current, plan],
            )
            setFilled((existing) => [...existing, plan.id])
            setFills((existing) => ({ ...existing, [plan.id]: (existing[plan.id] ?? 0) + 1 }))
            select(plan.id)
          },
        }
      : null,
  )
  const prepared = () => {
    const keys = draft.rules?.skeleton ?? []
    const partFields = (part: SamplePart, number?: number) => ({
      prompt: part.prompt.trim(),
      mapping: Object.fromEntries(
        keys
          .filter(({ segment }) => number === undefined || segment == null || segment === number)
          .map(({ key }) => [key, part.mapping[key]?.trim() ?? ""]),
      ),
      spoken_lines: part.no_speech
        ? []
        : part.spoken_lines.map((line) => ({ ...line, text: line.text.trim() })),
      no_speech: part.no_speech,
    })
    return {
      sample_plans: plans.map((plan) => ({
        ...plan,
        idea: plan.idea.trim(),
        ...(plan.segments?.length
          ? {
              prompt: "",
              mapping: {},
              spoken_lines: [],
              no_speech: false,
              continuity: plan.continuity?.trim(),
              segments: plan.segments.map((part, index) => partFields(part, index + 1)),
            }
          : partFields(plan)),
      })),
    }
  }
  // Only one sample is on screen, so a missing field on another one is shown by opening that sample.
  const complete = () => {
    const missing = form.current?.querySelector<HTMLElement>(
      "input:invalid, textarea:invalid, select:invalid",
    )
    if (!missing) return true
    const owner = missing.closest<HTMLElement>("[data-sample]")?.dataset.sample
    if (owner && owner !== shown?.id) select(owner)
    else form.current?.reportValidity()
    return false
  }
  const persist = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (editing && changed && complete()) void save(prepared())
  }
  useCommit(commit, current, () => {
    if (!editing || !changed) return true
    return complete() ? save(prepared()) : false
  })
  const add = () => {
    const plan = sampleParts(newPlan(), count)
    setPlans((existing) => [...existing, plan])
    select(plan.id)
  }
  const state = (plan: SamplePlan) => {
    const sample = draft.samples.find((row) => row.sample_id === plan.id)
    if (!sample) return t("sampleNotGenerated")
    return t(`job.${sample.approved ? "approved" : sample.status}`)
  }
  return (
    <section className="grid gap-4">
      <StageHead title={t("steps.samples")} hint={t(draft.rules ? "sampleTarget" : "needRules")} />
      <form ref={form} noValidate className="grid min-w-0 gap-4" onSubmit={persist}>
        <div className="flex flex-wrap items-center gap-2" role="tablist" aria-label={t("steps.samples")}>
          {plans.map((plan, index) => (
            <div
              key={plan.id}
              className={cn(
                "border-hair text-n700 flex min-w-0 items-stretch rounded-lg border text-sm",
                plan.id === shown?.id ? "border-ink bg-card text-ink" : "hover:bg-hairsoft",
              )}
            >
              <button
                type="button"
                role="tab"
                aria-selected={plan.id === shown?.id}
                className="grid min-w-0 gap-0.5 py-2 pr-1 pl-3 text-left"
                onClick={() => select(plan.id)}
              >
                <span className="flex items-center gap-1 font-medium">
                  {filled.includes(plan.id) && (
                    <Sparkles size={13} className="text-a700" aria-hidden="true" />
                  )}
                  {t("sampleNumber", { number: index + 1 })}
                </span>
                <span className="text-n600 text-xs">{state(plan)}</span>
              </button>
              <button
                type="button"
                className="text-n600 hover:text-dangerink rounded-r-lg px-2 disabled:opacity-40"
                aria-label={t("removeSampleNumber", { number: index + 1 })}
                title={t("removeSampleNumber", { number: index + 1 })}
                disabled={!editing}
                onClick={() => setPlans((existing) => existing.filter((row) => row.id !== plan.id))}
              >
                <X size={15} aria-hidden="true" />
              </button>
            </div>
          ))}
          <button type="button" className={button} disabled={!editing || plans.length >= 3} onClick={add}>
            <Plus size={16} aria-hidden="true" />
            {t("addSample")}
          </button>
        </div>
        {!plans.length && <p className="text-n600 text-sm">{t("sampleEmpty")}</p>}
        {plans.map((plan, index) => {
          const sample = draft.samples.find((row) => row.sample_id === plan.id)
          return (
            <article
              key={plan.id}
              data-sample={plan.id}
              hidden={plan.id !== shown?.id}
              aria-label={t("sampleNumber", { number: index + 1 })}
              className="grid min-w-0 gap-4"
            >
              <h3 className="sr-only">{t("sampleNumber", { number: index + 1 })}</h3>
              <SampleEditor
                key={fills[plan.id] ?? 0}
                plan={plan}
                rules={draft.rules}
                images={draft.sample_images?.[plan.id]}
                update={(patch) => update(plan.id, patch)}
                upload={upload}
                disabled={!editing}
                fresh={filled.includes(plan.id)}
                side={
                  <Block
                    title={t("blockSampleRun")}
                    hint={t(changed ? "blockSampleRunUnsaved" : "blockSampleRunHint")}
                  >
                    <SampleReview
                      key={sample?.job_id ?? sample?.asset_id ?? plan.id}
                      sample={sample}
                      plan={plan}
                      run={run}
                      running={
                        doing(running, running?.action ?? "refresh", { sample_id: plan.id }) ? running : null
                      }
                      enabled={editing && !changed}
                      showImageError={draft.step_image_error?.sample_id !== plan.id}
                      originalSoundtrack={draft.use_original_soundtrack === true}
                    />
                  </Block>
                }
              />
            </article>
          )
        })}
        {(plans.length > 0 || changed) && (
          <button type="submit" className={`${button} justify-self-start`} disabled={!editing || !changed}>
            <Busy on={saving} text={t("waitSaving")}>
              {t("saveSamples")}
            </Busy>
          </button>
        )}
      </form>
    </section>
  )
}
