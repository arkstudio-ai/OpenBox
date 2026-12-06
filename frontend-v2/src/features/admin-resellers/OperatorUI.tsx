import type { ReactNode } from "react"
import { useTranslation } from "react-i18next"
import { ApiError } from "@/shared/api/http"
import { formatFen } from "@/features/admin-billing/lib/money"
import i18n from "@/shared/i18n"
import { Spinner } from "@/shared/ui/Spinner"

export const fieldClass = "border-hair bg-bg min-w-0 rounded-lg border px-3 py-2 text-sm"
export const buttonClass = "bg-ink text-bg rounded-full px-4 py-2 text-sm font-medium disabled:opacity-45"
export const plainButtonClass = "border-hair rounded-full border px-3 py-2 text-sm disabled:opacity-45"

export function yuan(value: number) {
  return formatFen(value, "CNY", i18n.language || "zh-CN")
}

export function OperatorError({ error }: { error: unknown }) {
  const { t } = useTranslation("admin-resellers")
  if (!error) return null
  return (
    <p role="alert" className="text-danger text-sm">
      {error instanceof ApiError ? t(`errors.${error.code}`, { defaultValue: t("failed") }) : t("failed")}
    </p>
  )
}

export function AdminField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="text-n700 grid min-w-0 gap-1 text-sm">
      {label}
      {children}
    </label>
  )
}

export function OperatorTable({ cols, children }: { cols: string[]; children: ReactNode }) {
  return (
    <div className="border-hair bg-card overflow-x-auto rounded-xl border">
      <table className="w-full text-sm [&_td]:px-3 [&_td]:py-3 [&_th]:px-3 [&_th]:py-3">
        <thead className="bg-n100 text-n700">
          <tr>
            {cols.map((col, index) => (
              <th key={index} scope="col" className="text-start font-medium">
                {col}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-hair divide-y">{children}</tbody>
      </table>
    </div>
  )
}

export function AdminPageControls({
  page,
  size,
  total,
  onPage,
}: {
  page: number
  size: number
  total: number
  onPage: (page: number) => void
}) {
  const { t } = useTranslation("admin-resellers")
  if (page === 1 && total <= size) return null
  return (
    <div className="flex justify-end gap-2">
      <button className={plainButtonClass} disabled={page <= 1} onClick={() => onPage(page - 1)}>
        {t("previous")}
      </button>
      <button className={plainButtonClass} disabled={page * size >= total} onClick={() => onPage(page + 1)}>
        {t("next")}
      </button>
    </div>
  )
}

export function DataState({
  busy,
  error,
  count,
  children,
}: {
  busy: boolean
  error: unknown
  count: number
  children: ReactNode
}) {
  const { t } = useTranslation("admin-resellers")
  if (busy) return <Spinner className="size-5" />
  if (error) return <OperatorError error={error} />
  return count ? children : <p className="text-n600 text-sm">{t("empty")}</p>
}
