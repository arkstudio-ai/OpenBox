import type { ReactNode } from "react"
import { useTranslation } from "react-i18next"
import { ApiError } from "@/shared/api/http"
import { formatNumber } from "@/shared/lib/format"
import { Spinner } from "@/shared/ui/Spinner"

export const inputClass = "border-hair bg-bg text-ink min-w-0 rounded-xl border px-3 py-2.5 text-sm"
export const actionClass = "bg-ink text-bg rounded-full px-4 py-2.5 text-sm font-medium disabled:opacity-45"
export const secondaryClass = "border-hair text-ink rounded-full border px-3 py-2 text-sm disabled:opacity-45"

export function money(fen: number) {
  return `¥${formatNumber(fen / 100)}`
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="text-n700 grid min-w-0 gap-1.5 text-sm">
      {label}
      {children}
    </label>
  )
}

export function CommandError({ error }: { error: unknown }) {
  const { t } = useTranslation("reseller")
  if (!error) return null
  return (
    <p role="alert" className="text-danger text-sm">
      {error instanceof ApiError ? t(`errors.${error.code}`, { defaultValue: t("failed") }) : t("failed")}
    </p>
  )
}

export function Table({ headers, children }: { headers: string[]; children: ReactNode }) {
  return (
    <div className="border-hair bg-card overflow-x-auto rounded-2xl border">
      <table className="w-full border-collapse text-start text-sm [&_td]:px-4 [&_td]:py-3 [&_th]:px-4 [&_th]:py-3">
        <thead className="bg-n100 text-n700">
          <tr>
            {headers.map((label, index) => (
              <th key={index} scope="col" className="text-start font-medium">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-hair divide-y">{children}</tbody>
      </table>
    </div>
  )
}

export function PageState({
  busy,
  error,
  count,
  total,
  size,
  page,
  setPage,
  children,
}: {
  busy: boolean
  error: unknown
  count: number
  total: number
  size: number
  page: number
  setPage: (value: number) => void
  children: ReactNode
}) {
  const { t } = useTranslation("reseller")
  if (busy) return <Spinner className="size-6 self-center" />
  if (error) return <CommandError error={error} />
  return (
    <>
      {count ? (
        children
      ) : (
        <p className="border-hair text-n600 rounded-2xl border p-5 text-sm">{t("empty")}</p>
      )}
      {(page > 1 || total > size) && (
        <div className="flex items-center justify-between gap-2">
          <span className="text-n600 text-xs">{t("pageCount", { page, total })}</span>
          <div className="flex gap-2">
            <button className={secondaryClass} disabled={page <= 1} onClick={() => setPage(page - 1)}>
              {t("previous")}
            </button>
            <button
              className={secondaryClass}
              disabled={page * size >= total}
              onClick={() => setPage(page + 1)}
            >
              {t("next")}
            </button>
          </div>
        </div>
      )}
    </>
  )
}
