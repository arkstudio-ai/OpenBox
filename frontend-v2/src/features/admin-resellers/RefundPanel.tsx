import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router"
import { useMutation } from "@tanstack/react-query"
import { SectionCard } from "@/features/admin-billing/components/SectionCard"
import { http } from "@/shared/api/http"
import { formatNumber } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { refundAdminPath, useAdminResellerCommand, type RefundQuote } from "./api"
import { AdminField, buttonClass, fieldClass, OperatorError, yuan } from "./OperatorUI"

export function RefundPanel() {
  const { t } = useTranslation("admin-resellers")
  const [orderId, setOrderId] = useState("")
  const quote = useMutation({
    mutationFn: (id: string) => http.get<RefundQuote>(`${refundAdminPath(id)}/refund-quote`),
  })
  const refund = useAdminResellerCommand<RefundQuote>()
  const selected = refund.data ?? quote.data
  const amount = selected?.order_id === orderId.trim() ? selected : undefined

  return (
    <div className="grid gap-4">
      <SectionCard title={t("quoteRefund")}>
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(event) => {
            event.preventDefault()
            refund.reset()
            quote.mutate(orderId.trim())
          }}
        >
          <AdminField label={t("orderId")}>
            <input
              value={orderId}
              className={fieldClass}
              onChange={(event) => {
                setOrderId(event.target.value)
                refund.reset()
                quote.reset()
              }}
              maxLength={64}
              disabled={refund.isPending}
              required
            />
          </AdminField>
          <button
            className={buttonClass}
            type="submit"
            disabled={!orderId.trim() || quote.isPending || refund.isPending}
          >
            {t("quoteRefund")}
          </button>
          <Link className="text-n600 text-sm underline" to={paths.adminBilling("orders")}>
            {t("findOrder")}
          </Link>
        </form>
        <OperatorError error={quote.error} />
      </SectionCard>
      {amount && (
        <SectionCard title={t("refundAmount", { amount: yuan(amount.refund_fen) })}>
          <div className="grid gap-4">
            <p className="text-n600 text-sm">{t("originalPaid", { amount: yuan(amount.paid_fen) })}</p>
            <dl className="grid gap-2 sm:grid-cols-3">
              {(["video", "gpt", "days"] as const).map((factor) => (
                <div key={factor} className="border-hair grid gap-1 rounded-xl border p-3">
                  <dt className="text-n600 text-sm">{t(`factors.${factor}`)}</dt>
                  <dd className="text-ink text-lg font-medium">
                    {formatNumber(Number(amount.used_ratios[factor]) * 100)}%
                  </dd>
                </div>
              ))}
            </dl>
            <p className="text-n700 text-sm">
              {t("refundFactor", { factor: t(`factors.${amount.limiting_factor}`) })}
            </p>
            {amount.status === "refunded" ? (
              <p className="text-ink text-sm" role="status">
                {t("refundFinished")}
              </p>
            ) : (
              <>
                {amount.status === "pending" && <p className="text-n700 text-sm">{t("refundPending")}</p>}
                <button
                  type="button"
                  className={buttonClass + " justify-self-start"}
                  disabled={refund.isPending || quote.isPending || amount.refund_fen <= 0}
                  onClick={() =>
                    refund.mutate({
                      path: `${refundAdminPath(amount.order_id)}/refund`,
                      body: { expected_amount_fen: amount.refund_fen },
                    })
                  }
                >
                  {t(amount.status === "pending" ? "retryRefund" : "submitRefund")}
                </button>
              </>
            )}
            <OperatorError error={refund.error} />
          </div>
        </SectionCard>
      )}
    </div>
  )
}
