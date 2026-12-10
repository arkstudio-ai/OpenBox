import { useWorkshopErrorMessage, useWorkshopText } from "./text"
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Link } from "react-router"
import { Film, Plus } from "lucide-react"
import { ApiError, http } from "@/shared/api/http"
import { cn } from "@/shared/lib/cn"
import { paths } from "@/shared/router/paths"
import { button, field, useMediaText } from "../shared"
import { useMediaScope } from "../api"
import {
  WORKSHOP,
  useWorkshopDraft,
  useWorkshopList,
  useWorkshopScope,
  workshopPath,
  type Action,
  type Draft,
  type DraftPatch,
  type UploadAsset,
  type UploadWorkshopAsset,
} from "./api"
import { panel, TextField, type StageProps } from "./fields"
import { SourceStage } from "./SourceStage"
import { RulesStage } from "./RulesStage"
import { SamplesStage } from "./SamplesStage"
import { PublishStage } from "./PublishStage"

const steps = ["source", "rules", "samples", "submit"] as const
const PROGRESS_INTERVAL_MS = 5000
type Step = (typeof steps)[number]

export function WorkshopEntry({ className }: { className?: string }) {
  const t = useWorkshopText()
  const list = useWorkshopList()
  if (!list.isSuccess) return null
  return (
    <Link className={cn(button, className)} to={paths.mediaWorkshop()}>
      <Film size={16} aria-hidden="true" />
      {t("title")}
    </Link>
  )
}

function pendingRequest(key: string, intent: string) {
  const fallback = crypto.randomUUID()
  try {
    const previous = JSON.parse(sessionStorage.getItem(key) ?? "null") as {
      intent: string
      requestId: string
    } | null
    if (previous?.intent === intent) return previous.requestId
    sessionStorage.setItem(key, JSON.stringify({ intent, requestId: fallback }))
  } catch {
    // The saved job on the server still allows reconciliation when browser storage is unavailable.
  }
  return fallback
}

function useWorkshopEdits(draft: Draft, select: (id: string) => void) {
  const scope = useWorkshopScope()
  const mediaScope = useMediaScope()
  const cache = useQueryClient()
  const writing = useRef(false)
  const path = workshopPath(draft.id)
  const queryKey = [...scope, draft.id] as const
  const update = (next: Draft) => {
    cache.setQueryData([...scope, next.id], next)
    void cache.invalidateQueries({ queryKey: scope, exact: true })
    if (next.id !== draft.id) select(next.id)
    if (next.status === "pending") void cache.invalidateQueries({ queryKey: [...mediaScope, "admin"] })
  }
  const recover = () => void cache.invalidateQueries({ queryKey, exact: true })
  const stopReading = () => cache.cancelQueries({ queryKey, exact: true })
  const finishedWriting = () => {
    writing.current = false
  }
  const save = useMutation({
    mutationFn: (patch: DraftPatch) => http.patch<Draft>(path, { ...patch, revision: draft.revision }),
    onMutate: stopReading,
    onSuccess: update,
    onError: recover,
    onSettled: finishedWriting,
  })
  const command = useMutation({
    mutationFn: async (action: Action) => {
      const body = { ...action, revision: draft.revision }
      const storageKey = [WORKSHOP, scope[1], scope[2], draft.id].join(":")
      const request_id = pendingRequest(storageKey, JSON.stringify(body))
      const result = await http.post<Draft>(`${path}/actions`, { ...body, request_id })
      try {
        sessionStorage.removeItem(storageKey)
      } catch {
        // A matching server receipt provides the same result for any repeated request.
      }
      return result
    },
    onMutate: stopReading,
    onSuccess: update,
    onError: recover,
    onSettled: finishedWriting,
  })
  const busy = save.isPending || command.isPending
  const resetSave = save.reset
  const send = command.mutate
  const run = useCallback(
    (action: Action) => {
      if (writing.current) return
      writing.current = true
      resetSave()
      send(action)
    },
    [resetSave, send],
  )
  useEffect(() => {
    if (!draft.active || draft.active.accepted_hero || busy) return
    const timer = setTimeout(() => run({ action: "refresh" }), PROGRESS_INTERVAL_MS)
    return () => clearTimeout(timer)
  }, [busy, command.submittedAt, draft.active, draft.revision, run])
  return {
    busy,
    error: save.error || command.error,
    save: async (patch: DraftPatch) => {
      if (writing.current) return false
      writing.current = true
      try {
        command.reset()
        await save.mutateAsync(patch)
        return true
      } catch {
        return false
      }
    },
    run,
  }
}

function initialStep(draft: Draft): Step {
  const ready =
    draft.sample_plans.length >= 2 &&
    draft.sample_plans.every((plan) =>
      draft.samples.some((item) => item.sample_id === plan.id && item.approved),
    )
  if (draft.status !== "draft" || ready) return "submit"
  if (draft.active?.sample_id || draft.rules) return "samples"
  return draft.whitebox?.approved ? "rules" : "source"
}

function UnknownAcceptance({ busy, run }: Pick<StageProps, "busy" | "run">) {
  const t = useWorkshopText()
  const [reason, setReason] = useState("")
  return (
    <div className="grid w-full gap-2 text-sm">
      <p className="font-medium">{t("job.outcome_unknown")}</p>
      <p className="text-n600">{t("unknownAcceptanceHint")}</p>
      <TextField
        name={t("unknownResolutionReason")}
        value={reason}
        onChange={setReason}
        rows={2}
        maxLength={1000}
      />
      <button
        type="button"
        className={`${button} justify-self-start`}
        disabled={busy || !reason.trim()}
        onClick={() => run({ action: "abandon_unknown", resolution_reason: reason.trim() })}
      >
        {t("abandonUnknown")}
      </button>
    </div>
  )
}

function DraftStages({
  draft,
  select,
  upload,
}: {
  draft: Draft
  select: (id: string) => void
  upload: UploadWorkshopAsset
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const message = useWorkshopErrorMessage()
  const [step, setStep] = useState<Step>(() => initialStep(draft))
  const [uploadCount, setUploadCount] = useState(0)
  const edits = useWorkshopEdits(draft, select)
  const props: StageProps = { draft, ...edits, busy: edits.busy || uploadCount > 0 }
  const uploadCurrent: UploadAsset = async (file, progress) => {
    setUploadCount((count) => count + 1)
    try {
      return await upload(draft.session_id, file, progress)
    } finally {
      setUploadCount((count) => count - 1)
    }
  }
  const currentStep = draft.status === "draft" ? step : "submit"

  return (
    <div className="grid min-w-0 content-start gap-4">
      <header className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-ink min-w-0 text-xl font-semibold break-words">{draft.title}</h2>
        <span className="bg-hairsoft text-n700 rounded-full px-2.5 py-1 text-xs font-medium">
          {tx(`states.${draft.status}`)}
        </span>
      </header>
      <nav className="border-hair flex flex-wrap gap-1 border-b" aria-label={t("steps.label")}>
        {steps.map((value) => (
          <button
            type="button"
            key={value}
            className={cn(
              "text-n700 border-b-2 border-transparent px-2 py-2 text-sm font-medium",
              currentStep === value && "border-a700 text-a700",
            )}
            aria-current={currentStep === value ? "step" : undefined}
            onClick={() => setStep(value)}
            disabled={draft.status !== "draft" && value !== "submit"}
          >
            {t(`steps.${value}`)}
          </button>
        ))}
      </nav>
      {draft.active && (
        <div className="border-hair bg-hairsoft flex flex-wrap items-center justify-between gap-3 rounded-lg border p-3">
          <div role="status" className="grid gap-1 text-sm">
            <span className="font-medium">{t(`actions.${draft.active.action}`)}</span>
            <span className="text-n600">{t("runningHint")}</span>
          </div>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className={button}
              disabled={edits.busy}
              onClick={() => edits.run({ action: "refresh" })}
            >
              {t("checkProgress")}
            </button>
            {draft.active.status !== "outcome_unknown" && (
              <button
                type="button"
                className={button}
                disabled={edits.busy}
                onClick={() => edits.run({ action: "cancel" })}
              >
                {t("cancelJob")}
              </button>
            )}
          </div>
          {draft.active.accepted_hero ? (
            <p role="status" className="text-n700 w-full text-sm">
              {t("acceptedHeroHint", { task: draft.active.hero_task_id ?? "" })}
            </p>
          ) : draft.active.status === "outcome_unknown" ? (
            <UnknownAcceptance key={draft.active.request_id} busy={edits.busy} run={edits.run} />
          ) : null}
        </div>
      )}
      {draft.rejection_reason && (
        <div className="border-hair rounded-lg border p-3 text-sm">
          <p className="font-medium">{t("rejectionReason")}</p>
          <p className="break-words whitespace-pre-wrap">{draft.rejection_reason}</p>
        </div>
      )}
      {(edits.error || draft.step_error) && (
        <p className="text-dangerink text-sm" role="alert">
          {message(edits.error || draft.step_error)}
        </p>
      )}
      <div hidden={currentStep !== "source"}>
        <SourceStage
          key={JSON.stringify([
            draft.source_asset_id,
            draft.whitebox_prompt,
            draft.start_sec,
            draft.duration_sec,
            draft.aspect_ratio,
          ])}
          {...props}
          upload={uploadCurrent}
        />
      </div>
      <div hidden={currentStep !== "rules"}>
        <RulesStage key={JSON.stringify(draft.rules)} {...props} />
      </div>
      <div hidden={currentStep !== "samples"}>
        <SamplesStage
          key={JSON.stringify([draft.sample_plans, draft.rules?.skeleton])}
          {...props}
          upload={uploadCurrent}
        />
      </div>
      <div hidden={currentStep !== "submit"}>
        <PublishStage
          key={JSON.stringify([draft.title, draft.scene, draft.industries, draft.tags])}
          {...props}
        />
      </div>
    </div>
  )
}

function NewDraft({ create, pending }: { create: (title: string) => void; pending: boolean }) {
  const t = useWorkshopText()
  const [title, setTitle] = useState("")
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (title.trim().length < 2) return
    create(title.trim())
  }
  return (
    <form onSubmit={submit} className="grid min-w-0 gap-2">
      <label className="grid gap-1.5 text-sm">
        {t("draftTitle")}
        <input
          className={field}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
          minLength={2}
          maxLength={120}
          required
        />
      </label>
      <button type="submit" className={button} disabled={pending || title.trim().length < 2}>
        <Plus size={16} aria-hidden="true" />
        {t("createDraft")}
      </button>
    </form>
  )
}

export function MotionWorkshop({
  id,
  select,
  upload,
}: {
  id?: string
  select: (id: string) => void
  upload: UploadWorkshopAsset
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const message = useWorkshopErrorMessage()
  const loading = tx("loading")
  const cache = useQueryClient()
  const scope = useWorkshopScope()
  const list = useWorkshopList()
  const detail = useWorkshopDraft(id)
  const create = useMutation({
    mutationFn: (title: string) => http.post<Draft>(WORKSHOP, { title }),
    onSuccess: (draft) => {
      cache.setQueryData([...scope, draft.id], draft)
      void cache.invalidateQueries({ queryKey: scope, exact: true })
      select(draft.id)
    },
  })
  const forbidden = list.error instanceof ApiError && list.error.status === 403
  const error = detail.error || create.error || list.error

  return (
    <div className="scr min-h-0 flex-1 overflow-auto px-4 py-5 sm:px-7">
      <section className="mx-auto grid max-w-[1180px] gap-5">
        <div className="grid gap-1">
          <Link to={`${paths.skills}?section=media`} className="text-a700 w-fit text-sm hover:underline">
            {t("backToLibrary")}
          </Link>
          <h1 className="text-ink text-2xl font-semibold tracking-tight">{t("title")}</h1>
        </div>
        {forbidden ? (
          <p role="alert" className="text-n700">
            {t("forbidden")}
          </p>
        ) : (
          <>
            {error && (
              <p role="alert" className="text-dangerink text-sm">
                {message(error)}
              </p>
            )}
            {list.isPending && <p role="status">{loading}</p>}
            {list.isSuccess && (
              <div className="grid items-start gap-5 md:grid-cols-[minmax(11rem,15rem)_minmax(0,1fr)]">
                <aside className={cn(panel, "grid gap-4")}>
                  <NewDraft create={create.mutate} pending={create.isPending} />
                  {!!list.data.items.length && (
                    <nav className="border-hair grid gap-1 border-t pt-3" aria-label={t("drafts")}>
                      {list.data.items.map((draft) => (
                        <Link
                          key={draft.id}
                          to={paths.mediaWorkshop(draft.id)}
                          aria-current={id === draft.id ? "page" : undefined}
                          className={cn(
                            "hover:bg-hairsoft grid gap-0.5 rounded-lg px-2 py-1.5 text-sm",
                            id === draft.id && "bg-hairsoft",
                          )}
                        >
                          <span className="break-words">{draft.title}</span>
                          <span className="text-n600 text-xs">{tx(`states.${draft.status}`)}</span>
                        </Link>
                      ))}
                    </nav>
                  )}
                </aside>
                {detail.data ? (
                  <DraftStages key={detail.data.id} draft={detail.data} select={select} upload={upload} />
                ) : id && detail.isPending ? (
                  <p role="status">{loading}</p>
                ) : !id ? (
                  <p className="text-n600 text-sm">{t("chooseDraft")}</p>
                ) : null}
              </div>
            )}
          </>
        )}
      </section>
    </div>
  )
}
