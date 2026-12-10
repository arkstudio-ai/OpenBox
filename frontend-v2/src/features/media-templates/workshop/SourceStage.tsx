import { useWorkshopText } from "./text"
import { useState, type FormEvent } from "react"
import { button, field, Preview, primary, useMediaText } from "../shared"
import {
  ConfirmArtifactClear,
  FileUploadField,
  JobStatus,
  label,
  panel,
  SectionHeading,
  TextField,
  type StageProps,
} from "./fields"
import { RATIOS, type Draft, type UploadAsset, type Whitebox } from "./api"
import { probeSource, type SourceFacts } from "./sourceProbe"

function sourceFields(draft: Draft) {
  return {
    asset: draft.source_asset_id ?? "",
    prompt: draft.whitebox_prompt ?? "",
    start: String(draft.start_sec ?? 0),
    duration: String(draft.duration_sec ?? 15),
    ratio: draft.aspect_ratio ?? "16:9",
  }
}

function sourcePatch(values: ReturnType<typeof sourceFields>) {
  return {
    source_asset_id: values.asset || null,
    whitebox_prompt: values.prompt.trim(),
    start_sec: Number(values.start),
    duration_sec: Number(values.duration),
    aspect_ratio: values.ratio,
  }
}

function validSource(values: ReturnType<typeof sourceFields>) {
  const { asset, prompt, start, duration } = values
  return Boolean(
    asset &&
    prompt.trim() &&
    start !== "" &&
    Number(start) >= 0 &&
    Number(start) <= 3600 &&
    Number.isInteger(Number(duration)) &&
    Number(duration) >= 5 &&
    Number(duration) <= 15,
  )
}

function WhiteboxReview({
  whitebox,
  editing,
  run,
}: {
  whitebox: Whitebox
  editing: boolean
  run: StageProps["run"]
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const approveLabel = tx("approve")
  const [watched, setWatched] = useState(false)
  const facts = whitebox.facts
  const physical =
    facts?.duration_matches === true &&
    facts.ratio_matches === true &&
    facts.has_audio === false &&
    facts.has_subtitles === false &&
    facts.has_text !== true
  const approved = whitebox.approved === true
  const review = (approved: boolean) => run({ action: "review_whitebox", approved })
  return (
    <section className={panel}>
      <div className="mb-3 grid gap-2">
        <SectionHeading>{t("whiteboxReview")}</SectionHeading>
        <JobStatus job={whitebox} />
        {facts?.duration_sec != null && (
          <p className="text-n600 text-sm">
            {t("measuredDuration", { seconds: facts.duration_sec })}
            {facts.has_audio === false && <> · {t("noAudioTrack")}</>}
          </p>
        )}
        {facts && !physical && (
          <p role="alert" className="text-dangerink text-sm">
            {t("whiteboxFailedFacts")}
          </p>
        )}
      </div>
      {whitebox.media_url && (
        <div className="grid gap-3">
          <Preview media={{ mime: "video/mp4", media_url: whitebox.media_url, name: t("whiteboxReview") }} />
          {editing && (
            <>
              {!approved && (
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={watched}
                    disabled={!physical}
                    onChange={(event) => setWatched(event.target.checked)}
                  />
                  {t("whiteboxWatched")}
                </label>
              )}
              <div className="flex flex-wrap gap-2">
                <button type="button" className={button} onClick={() => review(false)}>
                  {t(approved ? "revokeApproval" : "markRejected")}
                </button>
                {!approved && (
                  <button
                    type="button"
                    className={primary}
                    disabled={!watched || !physical}
                    onClick={() => review(true)}
                  >
                    {approveLabel}
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      )}
    </section>
  )
}

export function SourceStage({
  draft,
  busy,
  save,
  run,
  upload,
  part,
}: StageProps & { upload: UploadAsset; part: "source" | "whitebox" }) {
  const t = useWorkshopText()
  const [values, setValues] = useState(() => sourceFields(draft))
  const [pending, setPending] = useState<ReturnType<typeof sourcePatch> | null>(null)
  const [detected, setDetected] = useState<SourceFacts | null>(null)
  const { asset, prompt, start, duration, ratio } = values
  const update = (patch: Partial<typeof values>) => setValues((previous) => ({ ...previous, ...patch }))
  const editing = draft.status === "draft" && !draft.active && !busy
  const patch = sourcePatch(values)
  const changed = JSON.stringify(patch) !== JSON.stringify(sourcePatch(sourceFields(draft)))
  const valid = validSource(values)
  const whitebox = draft.whitebox
  const canSave = editing && changed && (valid || (!asset && !!draft.source_asset_id))

  const saveSource = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canSave) return
    if (whitebox?.asset_id || draft.rules || draft.samples.some((sample) => sample.asset_id)) {
      setPending(patch)
      return
    }
    void save(patch)
  }

  return (
    <div className="grid gap-4">
      <section className={panel} hidden={part !== "source"}>
        <SectionHeading>{t("steps.source")}</SectionHeading>
        <form onSubmit={saveSource} className="mt-4 grid gap-4">
          <fieldset className="grid min-w-0 gap-4" disabled={!editing}>
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="grid content-start gap-2">
                <FileUploadField
                  accept="video/*"
                  name={t("sourceFile")}
                  value={asset}
                  onChange={(asset) => update({ asset })}
                  upload={upload}
                  disabled={!editing}
                  onFile={(file) =>
                    void probeSource(file).then((facts) => {
                      setDetected(facts)
                      if (facts) update({ start: "0", duration: String(facts.duration), ratio: facts.ratio })
                    })
                  }
                />
                {asset && (
                  <button
                    type="button"
                    className={`${button} justify-self-start`}
                    onClick={() => update({ asset: "" })}
                  >
                    {t("clearSource")}
                  </button>
                )}
                <p className="text-n600 text-xs">{t("sourcePrivacy")}</p>
              </div>
              {draft.source_media_url && asset === draft.source_asset_id && (
                <Preview
                  media={{ mime: "video/mp4", media_url: draft.source_media_url, name: t("sourceFile") }}
                />
              )}
            </div>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
              <label className={label}>
                {t("trimStart")}
                <input
                  className={field}
                  type="number"
                  min={0}
                  max={3600}
                  step={0.01}
                  value={start}
                  onChange={(event) => update({ start: event.target.value })}
                  required
                />
              </label>
              <label className={label}>
                {t("trimDuration")}
                <input
                  className={field}
                  type="number"
                  min={5}
                  max={15}
                  step={1}
                  value={duration}
                  onChange={(event) => update({ duration: event.target.value })}
                  required
                />
              </label>
              <label className={label}>
                {t("aspectRatio")}
                <select
                  className={field}
                  value={ratio}
                  onChange={(event) => update({ ratio: event.target.value })}
                >
                  {RATIOS.map((value) => (
                    <option key={value} value={value}>
                      {value}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            {detected && (
              <p role="status" className="text-n600 text-xs">
                {t("sourceDetected", { seconds: Math.round(detected.seconds), ratio: detected.ratio })}
              </p>
            )}
            <TextField
              name={t("whiteboxPrompt")}
              value={prompt}
              onChange={(prompt) => update({ prompt })}
              required
              rows={5}
              maxLength={12000}
            />
          </fieldset>
          <div className="flex flex-wrap gap-2">
            <button type="submit" className={button} disabled={!canSave}>
              {t("saveSource")}
            </button>
            <button
              type="button"
              className={primary}
              disabled={!editing || !valid || changed}
              onClick={() => run({ action: "start_whitebox" })}
            >
              {t(whitebox ? "rerunWhitebox" : "generateWhitebox")}
            </button>
          </div>
        </form>
      </section>
      <div hidden={part !== "whitebox"}>
        {whitebox ? (
          <WhiteboxReview key={whitebox.job_id} whitebox={whitebox} editing={editing && !changed} run={run} />
        ) : (
          <p className={`${panel} text-n600 text-sm`}>{t("needWhitebox")}</p>
        )}
      </div>
      <ConfirmArtifactClear
        notice={pending ? t("clearSourceArtifacts") : null}
        cancel={() => setPending(null)}
        confirm={() => {
          setPending(null)
          if (pending && editing) void save(pending)
        }}
      />
    </div>
  )
}
