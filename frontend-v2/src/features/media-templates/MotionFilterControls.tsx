import { useState, type FormEvent } from "react"
import { button, field, primary, useMediaText } from "./shared"
import { HANDHELD_SHAPES, IMAGE_REQUIREMENTS, MOTION_RATIOS, type MotionCriteria } from "./motion-filters"

type Scalar = Exclude<keyof MotionCriteria, "tags">
type Options = { value: string; label: string }[]
const label = "text-n700 grid min-w-0 gap-1.5 text-sm"

export function MotionModeSelect({ motion, change }: { motion: boolean; change: (value: boolean) => void }) {
  const { tx: t } = useMediaText()
  return (
    <label className={`${label} w-60 max-w-full`}>
      {t("motion.filters.mode")}
      <select
        className={field}
        value={motion ? "motion" : ""}
        onChange={(event) => change(event.target.value === "motion")}
      >
        <option value="">{t("motion.filters.allModes")}</option>
        <option value="motion">{t("motion.title")}</option>
      </select>
    </label>
  )
}

function FilterSelect({
  name,
  title,
  options,
  value,
  change,
}: {
  name: Scalar
  title: string
  options: Options
  value?: string
  change: (name: Scalar, value: string) => void
}) {
  const { tx: t } = useMediaText()
  const any = t("motion.filters.any")
  return (
    <label className={label}>
      {title}
      <select className={field} value={value ?? ""} onChange={(event) => change(name, event.target.value)}>
        <option value="">{any}</option>
        {options.map((choice) => (
          <option key={choice.value} value={choice.value}>
            {choice.label}
          </option>
        ))}
      </select>
    </label>
  )
}

export function MotionFilterControls({
  applied,
  apply,
}: {
  applied: MotionCriteria
  apply: (criteria: MotionCriteria) => void
}) {
  const { tx: t } = useMediaText()
  const [draft, setDraft] = useState(applied)
  const [tags, setTags] = useState(applied.tags?.join(", ") ?? "")
  const [invalidTags, setInvalidTags] = useState(false)
  const change = (name: Scalar, value: string) => setDraft((current) => ({ ...current, [name]: value }))
  const reset = () => {
    setDraft({})
    setTags("")
    setInvalidTags(false)
    apply({})
  }
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const values = [
      ...new Set(
        tags
          .split(/[,，、\n]/u)
          .map((tag) => tag.trim())
          .filter(Boolean),
      ),
    ]
    if (values.length > 16 || values.some((value) => Array.from(value).length > 32)) {
      setInvalidTags(true)
      return
    }
    setTags(values.join(", "))
    apply({ ...draft, tags: values })
  }

  const options: Record<Exclude<Scalar, "duration_sec">, Options> = {
    aspect_ratio: MOTION_RATIOS.map((value) => ({ value, label: value })),
    has_dialogue: [
      { value: "true", label: t("motion.filters.dialogueYes") },
      { value: "false", label: t("motion.filters.dialogueNo") },
    ],
    hero_image: IMAGE_REQUIREMENTS.map((value) => ({ value, label: t(`motion.filters.${value}`) })),
    product_image: IMAGE_REQUIREMENTS.map((value) => ({ value, label: t(`motion.filters.${value}`) })),
    handheld_shape: HANDHELD_SHAPES.map((value) => ({ value, label: t(`motion.filters.shape.${value}`) })),
  }

  return (
    <form
      onSubmit={submit}
      aria-label={t("motion.filters.label")}
      className="border-hair bg-card grid gap-3 rounded-xl border p-4 sm:grid-cols-2 lg:grid-cols-3"
    >
      {(Object.keys(options) as Array<keyof typeof options>).map((key) => (
        <FilterSelect
          key={key}
          name={key}
          title={t(`motion.filters.${key}`)}
          options={options[key]}
          value={draft[key]}
          change={change}
        />
      ))}
      <label className={label}>
        {t("motion.filters.duration_sec")}
        <input
          className={field}
          type="number"
          min={4}
          max={15}
          step={1}
          value={draft.duration_sec ?? ""}
          onChange={(event) => change("duration_sec", event.target.value)}
        />
      </label>
      <label className={`${label} sm:col-span-2 lg:col-span-3`}>
        {t("motion.filters.tags")}
        <input
          className={field}
          value={tags}
          maxLength={600}
          onChange={(event) => {
            setTags(event.target.value)
            setInvalidTags(false)
          }}
        />
      </label>
      {invalidTags && (
        <p className="text-dangerink text-sm sm:col-span-2 lg:col-span-3" role="alert">
          {t("motion.filters.tagLimits")}
        </p>
      )}
      <div className="flex flex-wrap justify-end gap-2 sm:col-span-2 lg:col-span-3">
        <button type="button" className={button} onClick={reset}>
          {t("motion.filters.reset")}
        </button>
        <button type="submit" className={primary}>
          {t("motion.filters.apply")}
        </button>
      </div>
    </form>
  )
}
