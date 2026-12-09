import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router"
import { useMutation } from "@tanstack/react-query"
import { ConfirmDialog, type FleetConfirm } from "@/features/admin/ConfirmDialog"
import { SectionCard } from "@/features/admin-billing/components/SectionCard"
import { http } from "@/shared/api/http"
import { formatAmount } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { refundAdminPath, useAdminResellerCommand, type RefundQuote } from "./api"
import { AdminField, buttonClass, fieldClass, OperatorError, yuan } from "./OperatorUI"

export function RefundPanel() {
  const { t } = useTranslation("admin-resellers")
  const [orderId, setOrderId] = useState("")
  const [confirmation, setConfirmation] = useState<FleetConfirm | null>(null)
  const quote = useMutation({
    mutationFn: (id: string) => http.get<RefundQuote>(`${refundAdminPath(id)}/refund-quote`),
  })
  const refund = useAdminResellerCommand<RefundQuote>()
  const voided = useAdminResellerCommand<{ order_id: string; status: "voided" }>()
  const busy = quote.isPending || refund.isPending || voided.isPending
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
            voided.reset()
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
                voided.reset()
              }}
              maxLength={64}
              disabled={busy}
              required
            />
          </AdminField>
          <button
            className={buttonClass}
            type="submit"
            disabled={!orderId.trim() || busy}
          >
            {t("quoteRefund")}
          </button>
          <Link className="text-n600 text-sm underline" to={paths.adminBilling("orders")}>
            {t("findOrder")}
          </Link>
        </form>
        <OperatorError error={quote.error} />
        {voided.data?.order_id === orderId.trim() && <p role="status">{t("refundVoided")}</p>}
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
                    {formatAmount(Number(amount.used_ratios[factor]) * 100, 2)}%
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
                  disabled={busy || amount.refund_fen <= 0}
                  onClick={() =>
                    setConfirmation({
                      body: t(amount.status === "pending" ? "confirmRetryRefund" : "confirmRefund", {
                        amount: yuan(amount.refund_fen),
                      }),
                      run: () => refund.mutate({
                        path: `${refundAdminPath(amount.order_id)}/refund`,
                        body: { expected_amount_fen: amount.refund_fen },
                      }, { onError: () => quote.mutate(amount.order_id) }),
                      danger: true,
                    })
                  }
                >
                  {t(amount.status === "pending" ? "retryRefund" : "submitRefund")}
                </button>
                {amount.status === "pending" && amount.request_id && (
                  <button
                    type="button"
                    className="text-danger justify-self-start text-sm underline"
                    disabled={busy}
                    onClick={() => setConfirmation({
                      body: t("confirmVoidRefund"),
                      run: () => voided.mutate({
                        path: `${refundAdminPath(amount.order_id)}/refund/void`,
                        body: { request_id: amount.request_id },
                      }, {
                        onSuccess: () => {
                          refund.reset()
                          quote.reset()
                        },
                        // The request may have been paid, retried or replaced
                        // meanwhile; show what the order holds now.
                        onError: () => {
                          refund.reset()
                          quote.mutate(amount.order_id)
                        },
                      }),
                      danger: true,
                    })}
                  >
                    {t("voidRefund")}
                  </button>
                )}
              </>
            )}
            <OperatorError error={refund.error} />
            <OperatorError error={voided.error} />
          </div>
        </SectionCard>
      )}
      <ConfirmDialog pending={confirmation} onClose={() => setConfirmation(null)} />
    </div>
  )
}
