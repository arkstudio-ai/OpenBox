import { ChatPanel } from "./ChatPanel"
import { sampleImageRole, useWorkshopErrorMessage, useWorkshopText } from "./text"
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Link, useNavigate } from "react-router"
import { ArrowLeft, ArrowRight, Check, Film, Plus, X } from "lucide-react"
import { ApiError, http } from "@/shared/api/http"
import { cn } from "@/shared/lib/cn"
import { paths } from "@/shared/router/paths"
import { Dialog } from "@/shared/ui/Dialog"
import { button, field, primary, useMediaText } from "../shared"
import { useMediaScope } from "../api"
import { TemplateDeleteButton } from "../TemplateDeleteButton"
import {
  WORKSHOP,
  useWorkshopDraft,
  useWorkshopList,
  useWorkshopScope,
  workshopPath,
  whiteboxesReady,
  type Action,
  type Draft,
  type DraftPatch,
  type UploadAsset,
  type UploadWorkshopAsset,
} from "./api"
import {
  Busy,
  doing,
  Waiting,
  panel,
  SampleImageFailure,
  TextField,
  useSaveAndContinue,
  type StageProps,
} from "./fields"
import { SourceStage } from "./SourceStage"
import { RulesStage } from "./RulesStage"
import { OriginalSoundtrackSetting } from "./OriginalSoundtrackSetting"
import { VoiceReferenceStage } from "./VoiceReferenceStage"
import { SamplesStage } from "./SamplesStage"
import { PublishStage } from "./PublishStage"

const steps = ["source", "whitebox", "rules", "samples", "submit"] as const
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
  const waitingForImages = useRef<AbortController | null>(null)
  const path = workshopPath(draft.id)
  const queryKey = [...scope, draft.id] as const
  const preparingImages = draft.active?.status === "preparing_images"
  const update = (next: Draft) => {
    cache.setQueryData<Draft>([...scope, next.id], (current) =>
      current && current.revision > next.revision ? current : next,
    )
    void cache.invalidateQueries({ queryKey: scope, exact: true })
    if (next.id !== draft.id) select(next.id)
    if (next.status === "pending") void cache.invalidateQueries({ queryKey: [...mediaScope, "admin"] })
  }
  const recover = () => void cache.invalidateQueries({ queryKey, exact: true })
  const stopReading = () => cache.cancelQueries({ queryKey, exact: true })
  const finishedWriting = () => {
    writing.current = false
    waitingForImages.current = null
  }
  const save = useMutation({
    mutationFn: (patch: DraftPatch) => http.patch<Draft>(path, { ...patch, revision: draft.revision }),
    onMutate: stopReading,
    onSuccess: update,
    onError: recover,
    onSettled: finishedWriting,
  })
  const command = useMutation({
    mutationFn: async ({
      action,
      signal,
      revision,
    }: {
      action: Action
      signal?: AbortSignal
      /** The revision a save just returned, before this render has caught up with it. */
      revision?: number
    }) => {
      const body = { ...action, revision: revision ?? draft.revision }
      const storageKey = [WORKSHOP, scope[1], scope[2], draft.id].join(":")
      const request_id = pendingRequest(storageKey, JSON.stringify(body))
      let result: Draft
      try {
        result = await http.post<Draft>(`${path}/actions`, { ...body, request_id }, { signal })
      } catch (error) {
        const progressChanged =
          action.action === "refresh" &&
          preparingImages &&
          error instanceof ApiError &&
          error.code === "MOTION_WORKSHOP_CHANGED"
        if (!signal?.aborted && !progressChanged) throw error
        result = await http.get<Draft>(path)
      }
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
  const imageExit = useMutation({
    mutationFn: async ({ action, target }: { action: Action; target: string }) => {
      for (let attempt = 0; ; attempt++) {
        const latest = await http.get<Draft>(path)
        if (latest.active?.request_id !== target || latest.active.status !== "preparing_images") return latest
        try {
          return await http.post<Draft>(`${path}/actions`, {
            ...action,
            request_id: crypto.randomUUID(),
            revision: latest.revision,
          })
        } catch (error) {
          if (attempt !== 0 || !(error instanceof ApiError) || error.code !== "MOTION_WORKSHOP_CHANGED")
            throw error
        }
      }
    },
    onSuccess: update,
    onError: recover,
  })
  const busy = save.isPending || command.isPending || imageExit.isPending
  const resetSave = save.reset
  const send = command.mutate
  const run = useCallback(
    (action: Action, revision?: number) => {
      if (writing.current) return
      writing.current = true
      resetSave()
      if (action.action === "start_sample" || (action.action === "refresh" && preparingImages)) {
        waitingForImages.current = new AbortController()
      }
      send({ action, signal: waitingForImages.current?.signal, revision })
    },
    [preparingImages, resetSave, send],
  )
  const startingSample = command.isPending && command.variables?.action.action === "start_sample"
  const [scopeName, userId, workspaceId, workshopName] = scope
  useEffect(() => {
    if (!startingSample || draft.active) return
    const timer = setInterval(
      () =>
        void cache.invalidateQueries({
          queryKey: [scopeName, userId, workspaceId, workshopName, draft.id],
          exact: true,
        }),
      1000,
    )
    return () => clearInterval(timer)
  }, [cache, draft.active, draft.id, scopeName, startingSample, userId, workshopName, workspaceId])
  useEffect(() => {
    if (!draft.active || busy) return
    const timer = setTimeout(() => run({ action: "refresh" }), PROGRESS_INTERVAL_MS)
    return () => clearTimeout(timer)
  }, [busy, command.submittedAt, draft.active, draft.revision, run])
  return {
    busy,
    saving: save.isPending,
    running: command.isPending ? (command.variables?.action ?? null) : null,
    imageExitBusy: imageExit.isPending,
    error: save.error || imageExit.error || command.error,
    save: async (patch: DraftPatch, then?: Action) => {
      if (writing.current) return false
      writing.current = true
      let saved: Draft
      try {
        command.reset()
        imageExit.reset()
        saved = await save.mutateAsync(patch)
      } catch {
        return false
      }
      if (then) {
        writing.current = false
        run(then, saved.revision)
      }
      return true
    },
    run,
    exitImages: (action: Action) => {
      if (!preparingImages || !draft.active || imageExit.isPending) return
      waitingForImages.current?.abort()
      imageExit.mutate({ action, target: draft.active.request_id })
    },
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
  if (whiteboxesReady(draft)) return "rules"
  return draft.whitebox ? "whitebox" : "source"
}

function AbandonRequest({
  busy,
  run,
  stalledImages,
}: Pick<StageProps, "busy" | "run"> & { stalledImages?: boolean }) {
  const t = useWorkshopText()
  const [reason, setReason] = useState("")
  return (
    <div className="grid w-full gap-2 text-sm">
      <p className="font-medium">{t(stalledImages ? "sampleImagesStalled" : "job.outcome_unknown")}</p>
      <p className="text-n600">{t(stalledImages ? "sampleImagesStalledHint" : "unknownAcceptanceHint")}</p>
      <TextField
        name={t(stalledImages ? "sampleImagesAbandonReason" : "unknownResolutionReason")}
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

function useWorkshopStep(draft: Draft) {
  const [step, setStep] = useState<Step>(() => initialStep(draft))
  // A finished reference moves the author on to its check.
  const [seenWhitebox, setSeenWhitebox] = useState(draft.whitebox?.job_id)
  if (seenWhitebox !== draft.whitebox?.job_id) {
    setSeenWhitebox(draft.whitebox?.job_id)
    if (step === "source" && draft.whitebox) setStep("whitebox")
  }
  return [step, setStep] as const
}

const savedSteps: readonly Step[] = ["source", "rules", "samples"]

function StepFooter({
  step,
  locked,
  moving,
  go,
  next,
  close,
}: {
  step: Step
  locked: boolean
  moving: boolean
  go: (step: Step) => void
  next: () => void
  close: () => void
}) {
  const t = useWorkshopText()
  const position = steps.indexOf(step)
  return (
    <footer className="border-hair flex items-center justify-between gap-3 border-t px-5 py-3.5 sm:px-7">
      <span className="text-n600 text-sm">{t("stepOf", { current: position + 1, total: steps.length })}</span>
      <div className="flex gap-2">
        {!locked && position > 0 && (
          <button type="button" className={button} onClick={() => go(steps[position - 1])}>
            <ArrowLeft size={16} aria-hidden="true" />
            {t("prevStep")}
          </button>
        )}
        {!locked && position < steps.length - 1 ? (
          <button type="button" className={primary} disabled={moving} onClick={next}>
            <Busy on={moving} text={t("waitSaving")}>
              {t(savedSteps.includes(step) ? "saveAndContinue" : "nextStep")}
            </Busy>
            <ArrowRight size={16} aria-hidden="true" />
          </button>
        ) : (
          <button type="button" className={button} onClick={close}>
            {t("closeWorkshop")}
          </button>
        )}
      </div>
    </footer>
  )
}

/** The clip the author checks this step against; it stays in view while the form scrolls. */
function ReferenceClip({ name, url, active }: { name: string; url?: string | null; active?: boolean }) {
  const t = useWorkshopText()
  return (
    <figure className={cn("grid gap-1 rounded-lg p-1", active && "ring-a700 ring-2")}>
      <figcaption className="text-n700 text-xs font-semibold">{name}</figcaption>
      {url ? (
        <video
          key={url}
          controls
          preload="metadata"
          src={url}
          aria-label={name}
          className="bg-n900 max-h-56 w-full rounded-lg"
        />
      ) : (
        <p className="bg-hairsoft text-n600 grid min-h-16 place-items-center rounded-lg p-2 text-center text-xs">
          {t("refNotYet")}
        </p>
      )}
    </figure>
  )
}

/** Every reference in fixed places, whatever the step: the source, each segment's whitebox and each sample. */
function ReferencePane({ draft, sampleId }: { draft: Draft; sampleId?: string }) {
  const t = useWorkshopText()
  const boxes = draft.whiteboxes?.length ? draft.whiteboxes : [draft.whitebox ?? null]
  const shownId = sampleId ?? draft.sample_plans[0]?.id
  return (
    <aside
      className="grid content-start gap-3 lg:sticky lg:top-0 lg:max-h-[calc(100dvh-13rem)] lg:overflow-y-auto"
      aria-label={t("refLabel")}
    >
      <ReferenceClip name={t("refSource")} url={draft.source_media_url} />
      {draft.duration_sec != null && draft.aspect_ratio && (
        <p className="text-n600 -mt-2 px-1 text-xs">
          {t("refFacts", { seconds: draft.duration_sec, ratio: draft.aspect_ratio })}
        </p>
      )}
      {boxes.map((box, index) => (
        <ReferenceClip
          key={`box-${index}`}
          name={boxes.length > 1 ? t("refWhiteboxN", { number: index + 1 }) : t("refWhitebox")}
          url={box?.media_url}
        />
      ))}
      {draft.sample_plans.map((plan, index) => (
        <ReferenceClip
          key={plan.id}
          name={t("refSampleN", { number: index + 1, idea: plan.idea })}
          url={draft.samples.find((row) => row.sample_id === plan.id)?.media_url}
          active={plan.id === shownId && draft.sample_plans.length > 1}
        />
      ))}
    </aside>
  )
}

/** The job in flight: what is being waited for, how long so far, and the ways out. */
function RunningJob({ draft, edits }: { draft: Draft; edits: ReturnType<typeof useWorkshopEdits> }) {
  const t = useWorkshopText()
  const message = useWorkshopErrorMessage()
  const preparingImages = draft.active?.status === "preparing_images"
  if (!draft.active) return null
  return (
    <div className="border-hair bg-hairsoft flex flex-wrap items-center justify-between gap-3 rounded-lg border p-3">
      <div className="grid gap-1 text-sm">
        <Waiting
          key={draft.active.request_id}
          text={preparingImages ? t("preparingSampleImages") : t(`actions.${draft.active.action}`)}
        />
        <span className="text-n700">
          {t(preparingImages ? "waitJob.images" : `waitJob.${draft.active.action}`)}
        </span>
        <span className="text-n600">{t("runningHint")}</span>
      </div>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className={button}
          disabled={edits.busy}
          onClick={() => edits.run({ action: "refresh" })}
        >
          <Busy on={doing(edits.running, "refresh")}>{t("checkProgress")}</Busy>
        </button>
        {draft.active.status !== "outcome_unknown" && (
          <button
            type="button"
            className={button}
            disabled={preparingImages ? edits.imageExitBusy : edits.busy}
            onClick={() => (preparingImages ? edits.exitImages : edits.run)({ action: "cancel" })}
          >
            <Busy on={doing(edits.running, "cancel") || edits.imageExitBusy}>{t("cancelJob")}</Busy>
          </button>
        )}
      </div>
      {preparingImages && !!draft.active.image_tasks?.length && (
        <ul aria-label={t("sampleImageProgress")} className="grid w-full gap-2 text-sm">
          {draft.active.image_tasks.map((image) => (
            <li key={image.role} className="text-n700 flex flex-wrap gap-2">
              <span className="font-medium">{image.name ?? sampleImageRole(t, image.role)}</span>
              <span>{t(`sampleImageStatus.${image.status}`)}</span>
              {image.source === "uploaded" && <span>{t("sampleImageSource.uploaded")}</span>}
              {image.source === "generated" && image.status === "ready" && (
                <span>{t("sampleImageSource.generated")}</span>
              )}
              {image.error && <span className="text-dangerink break-words">{message(image.error)}</span>}
            </li>
          ))}
        </ul>
      )}
      {!!draft.active.parts?.length && (
        <ul aria-label={t("segments.progress")} className="grid w-full gap-2 text-sm">
          {draft.active.parts.map((part) => (
            <li className="text-n700 flex flex-wrap gap-2" key={part.segment}>
              <span className="font-medium">{t("segments.number", { number: part.segment })}</span>
              <span>{t(`job.${part.status}`)}</span>
              {part.error && <span className="text-dangerink break-words">{message(part.error)}</span>}
            </li>
          ))}
        </ul>
      )}
      {(draft.active.status === "outcome_unknown" || (preparingImages && draft.active.can_abandon)) && (
        <AbandonRequest
          key={draft.active.request_id}
          busy={preparingImages ? edits.imageExitBusy : edits.busy}
          run={preparingImages ? edits.exitImages : edits.run}
          stalledImages={preparingImages}
        />
      )}
    </div>
  )
}

function DraftStages({
  draft,
  select,
  upload,
  close,
  onRemoved,
}: {
  draft: Draft
  select: (id: string) => void
  upload: UploadWorkshopAsset
  close: () => void
  onRemoved: () => void
}) {
  const t = useWorkshopText()
  const { tx } = useMediaText()
  const message = useWorkshopErrorMessage()
  const [step, setStep] = useWorkshopStep(draft)
  const [uploadCount, setUploadCount] = useState(0)
  const edits = useWorkshopEdits(draft, select)
  const flow = useSaveAndContinue()
  const [sampleId, setSampleId] = useState<string>()
  const [chat, setChat] = useState(() => typeof window === "undefined" || window.innerWidth >= 1280)
  const props = { draft, ...edits, busy: edits.busy || uploadCount > 0, commit: flow.register }
  const uploadCurrent: UploadAsset = async (file, progress) => {
    setUploadCount((count) => count + 1)
    try {
      return await upload(draft.session_id, file, progress)
    } finally {
      setUploadCount((count) => count - 1)
    }
  }
  const currentStep = draft.status === "draft" ? step : "submit"

  const position = steps.indexOf(currentStep)
  const locked = draft.status !== "draft"
  const body = useRef<HTMLDivElement>(null)
  const go = (value: Step) => {
    setStep(value)
    body.current?.scrollTo({ top: 0 })
  }
  const next = () => void flow.saved().then((ok) => ok && go(steps[position + 1]))
  const stage = (current: boolean): StageProps => ({ ...props, current })

  return (
    <>
      <header className="border-hair grid gap-4 border-b px-5 pt-5 pb-4 sm:px-7">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h2 className="text-ink min-w-0 text-xl font-semibold break-words">{draft.title}</h2>
            <span className="bg-hairsoft text-n700 rounded-full px-2.5 py-1 text-xs font-medium">
              {tx(`states.${draft.status}`)}
            </span>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <TemplateDeleteButton
              path={workshopPath(draft.id)}
              title={draft.title}
              status={draft.status}
              disabled={props.busy || Boolean(draft.active)}
              onRemoved={onRemoved}
            />
            <button
              type="button"
              className="text-n700 hover:bg-hairsoft -m-1.5 rounded-full p-1.5"
              aria-label={t("closeWorkshop")}
              onClick={close}
            >
              <X size={20} aria-hidden="true" />
            </button>
          </div>
        </div>
        <nav className="flex flex-wrap items-center gap-x-1 gap-y-2" aria-label={t("steps.label")}>
          {steps.map((value, index) => (
            <span key={value} className="flex items-center gap-1">
              {index > 0 && <span className="bg-hair mx-1 hidden h-px w-6 sm:block" aria-hidden="true" />}
              <button
                type="button"
                className={cn(
                  "text-n600 flex items-center gap-2 rounded-full py-1 pr-3 pl-1 text-sm font-medium",
                  currentStep === value && "bg-hairsoft text-ink",
                )}
                aria-current={currentStep === value ? "step" : undefined}
                onClick={() => go(value)}
                disabled={locked && value !== "submit"}
              >
                <span
                  aria-hidden="true"
                  className={cn(
                    "border-hair grid size-6 place-items-center rounded-full border text-xs",
                    currentStep === value && "bg-ink text-bg border-ink",
                    index < position && "bg-hairsoft text-ink",
                  )}
                >
                  {index < position ? <Check size={13} /> : index + 1}
                </span>
                {t(`steps.${value}`)}
              </button>
            </span>
          ))}
          <button
            type="button"
            className={cn(button, "ml-auto", chat && "border-a700 text-a700")}
            aria-pressed={chat}
            onClick={() => setChat((open) => !open)}
          >
            {t("chatToggle")}
          </button>
        </nav>
      </header>
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        <div ref={body} className="scr min-h-0 min-w-0 flex-1 overflow-y-auto px-5 py-5 sm:px-7">
          <div className="grid items-start gap-5 lg:grid-cols-[16rem_minmax(0,1fr)]">
            <ReferencePane draft={draft} sampleId={sampleId} />
            <div className="grid min-w-0 content-start gap-4">
              <RunningJob draft={draft} edits={edits} />
              {draft.rejection_reason && (
                <div className="border-hair rounded-lg border p-3 text-sm">
                  <p className="font-medium">{t("rejectionReason")}</p>
                  <p className="break-words whitespace-pre-wrap">{draft.rejection_reason}</p>
                </div>
              )}
              {draft.step_image_error && <SampleImageFailure error={draft.step_image_error} />}
              {(edits.error || (!draft.step_image_error && draft.step_error)) && (
                <p className="text-dangerink text-sm" role="alert">
                  {message(edits.error || draft.step_error)}
                </p>
              )}
              <div hidden={currentStep !== "source" && currentStep !== "whitebox"}>
                <SourceStage
                  part={currentStep === "whitebox" ? "whitebox" : "source"}
                  key={JSON.stringify([
                    draft.source_asset_id,
                    draft.whitebox_prompt,
                    draft.retain_source_audio,
                    draft.start_sec,
                    draft.duration_sec,
                    draft.segment_starts,
                    draft.aspect_ratio,
                  ])}
                  {...stage(position < 2)}
                  upload={uploadCurrent}
                />
              </div>
              <div hidden={currentStep !== "rules"}>
                <RulesStage
                  key={JSON.stringify([draft.duration_sec, draft.rules])}
                  {...stage(currentStep === "rules")}
                />
                {currentStep === "rules" && <OriginalSoundtrackSetting {...stage(true)} />}
                {currentStep === "rules" && whiteboxesReady(draft) && !draft.use_original_soundtrack && (
                  <VoiceReferenceStage
                    key={JSON.stringify(draft.voice_reference)}
                    draft={draft}
                    busy={props.busy || locked}
                    save={edits.save}
                    upload={uploadCurrent}
                  />
                )}
              </div>
              <div hidden={currentStep !== "samples"}>
                <SamplesStage
                  key={JSON.stringify([draft.duration_sec, draft.sample_plans, draft.rules?.skeleton])}
                  {...stage(currentStep === "samples")}
                  upload={uploadCurrent}
                  selected={sampleId}
                  select={setSampleId}
                />
              </div>
              <div hidden={currentStep !== "submit"}>
                <PublishStage
                  key={JSON.stringify([draft.title, draft.scene, draft.scenes, draft.industries, draft.tags])}
                  {...stage(currentStep === "submit")}
                />
              </div>
            </div>
          </div>
        </div>
        {chat && <ChatPanel draft={draft} step={currentStep} sampleId={sampleId} upload={uploadCurrent} />}
      </div>
      <StepFooter step={currentStep} locked={locked} moving={flow.moving} go={go} next={next} close={close} />
    </>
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
    <form onSubmit={submit} className="flex min-w-0 flex-wrap items-end gap-3">
      <label className="grid min-w-48 flex-1 gap-1.5 text-sm">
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
  const navigate = useNavigate()
  const close = () => void navigate(paths.mediaWorkshop())
  const removed = () => {
    close()
    cache.removeQueries({ queryKey: [...scope, id], exact: true })
  }
  const forbidden = list.error instanceof ApiError && list.error.status === 403
  const missing = detail.error instanceof ApiError && detail.error.status === 404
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
            {list.isPending && <Waiting text={loading} />}
            {list.isSuccess && (
              <div className="grid gap-5">
                <div className={panel}>
                  <NewDraft create={create.mutate} pending={create.isPending} />
                </div>
                {list.data.items.length ? (
                  <nav className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3" aria-label={t("drafts")}>
                    {list.data.items.map((draft) => (
                      <Link
                        key={draft.id}
                        to={paths.mediaWorkshop(draft.id)}
                        aria-current={id === draft.id ? "page" : undefined}
                        className={cn(panel, "hover:bg-hairsoft grid gap-2")}
                      >
                        <span className="text-ink font-medium break-words">{draft.title}</span>
                        <span className="bg-hairsoft text-n700 w-fit rounded-full px-2.5 py-1 text-xs font-medium">
                          {tx(`states.${draft.status}`)}
                        </span>
                      </Link>
                    ))}
                  </nav>
                ) : (
                  <p className="text-n600 text-sm">{t("chooseDraft")}</p>
                )}
              </div>
            )}
            <Dialog
              open={!!id}
              onClose={close}
              label={detail.data?.title ?? t("title")}
              explicitClose
              panelClassName="h-[92dvh] w-[104rem] overflow-hidden"
            >
              {detail.data && !missing ? (
                <DraftStages
                  key={detail.data.id}
                  draft={detail.data}
                  select={select}
                  upload={upload}
                  close={close}
                  onRemoved={removed}
                />
              ) : (
                <div className="grid flex-1 place-items-center gap-3 p-8">
                  {detail.isPending && <Waiting text={t("waitOpening")} />}
                  <button type="button" className={button} onClick={close}>
                    {t("closeWorkshop")}
                  </button>
                </div>
              )}
            </Dialog>
          </>
        )}
      </section>
    </div>
  )
}
