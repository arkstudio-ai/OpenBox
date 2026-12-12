import { useWorkshopText } from "./text"
import { useEffect, useId, useRef, useState, type FormEvent } from "react"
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
import {
  RATIOS,
  SEGMENT_SECONDS,
  MAX_TEMPLATE_SECONDS,
  WHITEBOX_MODELS,
  MIN_SEGMENT_SECONDS,
  fittingDuration,
  segmentSeconds,
  cutLengths,
  validTemplateDuration,
  segmentCount,
  type Draft,
  type UploadAsset,
  type Whitebox,
} from "./api"
import { probeSource, type SourceFacts } from "./sourceProbe"

function sourceFields(draft: Draft) {
  return {
    asset: draft.source_asset_id ?? "",
    prompt: draft.whitebox_prompt ?? "",
    retainAudio: draft.retain_source_audio ?? false,
    model: draft.whitebox_model ?? WHITEBOX_MODELS[0],
    start: String(draft.start_sec ?? 0),
    duration: String(draft.duration_sec ?? SEGMENT_SECONDS),
    cuts: draft.segment_starts?.slice(1).map(String) ?? [],
    ratio: draft.aspect_ratio ?? "16:9",
  }
}

function sourcePatch(values: ReturnType<typeof sourceFields>) {
  return {
    source_asset_id: values.asset || null,
    whitebox_prompt: values.prompt.trim(),
    retain_source_audio: values.retainAudio,
    whitebox_model: values.model,
    start_sec: Number(values.start),
    duration_sec: Number(values.duration),
    ...(segmentCount(Number(values.duration)) > 1
      ? { segment_starts: [Number(values.start), ...values.cuts.map(Number)] }
      : {}),
    aspect_ratio: values.ratio,
  }
}

function validTrim(
  values: ReturnType<typeof sourceFields>,
  saved: number | null | undefined,
  detected: SourceFacts | null,
) {
  const { start, duration, cuts } = values
  const starts = [start, ...cuts]
  const lengths = cutLengths(Number(duration), starts.map(Number))
  return Boolean(
    duration !== "" &&
    (validTemplateDuration(Number(duration)) || Number(duration) === saved) &&
    starts.length === segmentSeconds(Number(duration)).length &&
    // Cut points are whole seconds from the start, and every segment is 4 to 15 seconds.
    (lengths.length < 2 ||
      lengths.every(
        (length, index) =>
          Number.isInteger(Number(starts[index]) - Number(start)) &&
          length >= MIN_SEGMENT_SECONDS &&
          length <= SEGMENT_SECONDS,
      )) &&
    starts.every(
      (cut, index) =>
        cut !== "" &&
        Number(cut) >= 0 &&
        Number(cut) <= 3600 &&
        (index === 0 || Number(cut) > Number(starts[index - 1])) &&
        (!detected || Number(cut) + lengths[index] <= detected.seconds + 0.15),
    ),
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

/** One block per segment on the whitebox step; each generates with the saved settings. */
function SegmentWhiteboxes({
  draft,
  ready,
  editing,
  run,
  running,
}: {
  draft: Draft
  ready: boolean
  editing: boolean
  run: StageProps["run"]
  running: StageProps["running"]
}) {
  const t = useWorkshopText()
  return (
    <div className="grid gap-4">
      {Array.from({ length: segmentCount(draft.duration_sec) }, (_, index) => {
        const box = draft.whiteboxes?.[index]
        const number = index + 1
        const runPart: StageProps["run"] = (action) => run({ ...action, segment: number })
        const start = draft.segment_starts?.[index] ?? (draft.start_sec ?? 0) + index * SEGMENT_SECONDS
        return (
          <Block
            key={number}
            title={t("segments.number", { number })}
            hint={t("segments.cutRange", {
              start,
              end:
                start +
                (cutLengths(draft.duration_sec ?? SEGMENT_SECONDS, draft.segment_starts)[index] ??
                  SEGMENT_SECONDS),
            })}
          >
            {box?.media_url && (
              <video src={box.media_url} controls preload="metadata" className="max-h-64 w-full" />
            )}
            {box && (
              <WhiteboxReview
                key={box.job_id}
                whitebox={box}
                editing={editing}
                run={runPart}
                running={running?.segment === number ? running : null}
              />
            )}
            <button
              type="button"
              className={button}
              disabled={!ready}
              onClick={() => runPart({ action: "start_whitebox" })}
            >
              <Busy on={doing(running, "start_whitebox", { segment: number })} text={t("waitSubmitting")}>
                {t(box ? "rerunWhitebox" : "generateWhitebox", {
                  model: whiteboxModelName(t, draft.whitebox_model),
                })}
              </Busy>
            </button>
          </Block>
        )
      })}
    </div>
  )
}

function whiteboxModelName(t: ReturnType<typeof useWorkshopText>, model: Draft["whitebox_model"]) {
  return model === WHITEBOX_MODELS[1] ? t("whiteboxModelH3") : "Wan 3.0"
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
  // A save that would clear artifacts waits for confirmation; `start` says whether generation follows it.
  const [pending, setPending] = useState<{ patch: ReturnType<typeof sourcePatch>; start: boolean } | null>(
    null,
  )
  const [detected, setDetected] = useState<SourceFacts | null>(null)
  // A newly chosen file is saved once it has uploaded and been measured, so the preview
  // and the assistant can see it straight away.
  const [arrival, setArrival] = useState<{ asset?: string; measured: boolean } | null>(null)
  const handled = useRef<typeof arrival>(null)
  const { asset, prompt, start, duration, ratio, cuts, retainAudio, model } = values
  const count = segmentCount(Number(duration))
  const savedCount = segmentCount(draft.duration_sec)
  const setTrim = (start: string, duration: string) => {
    const cuts = Array.from({ length: segmentCount(Number(duration)) - 1 }, (_, index) =>
      String(Number(start) + (index + 1) * SEGMENT_SECONDS),
    )
    update({ start, duration, cuts })
  }
  const update = (patch: Partial<typeof values>) => setValues((previous) => ({ ...previous, ...patch }))
  const editing = draft.status === "draft" && !draft.active && !busy
  const patch = sourcePatch(values)
  const changed = JSON.stringify(patch) !== JSON.stringify(sourcePatch(sourceFields(draft)))
  const trimValid = validTrim(values, draft.duration_sec, detected)
  const valid = Boolean(asset && prompt.trim() && trimValid)
  const whitebox = draft.whitebox
  const canSave = editing && changed && (valid || (!asset && !!draft.source_asset_id))
  // The whitebox step acts on what was saved, so it waits while the source step has unsaved edits.
  const reviewing = editing && !changed

  const form = useRef<HTMLFormElement>(null)
  const clears = Boolean(
    whitebox?.asset_id ||
    draft.whiteboxes?.some((box) => box?.asset_id) ||
    draft.rules ||
    draft.samples.some((sample) => sample.asset_id),
  )
  const saveSource = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!canSave) return
    if (clears) setPending({ patch, start: false })
    else void save(patch)
  }
  // Generating uses what is on screen: unsaved changes (the model included) are saved first.
  // A multi-segment template makes every segment's whitebox, one after another.
  const startAction = () => ({ action: "start_whitebox" }) as const
  const generate = () => {
    if (!editing || !valid) return
    if (!changed) return run(startAction())
    if (clears) setPending({ patch, start: true })
    else void save(patch, startAction())
  }
  useEffect(() => {
    if (!arrival?.measured || !arrival.asset || arrival.asset !== asset || handled.current === arrival) return
    handled.current = arrival
    if (!editing || !changed || !valid) return
    // The upload and the measurement finish on their own; this runs once both have landed in state.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (clears) setPending({ patch, start: false })
    else void save(patch)
  }, [arrival, asset, editing, changed, valid, clears, patch, save])
  useCommit(commit, current && part === "source", () => {
    if (!editing || !changed) return true
    if (!canSave) {
      form.current?.reportValidity()
      return false
    }
    if (clears) {
      setPending({ patch, start: false })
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
                    onChange={(asset) => {
                      update({ asset })
                      setArrival((now) => now && { ...now, asset })
                    }}
                    upload={upload}
                    disabled={!editing}
                    onFile={(file) => {
                      setArrival({ measured: false })
                      void probeSource(file).then((facts) => {
                        setDetected(facts)
                        if (facts) {
                          setTrim("0", String(fittingDuration(facts.seconds)))
                          update({ ratio: facts.ratio })
                        }
                        setArrival((now) => now && { ...now, measured: true })
                      })
                    }}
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
                        onChange={(event) => setTrim(event.target.value, duration)}
                        required
                      />
                    </label>
                    <label className={label}>
                      {t("trimDuration")}
                      <input
                        className={field}
                        type="number"
                        min={MIN_SEGMENT_SECONDS}
                        max={MAX_TEMPLATE_SECONDS}
                        step={1}
                        value={duration}
                        onChange={(event) => setTrim(start, event.target.value)}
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
                  {count > 1 && (
                    <>
                      <p className="text-n600 text-sm">{t("segments.trimHelp")}</p>
                      <div className="grid gap-3 sm:grid-cols-3">
                        {cuts.map((cut, index) => (
                          <label key={index} className={label}>
                            {t("segments.cutStart", { number: index + 2 })}
                            <input
                              className={field}
                              type="number"
                              min={0}
                              max={3600}
                              step={0.01}
                              value={cut}
                              required
                              onChange={(event) =>
                                update({
                                  cuts: cuts.map((value, number) =>
                                    number === index ? event.target.value : value,
                                  ),
                                })
                              }
                            />
                          </label>
                        ))}
                      </div>
                    </>
                  )}
                  {detected && (
                    <p role="status" className="text-n600 text-xs">
                      {t("sourceDetected", { seconds: Math.round(detected.seconds), ratio: detected.ratio })}
                    </p>
                  )}
                  {detected && asset && !trimValid && (
                    <p role="alert" className="text-dangerink text-sm">
                      {t("segments.cutError")}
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
                <label className={label}>
                  {t("whiteboxModel")}
                  <select
                    className={field}
                    value={model}
                    onChange={(event) =>
                      update({ model: event.target.value as (typeof WHITEBOX_MODELS)[number] })
                    }
                  >
                    <option value={WHITEBOX_MODELS[0]}>{t("whiteboxModelWan")}</option>
                    <option value={WHITEBOX_MODELS[1]}>{t("whiteboxModelH3")}</option>
                  </select>
                  <span className="text-n600 text-xs font-normal">{t("whiteboxModelHint")}</span>
                </label>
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
                    disabled={!editing || !valid}
                    onClick={generate}
                  >
                    <Busy on={doing(running, "start_whitebox")} text={t("waitSubmitting")}>
                      {t(whitebox ? "rerunWhitebox" : "generateWhitebox", {
                        model: whiteboxModelName(t, model),
                      })}
                    </Busy>
                  </button>
                </div>
              </Block>
            }
          />
        </fieldset>
      </form>
      <div hidden={part !== "whitebox"}>
        {savedCount > 1 ? (
          <SegmentWhiteboxes
            draft={draft}
            ready={reviewing && valid}
            editing={reviewing}
            run={run}
            running={running}
          />
        ) : whitebox ? (
          <WhiteboxReview
            key={whitebox.job_id}
            whitebox={whitebox}
            editing={reviewing}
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
          if (!pending || !editing) return
          if (pending.start) void save(pending.patch, startAction())
          else void save(pending.patch)
        }}
      />
    </div>
  )
}
