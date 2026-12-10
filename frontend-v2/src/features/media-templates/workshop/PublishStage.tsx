import { useWorkshopErrorMessage, useWorkshopText } from "./text"
import { useState, type FormEvent } from "react"
import { useCategories } from "../api"
import type { Draft } from "./api"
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
  const message = useWorkshopErrorMessage()
  const categories = useCategories()
  const scenes = categories.data?.entries.find((item) => item.id === "video")?.scenes
  const scope = draft.rules?.scope ?? "general"
  const industry = categories.data?.industries?.find(({ id }) => id === scope)
  const invalidScope = scope !== "general" && categories.isSuccess && !industry
  const [title, setTitle] = useState(draft.title)
  const [scene, setScene] = useState(draft.scene ?? "")
  const [shape, setShape] = useState<HandheldShape | "">(draft.handheld_shape ?? "")
  const [tags, setTags] = useState(draft.tags.join(", "))
  const editing = draft.status === "draft" && !draft.active && !busy
  const industries = scope === "general" ? [] : [scope]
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
  const ready = editing && !changed && !invalidScope && eligibleForReview(draft, approved)
  const persist = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (editing && changed && !invalidScope) {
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
          <p className="text-n700 text-sm">
            {t("industryFromRules", {
              industry: scope === "general" ? t("generalScope") : (industry?.label ?? scope),
            })}
          </p>
          {invalidScope && (
            <p role="alert" className="text-dangerink text-sm">
              {t("invalidIndustryScope")}
            </p>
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
            <button
              type="submit"
              className={button}
              disabled={!editing || !changed || !scene || invalidScope}
            >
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
