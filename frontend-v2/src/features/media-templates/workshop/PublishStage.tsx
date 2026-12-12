import { whiteboxesReady } from "./api"
import { useWorkshopErrorMessage, useWorkshopText } from "./text"
import { SuggestPublish } from "./AssistPanel"
import { useState, type FormEvent } from "react"
import { useCategories } from "../api"
import type { Draft } from "./api"
import { HANDHELD_SHAPES, type HandheldShape } from "../motion-filters"
import { button, field, IndustryPicker, primary, ScenePicker, scenesOf, useMediaText } from "../shared"
import { Check, Circle } from "lucide-react"
import { Busy, doing, Columns, Block, label, StageHead, TextField, type StageProps } from "./fields"

function eligibleForReview(draft: Draft, approved: number) {
  const count = draft.sample_plans.length
  return Boolean(
    scenesOf(draft).length &&
    draft.rules &&
    whiteboxesReady(draft) &&
    count >= 2 &&
    approved === count &&
    draft.can_submit !== false,
  )
}

export function PublishStage({ draft, busy, save, run, saving, running }: StageProps) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const message = useWorkshopErrorMessage()
  const categories = useCategories()
  const scenes = categories.data?.entries.find((item) => item.id === "video")?.scenes
  const options = categories.data?.industries ?? []
  // Drafts saved before industries were chosen here carried one industry in the rules.
  const scope = draft.rules?.scope ?? "general"
  const filed = draft.industries.length || scope === "general" ? draft.industries : [scope]
  const [industries, setIndustries] = useState(filed)
  const invalidScope =
    categories.isSuccess && industries.some((id) => !options.some((item) => item.id === id))
  const [title, setTitle] = useState(draft.title)
  const [chosen, setChosen] = useState(scenesOf(draft))
  const [shape, setShape] = useState<HandheldShape | "">(draft.handheld_shape ?? "")
  const [tags, setTags] = useState(draft.tags.join(", "))
  const editing = draft.status === "draft" && !draft.active && !busy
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
    chosen.join() !== scenesOf(draft).join() ||
    shape !== (draft.handheld_shape ?? "") ||
    JSON.stringify(industries) !== JSON.stringify(draft.industries) ||
    JSON.stringify(parsedTags) !== JSON.stringify(draft.tags)
  const approved = draft.sample_plans.filter((plan) =>
    draft.samples.some((sample) => sample.sample_id === plan.id && sample.approved),
  ).length
  const ready = editing && !changed && !invalidScope && eligibleForReview(draft, approved)
  const total = draft.sample_plans.length
  const checks: [string, boolean][] = [
    [t("checkWhitebox"), whiteboxesReady(draft)],
    [t("checkRules"), !!draft.rules],
    [t("checkSamples"), total >= 2 && approved === total],
    [t("checkClassify"), chosen.length > 0 && !changed],
  ]
  const persist = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (editing && changed && !invalidScope) {
      void save({
        title: title.trim(),
        scenes: chosen,
        industries,
        tags: parsedTags,
        handheld_shape: shape || null,
      })
    }
  }
  return (
    <section className="grid gap-4">
      <StageHead title={t("steps.submit")} hint={t("stageSubmitHint")} />
      <form onSubmit={persist}>
        <Columns
          left={
            <>
              <Block assisted title={t("blockClassify")} hint={t("blockClassifyHint")}>
                <fieldset disabled={!editing} className="grid gap-4">
                  <SuggestPublish
                    draftId={draft.id}
                    disabled={!editing || !draft.rules}
                    apply={(value) => {
                      setTitle(value.title)
                      if (value.scenes.length) setChosen(value.scenes)
                      setIndustries(value.industries)
                      if (HANDHELD_SHAPES.includes(value.handheld_shape as HandheldShape))
                        setShape(value.handheld_shape as HandheldShape)
                      if (value.tags.length) setTags(value.tags.join(", "))
                    }}
                  />
                  <TextField
                    name={t("draftTitle")}
                    value={title}
                    onChange={setTitle}
                    required
                    maxLength={120}
                  />
                  <ScenePicker options={scenes ?? []} value={chosen} onChange={setChosen} />
                  <IndustryPicker options={options} value={industries} onChange={setIndustries} />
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
              </Block>
              {categories.error && (
                <p role="alert" className="text-dangerink text-sm">
                  {message(categories.error)}
                </p>
              )}
            </>
          }
          right={
            <Block title={t("blockChecklist")} hint={t("blockChecklistHint")}>
              <ul className="grid gap-1.5 text-sm">
                {checks.map(([name, done]) => (
                  <li
                    key={name}
                    className={
                      done ? "text-ink flex items-center gap-2" : "text-n600 flex items-center gap-2"
                    }
                  >
                    {done ? <Check size={16} aria-hidden="true" /> : <Circle size={16} aria-hidden="true" />}
                    {name}
                  </li>
                ))}
              </ul>
              <p role="status" className="text-n600 text-sm">
                {t("sampleApprovalCount", { approved, total: draft.sample_plans.length })}
              </p>
              {draft.status === "draft" && (
                <div className="flex flex-wrap gap-2">
                  <button
                    type="submit"
                    className={button}
                    disabled={!editing || !changed || !chosen.length || invalidScope}
                  >
                    <Busy on={saving} text={t("waitSaving")}>
                      {t("saveClassification")}
                    </Busy>
                  </button>
                  <button
                    type="button"
                    className={primary}
                    disabled={!ready}
                    onClick={() => run({ action: "submit" })}
                  >
                    <Busy on={doing(running, "submit")} text={t("waitSubmitting")}>
                      {t("submitReview")}
                    </Busy>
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
                  <Busy on={doing(running, "withdraw")} text={t("waitSubmitting")}>
                    {t("withdraw")}
                  </Busy>
                </button>
              )}
              {(draft.status === "listed" || draft.status === "rejected" || draft.status === "withdrawn") && (
                <button
                  type="button"
                  className={`${primary} justify-self-start`}
                  disabled={busy}
                  onClick={() => run({ action: "reopen" })}
                >
                  <Busy on={doing(running, "reopen")} text={t("waitSubmitting")}>
                    {t("reopen")}
                  </Busy>
                </button>
              )}
            </Block>
          }
        />
      </form>
    </section>
  )
}
