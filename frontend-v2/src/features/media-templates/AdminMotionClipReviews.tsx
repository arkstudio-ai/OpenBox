import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ApiError, http } from "@/shared/api/http"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { formatDateTime } from "@/shared/lib/format"
import { Dialog, DialogActions, DialogTitle } from "@/shared/ui/Dialog"
import { MEDIA, useMediaScope } from "./api"
import { button, field, primary, useMediaText } from "./shared"

const endpoint = `${MEDIA}/admin/motion/clip-reviews`
const statuses = ["pending", "retry_requested", "bad"] as const
type Status = (typeof statuses)[number]
type Decision = "retry" | "bad"

interface ClipReview {
  review_id: string
  job_id: string
  workspace_id: string
  shot: number
  provider_task_id: string | null
  status: Status
  reason: string
  opened_at: string
  decision_reason: string | null
  decided_by: string | null
  decided_at: string | null
}

function ClipReviewDialog({
  review,
  close,
  refresh,
}: {
  review: ClipReview
  close: () => void
  refresh: () => void
}) {
  const { tx: t } = useMediaText()
  const errorMessage = useApiErrorMessage()
  const scope = useMediaScope()
  const [decision, setDecision] = useState<Decision>()
  const [reason, setReason] = useState("")
  const location = `${endpoint}/${encodeURIComponent(review.job_id)}`
  const title = t("clipReview.shot", { shot: review.shot })
  const preview = useQuery({
    queryKey: [...scope, "clip-review-preview", review.review_id],
    queryFn: ({ signal }) => http.get<{ media_url: string }>(`${location}/preview`, { signal }),
    retry: false,
    gcTime: 0,
  })
  const save = useMutation({
    mutationFn: (choice: Decision) =>
      http.post(`${location}/decision`, {
        review_id: review.review_id,
        decision: choice,
        reason: reason.trim(),
      }),
    onSuccess: () => {
      refresh()
      close()
    },
    onError: refresh,
  })
  const wasResolved = save.error instanceof ApiError && save.error.status === 409

  return (
    <Dialog open wide onClose={() => !save.isPending && close()} label={title}>
      <DialogTitle>{title}</DialogTitle>
      <p className="text-n600 text-sm break-all">
        {t("clipReview.task")} {review.provider_task_id ?? review.job_id}
      </p>
      {preview.isPending && <p role="status">{t("loading")}</p>}
      {preview.error && <p role="status">{t("clipReview.noPreview")}</p>}
      {preview.data && (
        <video
          src={preview.data.media_url}
          aria-label={title}
          controls
          playsInline
          preload="metadata"
          className="bg-n900 max-h-[45vh] w-full rounded-lg"
        />
      )}
      {review.decided_at && (
        <p className="text-n700 text-sm break-words">
          {formatDateTime(review.decided_at)} · {review.decided_by} · {review.decision_reason}
        </p>
      )}
      {review.status === "pending" && !wasResolved && (
        <>
          <div className="flex flex-wrap gap-2">
            {(["bad", "retry"] as const).map((choice) => (
              <button
                key={choice}
                type="button"
                className={decision === choice ? primary : button}
                aria-pressed={decision === choice}
                disabled={save.isPending}
                onClick={() => setDecision(choice)}
              >
                {t(`clipReview.decision.${choice}`)}
              </button>
            ))}
          </div>
          {decision && (
            <label className="grid gap-1 text-sm">
              {t("reviewReason")}
              <textarea
                className={field}
                value={reason}
                maxLength={1000}
                rows={3}
                onChange={(event) => setReason(event.target.value)}
                disabled={save.isPending}
              />
            </label>
          )}
        </>
      )}
      {save.error && (
        <p role="alert" className="text-dangerink text-sm">
          {wasResolved ? t("clipReview.alreadyHandled") : errorMessage(save.error)}
        </p>
      )}
      <DialogActions>
        <button type="button" className={button} disabled={save.isPending} onClick={close}>
          {t("close")}
        </button>
        {decision && !wasResolved && (
          <button
            type="button"
            className={primary}
            disabled={save.isPending || !reason.trim()}
            onClick={() => save.mutate(decision)}
          >
            {t("clipReview.confirm")}
          </button>
        )}
      </DialogActions>
    </Dialog>
  )
}

const pageSize = 30

export function AdminMotionClipReviews() {
  const { tx: t } = useMediaText()
  const errorMessage = useApiErrorMessage()
  const cache = useQueryClient()
  const scope = useMediaScope()
  const key = [...scope, "clip-reviews"]
  const [status, setStatus] = useState<Status>("pending")
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState<ClipReview>()
  const query = useQuery({
    queryKey: [...key, status, page],
    queryFn: ({ signal }) =>
      http.get<{ items: ClipReview[]; total: number }>(
        `${endpoint}?status=${status}&limit=${pageSize}&offset=${page * pageSize}`,
        { signal },
      ),
  })

  return (
    <section className="flex min-w-0 flex-col gap-3">
      <label className="flex max-w-52 flex-col gap-1 text-sm">
        {t("state")}
        <select
          className={field}
          value={status}
          onChange={(event) => {
            setStatus(event.target.value as Status)
            setPage(0)
          }}
        >
          {statuses.map((value) => (
            <option key={value} value={value}>
              {t(`clipReview.status.${value}`)}
            </option>
          ))}
        </select>
      </label>
      {query.error && <p role="alert">{errorMessage(query.error)}</p>}
      {query.isPending && <p role="status">{t("loading")}</p>}
      {query.data?.items.length === 0 && <p className="text-n600 text-sm">{t("clipReview.empty")}</p>}
      {query.data?.items.map((review) => (
        <article
          key={review.review_id}
          className="border-hair bg-card flex flex-wrap items-center justify-between gap-3 rounded-xl border p-4 text-sm"
        >
          <div className="grid min-w-0 gap-1">
            <div className="font-medium">
              {t("clipReview.shot", { shot: review.shot })} · {t(`clipReview.status.${review.status}`)}
            </div>
            <p className="text-n600 break-all">
              {review.workspace_id} · {review.job_id} · {formatDateTime(review.opened_at)}
            </p>
            <p>{t(`clipReview.reason.${review.reason}`)}</p>
          </div>
          <button type="button" className={button} onClick={() => setSelected(review)}>
            {t("clipReview.open")}
          </button>
        </article>
      ))}
      {(page > 0 || (query.data?.total ?? 0) > (page + 1) * pageSize) && (
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={page === 0} onClick={() => setPage(page - 1)}>
            {t("previous")}
          </button>
          <button
            type="button"
            className={button}
            disabled={(query.data?.total ?? 0) <= (page + 1) * pageSize}
            onClick={() => setPage(page + 1)}
          >
            {t("next")}
          </button>
        </div>
      )}
      {selected && (
        <ClipReviewDialog
          key={selected.review_id}
          review={selected}
          close={() => setSelected(undefined)}
          refresh={() => void cache.invalidateQueries({ queryKey: key })}
        />
      )}
    </section>
  )
}
