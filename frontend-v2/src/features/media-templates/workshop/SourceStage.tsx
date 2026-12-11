import { useWorkshopText } from "./text"
import { useId, useRef, useState, type FormEvent } from "react"
import { button, field, useMediaText } from "../shared"
import {
  Busy,
  doing,
  action,
  Block,
  Columns,
  ConfirmArtifactClear,
  FileUploadField,
  JobStatus,
  label,
  panel,
  StageHead,
  TextField,
  useCommit,
  type StageProps,
} from "./fields"
import { RATIOS, type Draft, type UploadAsset, type Whitebox } from "./api"
import { probeSource, type SourceFacts } from "./sourceProbe"

function sourceFields(draft: Draft) {
  return {
    asset: draft.source_asset_id ?? "",
    prompt: draft.whitebox_prompt ?? "",
    retainAudio: draft.retain_source_audio ?? false,
    start: String(draft.start_sec ?? 0),
    duration: String(draft.duration_sec ?? 15),
    ratio: draft.aspect_ratio ?? "16:9",
  }
}

function sourcePatch(values: ReturnType<typeof sourceFields>) {
  return {
    source_asset_id: values.asset || null,
    whitebox_prompt: values.prompt.trim(),
    retain_source_audio: values.retainAudio,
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

function TextFinding({ items }: { items: { text: string; seconds?: number | null }[] }) {
  const t = useWorkshopText()
  const found = items
    .map(({ text, seconds }) =>
      seconds == null ? t("textFound", { text }) : t("textFoundAt", { text, seconds }),
    )
    .join(t("listSeparator"))
  return (
    <div role="alert" className="border-hair grid gap-1 rounded-lg border p-3 text-sm">
      <p className="font-medium">{t("whiteboxTextFound")}</p>
      {found && <p className="text-n700">{t("whiteboxTextItems", { items: found })}</p>}
      <p className="text-n600">{t("whiteboxTextHint")}</p>
    </div>
  )
}

function WhiteboxDecision({
  approved,
  physical,
  textFound,
  run,
  running,
}: {
  approved: boolean
  physical: boolean
  textFound: boolean
  run: StageProps["run"]
  running: StageProps["running"]
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const approveLabel = tx("approve")
  const [watched, setWatched] = useState(false)
  const [reason, setReason] = useState("")
  const review = (approve: boolean) =>
    run({
      action: "review_whitebox",
      approved: approve,
      ...(approve && textFound ? { override_reason: reason.trim() } : {}),
    })
  if (approved)
    return (
      <button type="button" className={`${button} justify-self-start`} onClick={() => review(false)}>
        <Busy on={doing(running, "review_whitebox")} text={t("waitSubmitting")}>
          {t("revokeApproval")}
        </Busy>
      </button>
    )
  return (
    <>
      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={watched}
          disabled={!physical}
          onChange={(event) => setWatched(event.target.checked)}
        />
        {t(textFound ? "whiteboxWatchedMotion" : "whiteboxWatched")}
      </label>
      {textFound && (
        <TextField
          name={t("whiteboxTextReason")}
          value={reason}
          onChange={setReason}
          rows={2}
          maxLength={1000}
        />
      )}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={button} onClick={() => review(false)}>
          <Busy on={doing(running, "review_whitebox", { approved: false })} text={t("waitSubmitting")}>
            {t("markRejected")}
          </Busy>
        </button>
        <button
          type="button"
          className={`${button} ${action}`}
          disabled={!watched || !physical || (textFound && !reason.trim())}
          onClick={() => review(true)}
        >
          <Busy on={doing(running, "review_whitebox", { approved: true })} text={t("waitSubmitting")}>
            {approveLabel}
          </Busy>
        </button>
      </div>
    </>
  )
}

function WhiteboxReview({
  whitebox,
  editing,
  run,
  running,
}: {
  whitebox: Whitebox
  editing: boolean
  run: StageProps["run"]
  running: StageProps["running"]
}) {
  const t = useWorkshopText()
  const facts = whitebox.facts
  // Measured from the file; these cannot be waived.
  const physical =
    facts?.duration_matches === true &&
    facts.ratio_matches === true &&
    facts.has_audio === (whitebox.retain_source_audio ?? false) &&
    facts.has_subtitles === false
  // The frame text check is a model's reading, so the author may waive it with a reason.
  const textFound = physical && facts?.has_text === true
  const approved = whitebox.approved === true
  return (
    <div className="grid gap-4">
      <StageHead title={t("whiteboxReview")} hint={t("stageWhiteboxHint")} />
      <Columns
        left={
          <Block
            title={t("blockWhiteboxCheck")}
            hint={t("blockWhiteboxCheckHint")}
            aside={<JobStatus job={whitebox} />}
          >
            {facts?.duration_sec != null && (
              <p className="text-n600 text-sm">
                {t("measuredDuration", { seconds: facts.duration_sec })}
                {facts.has_audio === false && <> · {t("noAudioTrack")}</>}
                {facts.has_audio === true && <> · {t("hasAudioTrack")}</>}
              </p>
            )}
            {facts && !physical && (
              <p role="alert" className="text-dangerink text-sm">
                {t("whiteboxFailedFacts")}
              </p>
            )}
            {textFound && !approved && <TextFinding items={facts?.text_items ?? []} />}
            {approved && whitebox.text_override && (
              <p className="text-n600 text-sm">
                {t("whiteboxTextWaived", { reason: whitebox.text_override.reason })}
              </p>
            )}
          </Block>
        }
        right={
          whitebox.media_url &&
          editing && (
            <Block title={t("blockWhiteboxDecision")} hint={t("blockWhiteboxDecisionHint")}>
              <WhiteboxDecision
                approved={approved}
                physical={physical}
                textFound={textFound}
                run={run}
                running={running}
              />
            </Block>
          )
        }
      />
    </div>
  )
}

export function SourceStage({
  draft,
  busy,
  save,
  run,
  upload,
  part,
  commit,
  current,
  saving,
  running,
}: StageProps & { upload: UploadAsset; part: "source" | "whitebox" }) {
  const t = useWorkshopText()
  const audioHintId = useId()
  const [values, setValues] = useState(() => sourceFields(draft))
  const [pending, setPending] = useState<ReturnType<typeof sourcePatch> | null>(null)
  const [detected, setDetected] = useState<SourceFacts | null>(null)
  const { asset, prompt, start, duration, ratio, retainAudio } = values
  const update = (patch: Partial<typeof values>) => setValues((previous) => ({ ...previous, ...patch }))
  const editing = draft.status === "draft" && !draft.active && !busy
  const patch = sourcePatch(values)
  const changed = JSON.stringify(patch) !== JSON.stringify(sourcePatch(sourceFields(draft)))
  const valid = validSource(values)
  const whitebox = draft.whitebox
  const canSave = editing && changed && (valid || (!asset && !!draft.source_asset_id))

  const form = useRef<HTMLFormElement>(null)
  const clears = Boolean(whitebox?.asset_id || draft.rules || draft.samples.some((sample) => sample.asset_id))
  const saveSource = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canSave) return
    if (clears) setPending(patch)
    else void save(patch)
  }
  useCommit(commit, current && part === "source", () => {
    if (!editing || !changed) return true
    if (!canSave) {
      form.current?.reportValidity()
      return false
    }
    if (clears) {
      setPending(patch)
      return false
    }
    return save(patch)
  })

  return (
    <div className="grid gap-4">
      <form ref={form} onSubmit={saveSource} className="grid gap-4" hidden={part !== "source"}>
        <StageHead title={t("steps.source")} hint={t("stageSourceHint")} />
        <fieldset className="min-w-0" disabled={!editing}>
          <Columns
            left={
              <>
                <Block title={t("blockSourceFile")} hint={t("sourcePrivacy")}>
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
                        if (facts)
                          update({ start: "0", duration: String(facts.duration), ratio: facts.ratio })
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
                </Block>
                <Block title={t("blockSourceTrim")} hint={t("blockSourceTrimHint")}>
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
                </Block>
              </>
            }
            right={
              <Block title={t("blockWhiteboxAsk")} hint={t("blockWhiteboxAskHint")}>
                <TextField
                  name={t("whiteboxPrompt")}
                  value={prompt}
                  onChange={(prompt) => update({ prompt })}
                  required
                  rows={9}
                  maxLength={12000}
                />
                <div className="grid gap-1">
                  <label className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={retainAudio}
                      aria-describedby={audioHintId}
                      onChange={(event) => update({ retainAudio: event.target.checked })}
                    />
                    {t("retainSourceAudio")}
                  </label>
                  <p id={audioHintId} className="text-n600 text-xs">
                    {t("retainSourceAudioHint")}
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button type="submit" className={button} disabled={!canSave}>
                    <Busy on={saving} text={t("waitSaving")}>
                      {t("saveSource")}
                    </Busy>
                  </button>
                  <button
                    type="button"
                    className={`${button} ${action}`}
                    disabled={!editing || !valid || changed}
                    onClick={() => run({ action: "start_whitebox" })}
                  >
                    <Busy on={doing(running, "start_whitebox")} text={t("waitSubmitting")}>
                      {t(whitebox ? "rerunWhitebox" : "generateWhitebox")}
                    </Busy>
                  </button>
                </div>
              </Block>
            }
          />
        </fieldset>
      </form>
      <div hidden={part !== "whitebox"}>
        {whitebox ? (
          <WhiteboxReview
            key={whitebox.job_id}
            whitebox={whitebox}
            editing={editing && !changed}
            run={run}
            running={running}
          />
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
