import { useWorkshopText } from "./text"
import { useState, type FormEvent } from "react"
import { useCategories } from "../api"
import { button, field, primary } from "../shared"
import { ConfirmArtifactClear, label, panel, SectionHeading, TextField, type StageProps } from "./fields"
import type { Direction, ImageNeed, Rules, SkeletonItem, SpeechWindow } from "./api"

const emptyRules: Rules = {
  action: "",
  speech: [],
  skeleton: [{ key: "", fact: "" }],
  core: "",
  directions: [],
  scope: "general",
  industry_hints: {},
  needs: { hero_image: "optional", product_image: "optional" },
}

type RowsEditorProps<T> = { value: T[]; change: (value: T[]) => void }

function SkeletonEditor({ value, change }: RowsEditorProps<SkeletonItem>) {
  const t = useWorkshopText()
  const edit = (index: number, patch: Partial<SkeletonItem>) =>
    change(value.map((row, offset) => (offset === index ? { ...row, ...patch } : row)))
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-2 font-medium">{t("skeleton")}</legend>
      {value.map((row, index) => (
        <div key={index} className="border-hair grid gap-2 rounded-lg border p-3 sm:grid-cols-2">
          <TextField
            name={t("skeletonKey")}
            value={row.key}
            onChange={(key) => edit(index, { key })}
            maxLength={64}
            required
          />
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
        onClick={() => change([...value, { key: "", fact: "" }])}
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
  const edit = (index: number, patch: Partial<Direction>) =>
    change(value.map((row, offset) => (offset === index ? { ...row, ...patch } : row)))
  return (
    <fieldset className="grid gap-3">
      <legend className="text-ink mb-2 font-medium">{t(industry ? "industryHints" : "directions")}</legend>
      {value.map((row, index) => (
        <div key={index} className="border-hair grid gap-2 rounded-lg border p-3 sm:grid-cols-2">
          <TextField
            name={t(industry ? "industryCode" : "directionName")}
            value={row.name}
            onChange={(name) => edit(index, { name })}
            required
          />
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

const imageRoles = ["hero_image", "product_image"] as const

function normalizedRules(rules: Rules, hints: Direction[]) {
  return {
    action: rules.action.trim(),
    core: rules.core.trim(),
    scope: rules.scope.trim(),
    needs: rules.needs,
    directions: rules.directions.map(({ name, example }) => ({ name: name.trim(), example: example.trim() })),
    industry_hints: Object.fromEntries(
      hints
        .map(({ name, example }) => [name.trim(), example.trim()])
        .sort(([left], [right]) => left.localeCompare(right)),
    ),
    speech: rules.speech.map(({ from_sec, to_sec, speaker, chars }) => ({
      from_sec,
      to_sec,
      speaker: speaker.trim(),
      ...(chars ? { chars } : {}),
    })),
    skeleton: rules.skeleton.map(({ key, fact, physical, max_chars }) => ({
      key: key.trim(),
      fact: fact.trim(),
      ...(physical?.trim() ? { physical: physical.trim() } : {}),
      ...(key.trim() === "speech" && max_chars ? { max_chars } : {}),
    })),
  }
}

function ruleHints(rules?: Rules | null) {
  return Object.entries(rules?.industry_hints ?? {}).map(([name, example]) => ({ name, example }))
}

export function RulesStage({ draft, busy, save, run }: StageProps) {
  const t = useWorkshopText()
  const categories = useCategories()
  const industries = categories.data?.industries ?? []
  const [rules, setRules] = useState(draft.rules ?? emptyRules)
  const [hints, setHints] = useState(() => ruleHints(draft.rules))
  const [showDetails, setShowDetails] = useState(false)
  const [pending, setPending] = useState<{ rules: Rules } | "redraft" | null>(null)
  const editing = draft.status === "draft" && !draft.active && !busy && draft.whitebox?.approved === true
  const hasSamples = draft.samples.some((sample) => sample.asset_id)
  const prepared = normalizedRules(rules, hints)
  const changed =
    !draft.rules ||
    JSON.stringify(prepared) !== JSON.stringify(normalizedRules(draft.rules, ruleHints(draft.rules)))
  const change = (patch: Partial<Rules>) => setRules((current) => ({ ...current, ...patch }))
  const updateRules = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!editing || !changed) return
    if (hasSamples) setPending({ rules: prepared })
    else void save({ rules: prepared })
  }
  const redraft = () => {
    if (hasSamples) setPending("redraft")
    else run({ action: "draft_rules" })
  }

  return (
    <section className={panel}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <SectionHeading>{t("steps.rules")}</SectionHeading>
        <button type="button" className={button} disabled={!editing} onClick={redraft}>
          {t(draft.rules ? "redraftRules" : "draftRules")}
        </button>
      </div>
      {!draft.whitebox?.approved && <p className="text-n600 mt-3 text-sm">{t("needWhiteboxApproval")}</p>}
      <form onSubmit={updateRules} className="mt-4 grid gap-4">
        <fieldset disabled={!editing} className="grid min-w-0 gap-4">
          <TextField
            name={t("actionDescription")}
            value={rules.action}
            onChange={(action) => change({ action })}
            required
            rows={3}
          />
          <TextField
            name={t("storyCore")}
            value={rules.core}
            onChange={(core) => change({ core })}
            required
            rows={3}
          />
          <SkeletonEditor value={rules.skeleton} change={(skeleton) => change({ skeleton })} />
          <div className="grid gap-3 sm:grid-cols-3">
            <label className={label}>
              {t("scope")}
              <select
                className={field}
                value={rules.scope}
                onChange={(event) => change({ scope: event.target.value })}
              >
                <option value="general">{t("generalScope")}</option>
                {rules.scope !== "general" && !industries.some((item) => item.id === rules.scope) && (
                  <option value={rules.scope}>{rules.scope}</option>
                )}
                {industries.map(({ id, label }) => (
                  <option key={id} value={id}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            {imageRoles.map((role) => (
              <label key={role} className={label}>
                {t(role === "hero_image" ? "heroImage" : "productImage")}
                <select
                  className={field}
                  value={rules.needs[role]}
                  onChange={(event) =>
                    change({ needs: { ...rules.needs, [role]: event.target.value as ImageNeed } })
                  }
                >
                  <option value="optional">{t("optional")}</option>
                  <option value="required">{t("required")}</option>
                </select>
              </label>
            ))}
          </div>
          <button
            type="button"
            aria-expanded={showDetails}
            className={`${button} justify-self-start`}
            onClick={() => setShowDetails((previous) => !previous)}
          >
            {t(showDetails ? "hideRuleDetails" : "showRuleDetails")}
          </button>
          {showDetails && (
            <div className="grid gap-4">
              <SpeechEditor
                value={rules.speech}
                duration={draft.duration_sec ?? 15}
                change={(speech) => change({ speech })}
              />
              <DirectionEditor value={rules.directions} change={(directions) => change({ directions })} />
              <DirectionEditor value={hints} change={setHints} industry />
            </div>
          )}
        </fieldset>
        <button type="submit" className={`${primary} justify-self-start`} disabled={!editing}>
          {t("saveRules")}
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
