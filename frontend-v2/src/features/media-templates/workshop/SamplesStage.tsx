import { sampleImageRole, useWorkshopText } from "./text"
import { useState, type FormEvent } from "react"
import { useAssetUrl } from "@/shared/api/assets"
import { button, field, Preview, primary, useMediaText } from "../shared"
import { AssistPanel, RewriteButton, type FilledSample } from "./AssistPanel"
import {
  DialogueOverrideDetails,
  FileUploadField,
  JobStatus,
  label,
  panel,
  SampleImageFailure,
  SectionHeading,
  TextField,
  type StageProps,
} from "./fields"
import {
  RESOLUTIONS,
  type Action,
  type Resolution,
  type Rules,
  type Sample,
  type SampleImageTask,
  type SamplePlan,
  type UploadAsset,
} from "./api"

const sampleImageRoles = ["hero_image", "product_image"] as const

function newPlan(): SamplePlan {
  return { id: crypto.randomUUID(), idea: "", prompt: "", mapping: {}, spoken_lines: [], no_speech: false }
}

function ImageReference({
  name,
  value,
  cached,
  upload,
  disabled,
  update,
}: {
  name: string
  value?: string | null
  cached?: SampleImageTask
  upload: UploadAsset
  disabled: boolean
  update: (value: string | null) => void
}) {
  const t = useWorkshopText()
  const asset = value || cached?.asset_id
  const source = useAssetUrl(asset)
  const imageSource = value ? "uploaded" : cached?.source
  return (
    <div className="grid content-start gap-2">
      <FileUploadField
        name={name}
        value={asset}
        accept="image/*"
        disabled={disabled}
        upload={upload}
        onChange={update}
      />
      {source.data && (
        <Preview media={{ name, mime: source.data.mime, media_url: source.data.url }} thumbnail />
      )}
      <p className="text-n600 text-xs">
        {t(imageSource ? `sampleImageSource.${imageSource}` : "sampleImageWillGenerate")}
      </p>
      {value && (
        <button
          type="button"
          className={`${button} justify-self-start`}
          disabled={disabled}
          onClick={() => update(null)}
        >
          {t("removeImage")}
        </button>
      )}
    </div>
  )
}

function SampleEditor({
  plan,
  rules,
  images,
  update,
  upload,
  disabled,
}: {
  plan: SamplePlan
  rules?: Rules | null
  images?: SampleImageTask[]
  update: (patch: Partial<SamplePlan>) => void
  upload: UploadAsset
  disabled: boolean
}) {
  const t = useWorkshopText()
  const [lines, setLines] = useState(() => plan.spoken_lines.map((line) => line.text).join("\n"))
  return (
    <fieldset className="grid min-w-0 gap-3" disabled={disabled}>
      <TextField
        name={t("sampleIdea")}
        value={plan.idea}
        onChange={(idea) => update({ idea })}
        required
        maxLength={120}
      />
      <TextField
        name={t("samplePrompt")}
        value={plan.prompt}
        onChange={(prompt) => update({ prompt })}
        required
        rows={6}
        maxLength={7000}
      />
      <fieldset className="grid gap-2">
        <legend className="text-ink mb-1 text-sm font-medium">{t("sampleMapping")}</legend>
        {rules?.skeleton.map(({ key, fact }) => (
          <TextField
            key={key}
            name={fact}
            value={plan.mapping[key] ?? ""}
            onChange={(value) => update({ mapping: { ...plan.mapping, [key]: value } })}
            required
            maxLength={1200}
          />
        ))}
      </fieldset>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={plan.no_speech === true}
          onChange={(event) => update({ no_speech: event.target.checked })}
        />
        {t("sampleSilent")}
      </label>
      {!plan.no_speech && (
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
      )}
      <div className="grid gap-3 sm:grid-cols-2">
        {sampleImageRoles.map((role) => {
          const field = `${role}_id` as const
          return (
            <ImageReference
              key={role}
              name={sampleImageRole(t, role)}
              value={plan[field]}
              cached={images?.find((image) => image.role === role)}
              upload={upload}
              disabled={disabled}
              update={(assetId) => update({ [field]: assetId })}
            />
          )
        })}
      </div>
      {!plan.product_image_id && <p className="text-n600 text-xs">{t("sampleSyntheticProductHint")}</p>}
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
    </fieldset>
  )
}

function SampleReview({
  sample,
  enabled,
  showImageError,
  plan,
  run,
}: {
  sample?: Sample
  enabled: boolean
  showImageError: boolean
  plan: SamplePlan
  run: (action: Action) => void
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const approveLabel = tx("approve")
  const [watched, setWatched] = useState(false)
  const [reason, setReason] = useState("")
  const sampleId = plan.id
  const mismatch = sample?.dialogue_matches === false
  const canOverride = mismatch && sample.status === "completed" && !sample.transcription_error

  return (
    <div className="grid gap-3">
      {sample && <JobStatus job={sample.image_error ? { ...sample, error: null } : sample} />}
      {showImageError && sample?.image_error && <SampleImageFailure error={sample.image_error} />}
      {sample?.media_url && (
        <Preview media={{ name: t("samplePreview"), mime: "video/mp4", media_url: sample.media_url }} />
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
      {sample?.transcription_error && (
        <p role="alert" className="text-dangerink text-sm">
          {sample.transcription_error}
        </p>
      )}
      {sample?.dialogue_matches != null && (
        <div className="border-hair rounded-lg border p-3 text-sm">
          <p className="font-medium">{t(sample.dialogue_matches ? "dialogueMatches" : "dialogueMismatch")}</p>
          {mismatch ? (
            <div className="mt-2 grid gap-3 sm:grid-cols-2">
              <div className="min-w-0">
                <p className="text-n600">{t("expectedDialogue")}</p>
                <p className="break-words whitespace-pre-wrap">
                  {plan.no_speech ? t("sampleSilent") : plan.spoken_lines.map(({ text }) => text).join("\n")}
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
      {sample?.dialogue_override && <DialogueOverrideDetails override={sample.dialogue_override} />}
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
          className={primary}
          disabled={!enabled}
          onClick={() => run({ action: "start_sample", sample_id: sampleId })}
        >
          {t(sample ? "rerunSample" : "generateSample")}
        </button>
        {sample?.media_url && (
          <>
            <button
              type="button"
              className={button}
              disabled={!enabled || sample.approved}
              onClick={() => run({ action: "transcribe_sample", sample_id: sampleId })}
            >
              {t("transcribeSample")}
            </button>
            <button
              type="button"
              className={button}
              disabled={!enabled}
              onClick={() => run({ action: "review_sample", sample_id: sampleId, approved: false })}
            >
              {t(sample.approved ? "revokeApproval" : "markRejected")}
            </button>
            <button
              type="button"
              className={button}
              disabled={
                !enabled ||
                sample.approved ||
                !watched ||
                (sample.dialogue_matches !== true && !(canOverride && reason.trim()))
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
              {canOverride ? t("approveOverride") : approveLabel}
            </button>
          </>
        )}
      </div>
    </div>
  )
}

export function SamplesStage({ draft, busy, save, run, upload }: StageProps & { upload: UploadAsset }) {
  const t = useWorkshopText()
  const [plans, setPlans] = useState(draft.sample_plans)
  const [rewrites, setRewrites] = useState<Record<string, number>>({})
  const editing =
    draft.status === "draft" && !draft.active && !busy && draft.whitebox?.approved === true && !!draft.rules
  const changed = JSON.stringify(plans) !== JSON.stringify(draft.sample_plans)
  const update = (id: string, patch: Partial<SamplePlan>) =>
    setPlans((current) => current.map((item) => (item.id === id ? { ...item, ...patch } : item)))
  const persist = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!editing || !changed) return
    const keys = draft.rules?.skeleton.map(({ key }) => key) ?? []
    void save({
      sample_plans: plans.map((item) => ({
        ...item,
        idea: item.idea.trim(),
        prompt: item.prompt.trim(),
        mapping: Object.fromEntries(keys.map((key) => [key, item.mapping[key]?.trim() ?? ""])),
        spoken_lines: item.no_speech
          ? []
          : item.spoken_lines.map((line) => ({ ...line, text: line.text.trim() })),
      })),
    })
  }
  return (
    <section className={panel}>
      <SectionHeading>{t("steps.samples")}</SectionHeading>
      <p className="text-n600 mt-1.5 text-sm">{t(draft.rules ? "sampleTarget" : "needRules")}</p>
      {editing && plans.length < 3 && (
        <div className="mt-4">
          <AssistPanel
            draftId={draft.id}
            target="sample"
            disabled={!editing}
            many={3 - plans.length}
            fill={(filled) => setPlans((current) => [...current, { ...newPlan(), ...filled }].slice(0, 3))}
          />
        </div>
      )}
      <form className="mt-4 grid min-w-0 gap-4" onSubmit={persist}>
        {plans.map((plan, index) => {
          const sample = draft.samples.find((row) => row.sample_id === plan.id)
          return (
            <article key={plan.id} className="border-hair grid min-w-0 gap-4 rounded-lg border p-3 sm:p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="font-medium">{t("sampleNumber", { number: index + 1 })}</h3>
                <button
                  type="button"
                  className={button}
                  disabled={!editing}
                  onClick={() => setPlans((current) => current.filter((row) => row.id !== plan.id))}
                >
                  {t("removeSample")}
                </button>
              </div>
              <RewriteButton
                draftId={draft.id}
                part="sample"
                current={plan satisfies FilledSample}
                disabled={!editing}
                apply={(filled) => {
                  if (typeof filled === "string") return
                  update(plan.id, filled)
                  // The editor keeps the spoken lines as typed text; remount it on the new content.
                  setRewrites((current) => ({ ...current, [plan.id]: (current[plan.id] ?? 0) + 1 }))
                }}
              />
              <SampleEditor
                key={rewrites[plan.id] ?? 0}
                plan={plan}
                rules={draft.rules}
                images={draft.sample_images?.[plan.id]}
                update={(patch) => update(plan.id, patch)}
                upload={upload}
                disabled={!editing}
              />
              <SampleReview
                key={sample?.job_id ?? plan.id}
                sample={sample}
                plan={plan}
                run={run}
                enabled={editing && !changed}
                showImageError={draft.step_image_error?.sample_id !== plan.id}
              />
            </article>
          )
        })}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className={button}
            disabled={!editing || plans.length >= 3}
            onClick={() => setPlans((current) => [...current, newPlan()])}
          >
            {t("addSample")}
          </button>
          <button type="submit" className={primary} disabled={!editing || !changed}>
            {t("saveSamples")}
          </button>
        </div>
      </form>
    </section>
  )
}
