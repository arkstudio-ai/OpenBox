import { useState } from "react"
import { Busy, doing } from "./fields"
import { sampleImageRole, useWorkshopErrorMessage, useWorkshopText } from "./text"
import { button, Preview } from "../shared"
import { useSubmissionPreview, type Action, type Draft, type DraftPatch, type PreviewInput } from "./api"

const MIME: Record<string, string> = { reference_video: "video/mp4", reference_image: "image/png" }

/** The prompt a generated picture is drawn from, editable; saving it marks the picture to be made again. */
function PicturePrompt({
  item,
  label,
  disabled,
  edit,
}: {
  item: PreviewInput
  label: string
  disabled?: boolean
  edit: (slot: string, prompt: string | null) => Promise<boolean>
}) {
  const t = useWorkshopText()
  const [text, setText] = useState(item.generation_prompt ?? "")
  const [saving, setSaving] = useState(false)
  const send = (prompt: string | null) => {
    setSaving(true)
    void edit(item.slot, prompt).finally(() => setSaving(false))
  }
  const changed = text.trim() !== (item.generation_prompt ?? "").trim()
  return (
    <details className="text-xs" open={item.prompt_edited || undefined}>
      <summary className="text-n700 cursor-pointer">
        {t(item.prompt_edited ? "preview.promptEdited" : "preview.prompt")}
      </summary>
      <div className="mt-1 grid gap-1">
        <textarea
          className="border-hair bg-bg min-h-24 rounded-lg border p-2 text-xs"
          aria-label={t("preview.promptNamed", { role: label })}
          value={text}
          maxLength={2000}
          disabled={disabled || saving}
          onChange={(event) => setText(event.target.value)}
        />
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="text-a700 text-xs underline disabled:opacity-50"
            disabled={disabled || saving || !changed || !text.trim()}
            onClick={() => send(text.trim() === (item.default_prompt ?? "").trim() ? null : text.trim())}
          >
            {saving ? t("waitSubmitting") : t("preview.savePrompt")}
          </button>
          {item.prompt_edited && (
            <button
              type="button"
              className="text-n700 text-xs underline disabled:opacity-50"
              disabled={disabled || saving}
              onClick={() => send(null)}
            >
              {t("preview.resetPrompt")}
            </button>
          )}
        </div>
      </div>
    </details>
  )
}

/** The reference files of one take, each with what it is. */
export function TakeInputs({
  inputs,
  names,
  generate,
  generating,
  disabled,
  editPrompt,
}: {
  inputs: (PreviewInput & { mime?: string })[]
  names?: Record<string, string>
  /** Save a generated picture's own prompt; null goes back to the default. */
  editPrompt?: (slot: string, prompt: string | null) => Promise<boolean>
  /** Make one "generate for me" picture (again) on its own. */
  generate?: (slot: string) => void
  generating?: string
  disabled?: boolean
}) {
  const t = useWorkshopText()
  return (
    <div className="grid grid-cols-3 gap-2">
      {inputs.map((item, index) => {
        const label =
          item.role === "reference_image" && item.slot
            ? sampleImageRole(t, item.slot, { ...names, ...(item.name ? { [item.slot]: item.name } : {}) })
            : t(`submitted.roles.${item.role}`, { defaultValue: item.role })
        return (
          <figure key={`${item.asset_id ?? item.slot}-${index}`} className="grid content-start gap-1">
            {item.pending ? (
              <p className="bg-hairsoft text-n600 grid min-h-20 place-items-center rounded-lg p-2 text-center text-xs">
                {t("preview.pending")}
              </p>
            ) : (
              <Preview
                media={{ mime: item.mime ?? MIME[item.role] ?? "", media_url: item.media_url, name: label }}
              />
            )}
            <figcaption className="text-n600 truncate text-xs" title={label}>
              {label}
            </figcaption>
            {generate && item.role === "reference_image" && item.source === "generated" && (
              <button
                type="button"
                className="text-a700 justify-self-start text-xs underline disabled:opacity-50"
                disabled={disabled}
                aria-label={t(item.pending ? "preview.makeOneNamed" : "preview.remakeOneNamed", {
                  role: label,
                })}
                onClick={() => generate(item.slot)}
              >
                {generating === item.slot
                  ? t("waitSubmitting")
                  : t(item.pending ? "preview.makeOne" : "preview.remakeOne")}
              </button>
            )}
            {editPrompt && item.generation_prompt !== undefined && (
              <PicturePrompt
                key={item.generation_prompt}
                item={item}
                label={label}
                disabled={disabled}
                edit={editPrompt}
              />
            )}
          </figure>
        )
      })}
    </div>
  )
}

/** Before spending: the final prompt and files each segment would send, and a way to make the pictures alone. */
export function SubmissionPreview({
  draft,
  sampleId,
  run,
  running,
  enabled,
  unsaved,
  save,
}: {
  draft: Draft
  sampleId: string
  run: (action: Action) => void
  running?: Action | null
  enabled: boolean
  unsaved: boolean
  save: (patch: DraftPatch) => Promise<boolean>
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const busy = draft.active?.sample_id === sampleId
  const preview = useSubmissionPreview(draft, sampleId, !busy)
  const names = draft.rules?.need_names ?? undefined
  const editPrompt = (slot: string, prompt: string | null) =>
    save({
      sample_plans: draft.sample_plans.map((plan) => {
        if (plan.id !== sampleId) return plan
        const others = Object.fromEntries(
          Object.entries(plan.image_prompts ?? {}).filter(([key]) => key !== slot),
        )
        return { ...plan, image_prompts: prompt ? { ...others, [slot]: prompt } : others }
      }),
    })
  return (
    <details className="border-hair rounded-lg border p-3 text-sm" open>
      <summary className="cursor-pointer font-medium">{t("preview.title")}</summary>
      <div className="mt-3 grid gap-4">
        <p className="text-n600 text-xs">{t(unsaved ? "preview.unsaved" : "preview.hint")}</p>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className={button}
            disabled={!enabled}
            onClick={() => run({ action: "start_sample", sample_id: sampleId, images_only: true })}
          >
            <Busy on={doing(running, "start_sample", { images_only: true })} text={t("waitSubmitting")}>
              {t("preview.imagesOnly")}
            </Busy>
          </button>
          <button
            type="button"
            className={button}
            disabled={preview.isFetching}
            onClick={() => void preview.refetch()}
          >
            {t("preview.refresh")}
          </button>
        </div>
        {preview.error && <p className="text-dangerink text-xs">{message(preview.error)}</p>}
        {preview.data?.original_soundtrack && <p className="text-n600 text-xs">{t("preview.soundtrack")}</p>}
        {preview.data?.takes.map((take) => (
          <section
            key={take.segment}
            className="grid gap-2"
            aria-label={t("preview.segment", { number: take.segment })}
          >
            <p className="text-n700 text-xs font-semibold">
              {t("preview.segment", { number: take.segment })}
              {" · "}
              {[take.model, `${take.duration}s`, take.ratio, take.resolution].join(" · ")}
            </p>
            <pre className="bg-hairsoft max-h-72 overflow-auto rounded-lg p-2 text-xs break-words whitespace-pre-wrap">
              {take.prompt}
            </pre>
            <TakeInputs
              inputs={take.inputs}
              names={names}
              disabled={!enabled}
              generating={
                doing(running, "start_sample", { images_only: true })
                  ? (running?.image_role ?? undefined)
                  : undefined
              }
              generate={
                take === preview.data?.takes[0]
                  ? (slot) =>
                      run({
                        action: "start_sample",
                        sample_id: sampleId,
                        images_only: true,
                        image_role: slot,
                      })
                  : undefined
              }
              editPrompt={take === preview.data?.takes[0] ? editPrompt : undefined}
            />
            {!!take.left_to_model.length && (
              <p className="text-n600 text-xs">
                {t("preview.leftToModel", {
                  roles: take.left_to_model.map((role) => sampleImageRole(t, role, names)).join("、"),
                })}
              </p>
            )}
          </section>
        ))}
      </div>
    </details>
  )
}
