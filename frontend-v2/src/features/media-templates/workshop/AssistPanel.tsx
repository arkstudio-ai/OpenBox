import { useMutation } from "@tanstack/react-query"
import { useState } from "react"
import { http } from "@/shared/api/http"
import { button, primary } from "../shared"
import { workshopPath, type Rules, type SamplePlan } from "./api"
import { TextField } from "./fields"
import { useWorkshopErrorMessage, useWorkshopText } from "./text"

interface Option {
  title: string
  summary: string
}
export type FilledSample = Pick<SamplePlan, "idea" | "prompt" | "mapping" | "spoken_lines" | "no_speech">
type Filled<T extends "rules" | "sample"> = T extends "rules" ? Rules : FilledSample

/** Describe it in a sentence, pick one of the model's options, and the form below is filled in. */
export function AssistPanel<T extends "rules" | "sample">({
  draftId,
  target,
  disabled,
  fill,
}: {
  draftId: string
  target: T
  disabled: boolean
  fill: (value: Filled<T>) => void
}) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const [brief, setBrief] = useState("")
  const [options, setOptions] = useState<Option[]>([])
  const [picked, setPicked] = useState("")
  const url = `${workshopPath(draftId)}/assist`
  const suggest = useMutation({
    mutationFn: () => http.post<{ options: Option[] }>(url, { target, brief: brief.trim() }),
    onSuccess: (result) => setOptions(result.options),
  })
  const write = useMutation({
    mutationFn: (choice: Option) =>
      http.post<{ rules?: Rules; sample?: FilledSample }>(url, { target, brief: brief.trim(), choice }),
    onSuccess: (result) => {
      const value = target === "rules" ? result.rules : result.sample
      if (!value) return
      fill(value as Filled<T>)
      setOptions([])
    },
  })
  const working = suggest.isPending || write.isPending
  const error = suggest.error ?? write.error
  return (
    <section className="border-hair bg-hairsoft/40 grid gap-3 rounded-xl border p-3">
      <TextField
        name={t(target === "rules" ? "assistRulesBrief" : "assistSampleBrief")}
        value={brief}
        onChange={setBrief}
        rows={2}
        maxLength={2000}
      />
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button"
          className={options.length ? button : primary}
          disabled={disabled || working}
          onClick={() => suggest.mutate()}
        >
          {t(options.length ? "assistAgain" : "assistSuggest")}
        </button>
        {working && (
          <span role="status" className="text-n600 text-sm">
            {t(write.isPending ? "assistWriting" : "assistThinking")}
          </span>
        )}
      </div>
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
              <button
                type="button"
                className={`${button} justify-self-start`}
                disabled={disabled || working}
                onClick={() => {
                  setPicked(option.title)
                  write.mutate(option)
                }}
              >
                {t(write.isPending && picked === option.title ? "assistWriting" : "assistUse")}
              </button>
            </li>
          ))}
        </ul>
      )}
      <p className="text-n600 text-xs">{t(target === "rules" ? "assistRulesNote" : "assistSampleNote")}</p>
    </section>
  )
}
