import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ApiError, http } from "@/shared/api/http"
import { useApiErrorMessage } from "@/shared/hooks/useApiErrorMessage"
import { formatDateTime } from "@/shared/lib/format"
import { Dialog, DialogActions, DialogTitle } from "@/shared/ui/Dialog"
import { MEDIA, useMediaScope } from "./api"
import { button, field, primary, useMediaText } from "./shared"

const endpoint = `${MEDIA}/admin/motion/assembly-retries`
const pageSize = 30

interface AssemblyRetry {
  job_id: string
  workspace_id: string
  session_id: string
  failed_at: string
  failure_code: string | null
}

function AssemblyRetryDialog({
  job,
  close,
  refresh,
  onSaved,
}: {
  job: AssemblyRetry
  close: () => void
  refresh: () => void
  onSaved: (reopened: boolean) => void
}) {
  const { tx: t } = useMediaText()
  const errorMessage = useApiErrorMessage()
  const [reason, setReason] = useState("")
  const save = useMutation({
    mutationFn: () =>
      http.post<{ reopened: boolean }>(`${endpoint}/${encodeURIComponent(job.job_id)}/retry`, {
        failed_at: job.failed_at,
        reason: reason.trim(),
      }),
    onSuccess: ({ reopened }) => {
      refresh()
      onSaved(reopened)
      close()
    },
    onError: refresh,
  })
  const unavailable = save.error instanceof ApiError && [404, 409].includes(save.error.status)

  return (
    <Dialog open label={t("assemblyRetry.title")} onClose={() => !save.isPending && close()}>
      <DialogTitle>{t("assemblyRetry.title")}</DialogTitle>
      <p className="text-n700 text-sm">{t("assemblyRetry.reuse")}</p>
      <p className="text-n600 text-sm break-all">{job.job_id}</p>
      {!unavailable && (
        <label className="grid gap-1 text-sm">
          {t("reviewReason")}
          <textarea
            className={field}
            value={reason}
            maxLength={1000}
            rows={3}
            disabled={save.isPending}
            onChange={(event) => setReason(event.target.value)}
          />
        </label>
      )}
      {save.error && (
        <p role="alert" className="text-dangerink text-sm">
          {errorMessage(save.error)}
        </p>
      )}
      <DialogActions>
        <button type="button" className={button} disabled={save.isPending} onClick={close}>
          {t("close")}
        </button>
        {!unavailable && (
          <button
            type="button"
            className={primary}
            disabled={save.isPending || !reason.trim()}
            onClick={() => save.mutate()}
          >
            {t("assemblyRetry.confirm")}
          </button>
        )}
      </DialogActions>
    </Dialog>
  )
}

export function AdminMotionAssemblyRetries() {
  const { tx: t } = useMediaText()
  const scope = useMediaScope()
  const cache = useQueryClient()
  const errorMessage = useApiErrorMessage()
  const key = [...scope, "assembly-retries"]
  const [page, setPage] = useState(0)
  const [selected, setSelected] = useState<AssemblyRetry>()
  const [notice, setNotice] = useState<"queued" | "alreadyQueued">()
  const query = useQuery({
    queryKey: [...key, page],
    queryFn: ({ signal }) =>
      http.get<{ items: AssemblyRetry[]; total: number }>(
        `${endpoint}?limit=${pageSize}&offset=${page * pageSize}`,
        { signal },
      ),
  })
  const hasNext = (query.data?.total ?? 0) > (page + 1) * pageSize

  return (
    <section aria-label={t("assemblyRetry.title")} className="flex min-w-0 flex-col gap-3">
      {notice && <p role="status">{t(`assemblyRetry.${notice}`)}</p>}
      {query.error && <p role="alert">{errorMessage(query.error)}</p>}
      {query.isPending && <p role="status">{t("loading")}</p>}
      {query.data?.items.length === 0 && <p className="text-n600 text-sm">{t("assemblyRetry.empty")}</p>}
      {query.data?.items.map((job) => (
        <article
          key={job.job_id}
          className="border-hair bg-card flex flex-wrap items-center justify-between gap-3 rounded-xl border p-4 text-sm"
        >
          <div className="grid min-w-0 gap-1">
            <p className="font-medium break-all">{job.job_id}</p>
            <p className="text-n600 break-all">
              {job.workspace_id} · {job.session_id} · {formatDateTime(job.failed_at)}
            </p>
            {job.failure_code && <p className="text-n600 break-words">{job.failure_code}</p>}
          </div>
          <button
            type="button"
            className={button}
            onClick={() => {
              setSelected(job)
              setNotice(undefined)
            }}
          >
            {t("assemblyRetry.title")}
          </button>
        </article>
      ))}
      {(page > 0 || hasNext) && (
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={page === 0} onClick={() => setPage(page - 1)}>
            {t("previous")}
          </button>
          <button type="button" className={button} disabled={!hasNext} onClick={() => setPage(page + 1)}>
            {t("next")}
          </button>
        </div>
      )}
      {selected && (
        <AssemblyRetryDialog
          key={selected.job_id}
          job={selected}
          close={() => setSelected(undefined)}
          refresh={() => void cache.invalidateQueries({ queryKey: key })}
          onSaved={(reopened) => setNotice(reopened ? "queued" : "alreadyQueued")}
        />
      )}
    </section>
  )
}
