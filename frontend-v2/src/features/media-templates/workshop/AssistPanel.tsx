import { useMutation } from "@tanstack/react-query"
import { useState } from "react"
import { Sparkles } from "lucide-react"
import { http } from "@/shared/api/http"
import { button, primary } from "../shared"
import { workshopPath, type Rules, type SamplePlan } from "./api"
import { Busy, TextField, Waiting } from "./fields"
import { useWorkshopErrorMessage, useWorkshopText } from "./text"

/** The assist band's own call to action; the dialog's primary button stays in the footer. */
const accent = `${button} border-a700 text-a700`

interface Option {
  title: string
  summary: string
}
export type FilledSample = Pick<SamplePlan, "idea" | "prompt" | "mapping" | "spoken_lines" | "no_speech"> &
  Partial<Pick<SamplePlan, "continuity" | "segments">>
type Filled<T extends "rules" | "sample"> = T extends "rules" ? Rules : FilledSample

/** Describe it in a sentence, pick one of the model's options, and the form below is filled in. */
export function AssistPanel<T extends "rules" | "sample">({
  draftId,
  target,
  disabled,
  fill,
  fills,
  many = 1,
}: {
  /** The blocks this fills in, by the titles they carry on the page. */
  fills: string[]
  draftId: string
  target: T
  disabled: boolean
  fill: (value: Filled<T>) => void
  /** How many options may be written out in one go. */
  many?: number
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const [brief, setBrief] = useState("")
  const [options, setOptions] = useState<Option[]>([])
  const [picked, setPicked] = useState<string[]>([])
  const url = `${workshopPath(draftId)}/assist`
  const suggest = useMutation({
    mutationFn: () => http.post<{ options: Option[] }>(url, { target, brief: brief.trim() }),
    onSuccess: (result) => {
      setOptions(result.options)
      setPicked([])
    },
  })
  const write = useMutation({
    mutationFn: (choices: Option[]) =>
      Promise.all(
        choices.map((choice) =>
          http.post<{ rules?: Rules; sample?: FilledSample }>(url, { target, brief: brief.trim(), choice }),
        ),
      ),
    onSuccess: (results) => {
      for (const result of results) {
        const value = target === "rules" ? result.rules : result.sample
        if (value) fill(value as Filled<T>)
      }
      setOptions([])
      setPicked([])
    },
  })
  const several = many > 1
  const toggle = (title: string) =>
    setPicked((current) =>
      current.includes(title) ? current.filter((item) => item !== title) : [...current, title].slice(-many),
    )
  const working = suggest.isPending || write.isPending
  const error = suggest.error ?? write.error
  return (
    <section className="border-a200 bg-a100 grid gap-3 rounded-xl border p-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <h3 className="text-a700 flex items-center gap-1.5 text-sm font-semibold">
          <Sparkles size={16} aria-hidden="true" />
          {t("assistHeading")}
        </h3>
        <p className="text-n700 flex flex-wrap items-center gap-1.5 text-xs">
          {t("assistFills")}
          {fills.map((name) => (
            <span key={name} className="border-a700 text-a700 bg-card rounded-full border px-2 py-0.5">
              {name}
            </span>
          ))}
        </p>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <div className="min-w-60 flex-1">
          <TextField
            name={t(target === "rules" ? "assistRulesBrief" : "assistSampleBrief")}
            value={brief}
            onChange={setBrief}
            maxLength={2000}
          />
        </div>
        <button
          type="button"
          className={options.length ? button : accent}
          disabled={disabled || working}
          onClick={() => suggest.mutate()}
        >
          <Busy on={suggest.isPending} text={t("assistThinking")}>
            {t(options.length ? "assistAgain" : "assistSuggest")}
          </Busy>
        </button>
      </div>
      {suggest.isPending && <Waiting text={t("assistWaitOptions")} />}
      {write.isPending && (
        <Waiting
          text={picked.length > 1 ? t("assistWaitFillMany", { count: picked.length }) : t("assistWaitFill")}
        />
      )}
      {error && (
        <p role="alert" className="text-dangerink text-sm">
          {message(error)}
        </p>
      )}
      {options.length > 0 && (
        <ul className="grid gap-2 sm:grid-cols-3">
          {options.map((option) => (
            <li
              key={option.title}
              className="border-hair bg-card grid content-between gap-2 rounded-lg border p-3"
            >
              <div className="grid gap-1 text-sm">
                <p className="text-ink font-medium">{option.title}</p>
                <p className="text-n700">{option.summary}</p>
              </div>
              {several ? (
                <button
                  type="button"
                  aria-pressed={picked.includes(option.title)}
                  className={`${button} justify-self-start ${picked.includes(option.title) ? "border-a700 bg-hairsoft text-a700" : ""}`}
                  disabled={disabled || working}
                  onClick={() => toggle(option.title)}
                >
                  {t(picked.includes(option.title) ? "assistPicked" : "assistPick")}
                </button>
              ) : (
                <button
                  type="button"
                  className={`${button} justify-self-start`}
                  disabled={disabled || working}
                  onClick={() => {
                    setPicked([option.title])
                    write.mutate([option])
                  }}
                >
                  <Busy on={write.isPending && picked.includes(option.title)} text={t("assistWriting")}>
                    {t("assistUse")}
                  </Busy>
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {several && options.length > 0 && (
        <button
          type="button"
          className={`${accent} justify-self-start`}
          disabled={disabled || working || !picked.length}
          onClick={() => write.mutate(options.filter((option) => picked.includes(option.title)))}
        >
          <Busy on={write.isPending} text={t("assistWriting")}>
            {t("assistWritePicked", { count: picked.length })}
          </Busy>
        </button>
      )}
      <p className="text-n600 text-xs">{t("assistAfter")}</p>
    </section>
  )
}

/** Ask for one part to be written again, optionally saying what to change. */
export function RewriteButton({
  draftId,
  part,
  current,
  disabled,
  apply,
}: {
  draftId: string
  part: "core" | "point" | "sample"
  current: string | FilledSample
  disabled: boolean
  apply: (value: string | FilledSample) => void
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const [open, setOpen] = useState(false)
  const [brief, setBrief] = useState("")
  const rewrite = useMutation({
    mutationFn: () =>
      http.post<{ text?: string; sample?: FilledSample }>(`${workshopPath(draftId)}/assist`, {
        target: "rewrite",
        part,
        brief: brief.trim(),
        ...(typeof current === "string" ? { text: current } : { sample: current }),
      }),
    onSuccess: (result) => {
      const value = result.text ?? result.sample
      if (value === undefined) return
      apply(value)
      setOpen(false)
      setBrief("")
    },
  })
  const empty = typeof current === "string" ? !current.trim() : !current.prompt.trim()
  if (!open)
    return (
      <button
        type="button"
        className={`${button} min-h-8 justify-self-start px-3 text-xs`}
        disabled={disabled || empty}
        onClick={() => setOpen(true)}
      >
        {t("assistRewrite")}
      </button>
    )
  return (
    <div className="border-hair bg-hairsoft/40 grid gap-2 rounded-lg border p-2">
      <TextField name={t("assistRewriteBrief")} value={brief} onChange={setBrief} maxLength={2000} />
      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          className={`${primary} min-h-8 px-3 text-xs`}
          disabled={disabled || rewrite.isPending}
          onClick={() => rewrite.mutate()}
        >
          <Busy on={rewrite.isPending} text={t("assistRewriting")}>
            {t("assistRewriteGo")}
          </Busy>
        </button>
        <button
          type="button"
          className={`${button} min-h-8 px-3 text-xs`}
          disabled={rewrite.isPending}
          onClick={() => setOpen(false)}
        >
          {t("assistCancel")}
        </button>
      </div>
      {rewrite.isPending && <Waiting text={t("assistWaitRewrite")} />}
      {rewrite.error && (
        <p role="alert" className="text-dangerink text-sm">
          {message(rewrite.error)}
        </p>
      )}
    </div>
  )
}

export interface PublishSuggestion {
  title: string
  scenes: string[]
  industries: string[]
  handheld_shape: string | null
  tags: string[]
}

/** One click suggests the name, types, industries, handheld shape and tags. */
export function SuggestPublish({
  draftId,
  disabled,
  apply,
}: {
  draftId: string
  disabled: boolean
  apply: (value: PublishSuggestion) => void
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const suggest = useMutation({
    mutationFn: () =>
      http.post<{ publish: PublishSuggestion }>(`${workshopPath(draftId)}/assist`, { target: "publish" }),
    onSuccess: (result) => apply(result.publish),
  })
  return (
    <section className="border-a200 bg-a100 grid gap-2 rounded-xl border p-3">
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className={accent}
          disabled={disabled || suggest.isPending}
          onClick={() => suggest.mutate()}
        >
          <Busy on={suggest.isPending} text={t("assistThinking")}>
            {t("assistPublish")}
          </Busy>
        </button>
        <p className="text-n600 text-xs">{t("assistPublishNote")}</p>
      </div>
      {suggest.isPending && <Waiting text={t("assistWaitPublish")} />}
      {suggest.error && (
        <p role="alert" className="text-dangerink text-sm">
          {message(suggest.error)}
        </p>
      )}
    </section>
  )
}
