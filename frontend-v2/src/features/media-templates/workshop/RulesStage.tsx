import { useChatTarget } from "./ChatPanel"
import { sampleImageRole, useWorkshopText } from "./text"
import { useRef, useState, type FormEvent } from "react"
import { button, field } from "../shared"
import {
  Busy,
  doing,
  Columns,
  Block,
  ConfirmArtifactClear,
  label,
  StageHead,
  TextField,
  useCommit,
  type StageProps,
} from "./fields"
import { useCategories } from "../api"
import { RewriteButton } from "./AssistPanel"
import {
  SEGMENT_SECONDS,
  segmentSeconds,
  segmentCount,
  whiteboxesReady,
  type Direction,
  type ImageNeed,
  type Rules,
  type SegmentRules,
  type SkeletonItem,
  type SpeechWindow,
} from "./api"

const emptyRules: Rules = {
  action: "",
  speech: [],
  skeleton: [],
  core: "",
  directions: [],
  scope: "general",
  industry_hints: {},
  needs: { hero_image: "optional", product_image: "optional" },
}

type RowsEditorProps<T> = { value: T[]; change: (value: T[]) => void }

function nextPointKey(occupied: Iterable<string>) {
  const keys = new Set(occupied)
  let index = 1
  while (keys.has(`k${index}`)) index += 1
  return `k${index}`
}

function SkeletonEditor({
  value,
  change,
  add,
  draftId,
  count,
}: RowsEditorProps<SkeletonItem> & { add: () => void; draftId: string; count: number }) {
  const t = useWorkshopText()
  const edit = (index: number, patch: Partial<SkeletonItem>) =>
    change(value.map((row, offset) => (offset === index ? { ...row, ...patch } : row)))
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-2 font-medium">{t("skeleton")}</legend>
      <p className="text-n600 text-sm">{t("skeletonHelp")}</p>
      {value.map((row, index) => (
        <div key={row.key} className="border-hair grid gap-2 rounded-lg border p-3 sm:grid-cols-2">
          <TextField
            name={t("skeletonFact")}
            value={row.fact}
            onChange={(fact) => edit(index, { fact })}
            required
          />
          <TextField
            name={t("physicalLimit")}
            value={row.physical ?? ""}
            onChange={(physical) => edit(index, { physical })}
          />
          {count > 1 && (
            <label className={label}>
              {t("segments.pointScope")}
              <select
                className={field}
                value={row.segment ?? ""}
                onChange={(event) => edit(index, { segment: Number(event.target.value) || undefined })}
              >
                <option value="">{t("segments.whole")}</option>
                {Array.from({ length: count }, (_, offset) => (
                  <option value={offset + 1} key={offset}>
                    {t("segments.number", { number: offset + 1 })}
                  </option>
                ))}
              </select>
            </label>
          )}
          {row.key === "speech" && (
            <label className={label}>
              {t("maxChars")}
              <input
                type="number"
                min={1}
                step={1}
                className={field}
                value={row.max_chars ?? ""}
                onChange={(event) => edit(index, { max_chars: Number(event.target.value) || undefined })}
              />
            </label>
          )}
          <RewriteButton
            draftId={draftId}
            part="point"
            current={row.fact}
            disabled={false}
            apply={(fact) => typeof fact === "string" && edit(index, { fact })}
          />
          <button
            type="button"
            className={`${button} justify-self-start`}
            disabled={value.length <= 1}
            onClick={() => change(value.filter((_, offset) => offset !== index))}
          >
            {t("remove")}
          </button>
        </div>
      ))}
      <button
        type="button"
        className={`${button} justify-self-start`}
        disabled={value.length >= 64}
        onClick={add}
      >
        {t("addSkeleton")}
      </button>
    </fieldset>
  )
}

function SpeechEditor({ value, change, duration }: RowsEditorProps<SpeechWindow> & { duration: number }) {
  const t = useWorkshopText()
  const edit = (index: number, patch: Partial<SpeechWindow>) =>
    change(value.map((row, offset) => (offset === index ? { ...row, ...patch } : row)))
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-2 font-medium">{t("speechWindows")}</legend>
      {value.map((row, index) => (
        <div key={index} className="border-hair grid gap-2 rounded-lg border p-3 sm:grid-cols-2">
          <label className={label}>
            {t("speechFrom")}
            <input
              type="number"
              min={0}
              max={duration}
              step={0.01}
              value={row.from_sec}
              onChange={(event) => edit(index, { from_sec: Number(event.target.value) })}
              className={field}
              required
            />
          </label>
          <label className={label}>
            {t("speechTo")}
            <input
              type="number"
              min={0.01}
              max={duration}
              step={0.01}
              value={row.to_sec}
              onChange={(event) => edit(index, { to_sec: Number(event.target.value) })}
              className={field}
              required
            />
          </label>
          <TextField
            name={t("speaker")}
            value={row.speaker}
            onChange={(speaker) => edit(index, { speaker })}
            required
          />
          <label className={label}>
            {t("maxChars")}
            <input
              type="number"
              min={1}
              step={1}
              value={row.chars ?? ""}
              onChange={(event) => edit(index, { chars: Number(event.target.value) || undefined })}
              className={field}
            />
          </label>
          <button
            type="button"
            className={`${button} justify-self-start`}
            onClick={() => change(value.filter((_, offset) => offset !== index))}
          >
            {t("remove")}
          </button>
        </div>
      ))}
      <button
        type="button"
        className={`${button} justify-self-start`}
        disabled={value.length >= 32}
        onClick={() => change([...value, { from_sec: 0, to_sec: duration, speaker: "" }])}
      >
        {t("addSpeech")}
      </button>
    </fieldset>
  )
}

function DirectionEditor({ value, change, industry }: RowsEditorProps<Direction> & { industry?: boolean }) {
  const t = useWorkshopText()
  const categories = useCategories()
  const industries = industry ? (categories.data?.industries ?? []).map(({ label }) => label) : []
  const edit = (index: number, patch: Partial<Direction>) =>
    change(value.map((row, offset) => (offset === index ? { ...row, ...patch } : row)))
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-1 font-medium">{t(industry ? "industryHints" : "directions")}</legend>
      <p className="text-n600 text-sm">{t(industry ? "industryHintsHelp" : "directionsHelp")}</p>
      {value.map((row, index) => (
        <div key={index} className="border-hair grid gap-2 rounded-lg border p-3 sm:grid-cols-2">
          {industry ? (
            <label className={label}>
              {t("industryCode")}
              <select
                className={field}
                value={row.name}
                onChange={(event) => edit(index, { name: event.target.value })}
                required
              >
                <option value="">{t("chooseIndustry")}</option>
                {row.name && !industries.includes(row.name) && <option value={row.name}>{row.name}</option>}
                {industries.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
          ) : (
            <TextField
              name={t("directionName")}
              value={row.name}
              onChange={(name) => edit(index, { name })}
              required
            />
          )}
          <TextField
            name={t("directionExample")}
            value={row.example}
            onChange={(example) => edit(index, { example })}
            required
          />
          <button
            type="button"
            className={`${button} justify-self-start`}
            onClick={() => change(value.filter((_, offset) => offset !== index))}
          >
            {t("remove")}
          </button>
        </div>
      ))}
      <button
        type="button"
        className={`${button} justify-self-start`}
        disabled={value.length >= 32}
        onClick={() => change([...value, { name: "", example: "" }])}
      >
        {t(industry ? "addIndustryHint" : "addDirection")}
      </button>
    </fieldset>
  )
}

const builtInImages = ["hero_image", "product_image"]
const maxImages = 8

/** The reference pictures this template takes: none, one, or several people and objects. */
function ImageNeedsEditor({
  needs,
  names,
  change,
}: {
  needs: Record<string, ImageNeed>
  names: Record<string, string>
  change: (needs: Record<string, ImageNeed>, names: Record<string, string>) => void
}) {
  const t = useWorkshopText()
  const keys = Object.keys(needs)
  const without = (key: string, from: Record<string, string>) =>
    Object.fromEntries(Object.entries(from).filter(([name]) => name !== key))
  const add = () => {
    let next = 1
    while (`image_${next}` in needs) next += 1
    change({ ...needs, [`image_${next}`]: "optional" }, { ...names, [`image_${next}`]: "" })
  }
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-1 font-medium">{t("imageNeeds")}</legend>
      <p className="text-n600 text-sm">{t("imageNeedsHelp")}</p>
      {!keys.length && <p className="text-n600 text-sm">{t("imageNeedsNone")}</p>}
      {keys.map((key, index) => (
        <div
          key={key}
          className="border-hair grid items-end gap-2 rounded-lg border p-3 sm:grid-cols-[1fr_8rem_auto]"
        >
          <TextField
            name={t("imageNeedName", { number: index + 1 })}
            value={names[key] ?? (builtInImages.includes(key) ? sampleImageRole(t, key) : "")}
            onChange={(name) => change(needs, { ...names, [key]: name })}
            required
          />
          <label className={label}>
            {t("imageNeedRequirement")}
            <select
              className={field}
              value={needs[key]}
              onChange={(event) => change({ ...needs, [key]: event.target.value as ImageNeed }, names)}
            >
              <option value="optional">{t("optional")}</option>
              <option value="required">{t("required")}</option>
            </select>
          </label>
          <button
            type="button"
            className={button}
            aria-label={t("imageNeedRemove", { number: index + 1 })}
            onClick={() =>
              change(
                Object.fromEntries(Object.entries(needs).filter(([name]) => name !== key)) as Record<
                  string,
                  ImageNeed
                >,
                without(key, names),
              )
            }
          >
            {t("remove")}
          </button>
        </div>
      ))}
      {keys.length < maxImages && (
        <button type="button" className={`${button} justify-self-start`} onClick={add}>
          {t("imageNeedAdd")}
        </button>
      )}
    </fieldset>
  )
}

function normalizedSpeech(speech: SpeechWindow[]) {
  return speech.map(({ from_sec, to_sec, speaker, chars }) => ({
    from_sec,
    to_sec,
    speaker: speaker.trim(),
    ...(chars ? { chars } : {}),
  }))
}

function normalizedRules(rules: Rules, hints: Direction[]) {
  return {
    action: rules.action.trim(),
    core: rules.core.trim(),
    scope: rules.scope.trim(),
    needs: rules.needs,
    need_names: Object.fromEntries(
      Object.entries(rules.need_names ?? {})
        .map(([key, name]) => [key, name.trim()])
        .filter(([key, name]) => key in rules.needs && name),
    ),
    directions: rules.directions.map(({ name, example }) => ({ name: name.trim(), example: example.trim() })),
    industry_hints: Object.fromEntries(
      hints
        .map(({ name, example }) => [name.trim(), example.trim()])
        .sort(([left], [right]) => left.localeCompare(right)),
    ),
    speech: normalizedSpeech(rules.speech),
    ...(rules.segments?.length
      ? {
          segments: rules.segments.map((part) => ({
            action: part.action.trim(),
            speech: normalizedSpeech(part.speech),
          })),
        }
      : {}),
    skeleton: rules.skeleton.map(({ key, fact, physical, max_chars, segment }) => ({
      key,
      fact: fact.trim(),
      ...(physical?.trim() ? { physical: physical.trim() } : {}),
      ...(key === "speech" && max_chars ? { max_chars } : {}),
      ...(segment ? { segment } : {}),
    })),
  }
}

function ruleHints(rules?: Rules | null) {
  return Object.entries(rules?.industry_hints ?? {}).map(([name, example]) => ({ name, example }))
}

export function RulesStage({ draft, busy, save, run, commit, current, saving, running }: StageProps) {
  const t = useWorkshopText()
  const reservedKeys = [
    ...(draft.rules?.skeleton.map(({ key }) => key) ?? []),
    ...draft.sample_plans.flatMap(({ mapping, segments }) => [
      ...Object.keys(mapping),
      ...(segments?.flatMap((part) => Object.keys(part.mapping)) ?? []),
    ]),
  ]
  const count = segmentCount(draft.duration_sec)
  const multi = count > 1
  const [rules, setRules] = useState<Rules>(() => {
    if (draft.rules) return draft.rules
    const segments = multi ? Array.from({ length: count }, () => ({ action: "", speech: [] })) : undefined
    return { ...emptyRules, segments, skeleton: [{ key: nextPointKey(reservedKeys), fact: "" }] }
  })
  const [hints, setHints] = useState(() => ruleHints(draft.rules))
  const [showDetails, setShowDetails] = useState(false)
  // Which blocks the assistant just changed; a block it left as it was keeps no "just filled" mark.
  const [fresh, setFresh] = useState({ keep: false, adapt: false, fixed: false })
  const [pending, setPending] = useState<{ rules: Rules } | "redraft" | null>(null)
  const ready = whiteboxesReady(draft)
  const editing = draft.status === "draft" && !draft.active && !busy && ready
  const hasSamples = draft.samples.some((sample) => sample.asset_id)
  const prepared = normalizedRules(rules, hints)
  const changed =
    !draft.rules ||
    JSON.stringify(prepared) !== JSON.stringify(normalizedRules(draft.rules, ruleHints(draft.rules)))
  useChatTarget(
    "rules",
    // The assistant writes template-wide fields; each segment's own notes are kept as they are.
    editing
      ? {
          read: () => prepared,
          fill: (filled) => {
            const before = normalizedRules(rules, hints)
            const after = normalizedRules(filled, ruleHints(filled))
            const differs = (...keys: (keyof Rules)[]) =>
              keys.some((key) => JSON.stringify(before[key]) !== JSON.stringify(after[key]))
            setRules(filled)
            setHints(ruleHints(filled))
            const fixed = differs("action", "speech", "segments")
            setFresh({
              keep: differs("core", "skeleton"),
              adapt: differs("directions", "industry_hints", "needs", "need_names"),
              fixed,
            })
            if (fixed && filled.speech.length) setShowDetails(true)
          },
        }
      : null,
  )
  const change = (patch: Partial<Rules>) => setRules((current) => ({ ...current, ...patch }))
  const changePart = (index: number, patch: Partial<SegmentRules>) =>
    setRules((current) => ({
      ...current,
      segments: current.segments?.map((part, offset) => (offset === index ? { ...part, ...patch } : part)),
    }))
  const addPoint = () =>
    setRules((current) => ({
      ...current,
      skeleton: [
        ...current.skeleton,
        { key: nextPointKey([...reservedKeys, ...current.skeleton.map(({ key }) => key)]), fact: "" },
      ],
    }))
  const updateRules = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!editing || !changed) return
    if (hasSamples) setPending({ rules: prepared })
    else void save({ rules: prepared })
  }
  const form = useRef<HTMLFormElement>(null)
  useCommit(commit, current, () => {
    if (!editing || !changed) return true
    if (!form.current?.reportValidity()) return false
    if (hasSamples) {
      setPending({ rules: prepared })
      return false
    }
    return save({ rules: prepared })
  })
  const redraft = () => {
    if (hasSamples) setPending("redraft")
    else run({ action: "draft_rules" })
  }

  return (
    <section className="grid gap-4">
      <StageHead
        title={t("steps.rules")}
        hint={t("stageRulesHint")}
        aside={
          !multi && (
            <button type="button" className={button} disabled={!editing} onClick={redraft}>
              <Busy on={doing(running, "draft_rules")} text={t("waitSubmitting")}>
                {t(draft.rules ? "redraftRules" : "draftRules")}
              </Busy>
            </button>
          )
        }
      />
      {!ready && <p className="text-n600 text-sm">{t("needWhiteboxApproval")}</p>}
      <form ref={form} onSubmit={updateRules} className="grid gap-4">
        <fieldset disabled={!editing} className="min-w-0">
          <Columns
            left={
              <Block assisted fresh={fresh.keep} title={t("blockRulesKeep")} hint={t("blockRulesKeepHint")}>
                <TextField
                  name={t("storyCore")}
                  value={rules.core}
                  onChange={(core) => change({ core })}
                  required
                  rows={3}
                />
                <RewriteButton
                  draftId={draft.id}
                  part="core"
                  current={rules.core}
                  disabled={!editing}
                  apply={(core) => typeof core === "string" && change({ core })}
                />
                <SkeletonEditor
                  value={rules.skeleton}
                  change={(skeleton) => change({ skeleton })}
                  add={addPoint}
                  draftId={draft.id}
                  count={count}
                />
              </Block>
            }
            right={
              <>
                <Block
                  assisted
                  fresh={fresh.adapt}
                  title={t("blockRulesAdapt")}
                  hint={t("blockRulesAdaptHint")}
                >
                  <DirectionEditor value={rules.directions} change={(directions) => change({ directions })} />
                  <DirectionEditor value={hints} change={setHints} industry />
                  <ImageNeedsEditor
                    needs={rules.needs}
                    names={rules.need_names ?? {}}
                    change={(needs, need_names) => change({ needs, need_names })}
                  />
                </Block>
                <Block
                  assisted
                  fresh={fresh.fixed}
                  title={t("blockRulesFixed")}
                  hint={t("blockRulesFixedHint")}
                  aside={
                    !multi && (
                      <button
                        type="button"
                        aria-expanded={showDetails}
                        className={`${button} min-h-8 px-3 text-xs`}
                        onClick={() => setShowDetails((previous) => !previous)}
                      >
                        {t(showDetails ? "hideRuleDetails" : "showRuleDetails")}
                      </button>
                    )
                  }
                >
                  {multi ? (
                    rules.segments?.map((part, index) => (
                      <fieldset className="border-hair grid gap-3 rounded-lg border p-3" key={index}>
                        <legend className="text-ink text-sm font-medium">
                          {t("segments.number", { number: index + 1 })}
                        </legend>
                        <TextField
                          name={t("actionDescription")}
                          value={part.action}
                          onChange={(action) => changePart(index, { action })}
                          rows={3}
                        />
                        <SpeechEditor
                          value={part.speech}
                          duration={segmentSeconds(draft.duration_sec)[index] ?? SEGMENT_SECONDS}
                          change={(speech) => changePart(index, { speech })}
                        />
                      </fieldset>
                    ))
                  ) : (
                    <>
                      <TextField
                        name={t("actionDescription")}
                        value={rules.action}
                        onChange={(action) => change({ action })}
                        rows={3}
                      />
                      {showDetails && (
                        <SpeechEditor
                          value={rules.speech}
                          duration={draft.duration_sec ?? 15}
                          change={(speech) => change({ speech })}
                        />
                      )}
                    </>
                  )}
                </Block>
              </>
            }
          />
        </fieldset>
        <button type="submit" className={`${button} justify-self-start`} disabled={!editing}>
          <Busy on={saving} text={t("waitSaving")}>
            {t("saveRules")}
          </Busy>
        </button>
      </form>
      <ConfirmArtifactClear
        notice={pending ? t("clearRuleArtifacts") : null}
        cancel={() => setPending(null)}
        confirm={() => {
          setPending(null)
          if (!editing || !pending) return
          if (pending === "redraft") run({ action: "draft_rules" })
          else void save(pending)
        }}
      />
    </section>
  )
}
