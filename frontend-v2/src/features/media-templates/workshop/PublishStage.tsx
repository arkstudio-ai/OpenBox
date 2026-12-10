import { useWorkshopText } from "./text"
import { useState, type FormEvent } from "react"
import { useCategories } from "../api"
import type { Draft } from "./api"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { HANDHELD_SHAPES, type HandheldShape } from "../motion-filters"
import { button, field, primary, useMediaText } from "../shared"
import { label, panel, SectionHeading, TextField, type StageProps } from "./fields"

function eligibleForReview(draft: Draft, approved: number) {
  const count = draft.sample_plans.length
  return Boolean(
    draft.scene &&
    draft.rules &&
    draft.whitebox?.approved &&
    count >= 2 &&
    approved === count &&
    draft.can_submit !== false,
  )
}

export function PublishStage({ draft, busy, save, run }: StageProps) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const message = useApiErrorMessage()
  const categories = useCategories()
  const scenes = categories.data?.entries.find((item) => item.id === "video")?.scenes
  const industryOptions = categories.data?.industries
  const [title, setTitle] = useState(draft.title)
  const [scene, setScene] = useState(draft.scene ?? "")
  const [industries, setIndustries] = useState(draft.industries)
  const [shape, setShape] = useState<HandheldShape | "">(draft.handheld_shape ?? "")
  const [tags, setTags] = useState(draft.tags.join(", "))
  const editing = draft.status === "draft" && !draft.active && !busy
  const changeIndustry = (id: string, checked: boolean) =>
    setIndustries((current) => (checked ? [...current, id] : current.filter((value) => value !== id)))
  const parsedTags = [
    ...new Set(
      tags
        .split(/[,，、\n]/)
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  ]
  const changed =
    title.trim() !== draft.title ||
    scene !== (draft.scene ?? "") ||
    shape !== (draft.handheld_shape ?? "") ||
    JSON.stringify(industries) !== JSON.stringify(draft.industries) ||
    JSON.stringify(parsedTags) !== JSON.stringify(draft.tags)
  const approved = draft.sample_plans.filter((plan) =>
    draft.samples.some((sample) => sample.sample_id === plan.id && sample.approved),
  ).length
  const ready = editing && !changed && eligibleForReview(draft, approved)
  const persist = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (editing && changed) {
      void save({ title: title.trim(), scene, industries, tags: parsedTags, handheld_shape: shape || null })
    }
  }
  return (
    <section className={panel}>
      <SectionHeading>{t("steps.submit")}</SectionHeading>
      <form onSubmit={persist} className="mt-4 grid gap-4">
        <fieldset disabled={!editing} className="grid gap-4">
          <TextField name={t("draftTitle")} value={title} onChange={setTitle} required maxLength={120} />
          <label className={label}>
            {t("category")}
            <select
              className={field}
              value={scene}
              onChange={(event) => setScene(event.target.value)}
              required
            >
              <option value="">{t("chooseCategory")}</option>
              {scenes?.map(({ id, label }) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          {!!industryOptions?.length && (
            <fieldset className="grid gap-2">
              <legend className="text-n700 mb-1 text-sm font-medium">{t("industries")}</legend>
              <div className="flex flex-wrap gap-x-4 gap-y-2">
                {industryOptions.map(({ id, label }) => (
                  <label className="flex items-center gap-2 text-sm" key={id}>
                    <input
                      type="checkbox"
                      checked={industries.includes(id)}
                      onChange={(event) => changeIndustry(id, event.target.checked)}
                    />
                    {label}
                  </label>
                ))}
              </div>
            </fieldset>
          )}
          <label className={label}>
            {tx("motion.filters.handheld_shape")}
            <select
              className={field}
              value={shape}
              onChange={(event) => setShape(event.target.value as HandheldShape | "")}
            >
              <option value="">{t("shapeUnspecified")}</option>
              {HANDHELD_SHAPES.map((value) => (
                <option key={value} value={value}>
                  {tx(`motion.filters.shape.${value}`)}
                </option>
              ))}
            </select>
          </label>
          <TextField name={t("tags")} value={tags} onChange={setTags} maxLength={1000} />
        </fieldset>
        {categories.error && (
          <p role="alert" className="text-dangerink text-sm">
            {message(categories.error)}
          </p>
        )}
        <p role="status" className="text-n600 text-sm">
          {t("sampleApprovalCount", { approved, total: draft.sample_plans.length })}
        </p>
        {draft.status === "draft" && (
          <div className="flex flex-wrap gap-2">
            <button type="submit" className={button} disabled={!editing || !changed || !scene}>
              {t("saveClassification")}
            </button>
            <button
              type="button"
              className={primary}
              disabled={!ready}
              onClick={() => run({ action: "submit" })}
            >
              {t("submitReview")}
            </button>
          </div>
        )}
        {draft.status === "pending" && (
          <button
            type="button"
            className={`${button} justify-self-start`}
            disabled={busy}
            onClick={() => run({ action: "withdraw" })}
          >
            {t("withdraw")}
          </button>
        )}
        {(draft.status === "listed" || draft.status === "rejected" || draft.status === "withdrawn") && (
          <button
            type="button"
            className={`${primary} justify-self-start`}
            disabled={busy}
            onClick={() => run({ action: "reopen" })}
          >
            {t("reopen")}
          </button>
        )}
      </form>
    </section>
  )
}
