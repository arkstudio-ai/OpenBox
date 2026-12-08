import { useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Check } from "lucide-react"
import { useCreatePaymentOrder, usePaymentProviders, usePaymentQuote } from "@/shared/api/billing"
import type { BillingPlans, BillingSubscription } from "@/shared/api/billing"
import { formatCredits, formatDateTime, formatNumber } from "@/shared/lib/format"
import { cn } from "@/shared/lib/cn"
import { useCheckoutRedirect } from "../hooks/useCheckoutRedirect"
import { CouponField, CouponPrice, couponError, useCoupon } from "./CheckoutCoupon"
import { PaymentChannelPicker } from "./PaymentChannelPicker"

export function PlanOptions({
  catalog,
  subscription,
  initialCoupon = "",
}: {
  catalog: BillingPlans
  subscription: BillingSubscription
  initialCoupon?: string
}) {
  const { t } = useTranslation("billing")
  const [selectedProvider, setSelectedProvider] = useState("")
  const providers = usePaymentProviders()
  const create = useCreatePaymentOrder()
  const redirect = useCheckoutRedirect()
  const attempt = useRef<{ params: string; key: string } | null>(null)
  const coupon = useCoupon(initialCoupon)
  const channels = providers.data?.items ?? []
  const provider =
    channels.find((item) => item.id === selectedProvider)?.id ??
    channels.find((item) => item.id === "alipay")?.id ??
    channels[0]?.id ??
    ""
  const quoteBody =
    provider && coupon.ready && subscription.can_manage
      ? {
          kind: "subscription" as const,
          cycle: "monthly" as const,
          provider,
          coupon_code: coupon.code || undefined,
        }
      : null
  const proQuote = usePaymentQuote(quoteBody && coupon.code ? { ...quoteBody, plan_id: "pro" } : null)
  const maxQuote = usePaymentQuote(
    quoteBody && (coupon.code || subscription.upgrade_to_max) ? { ...quoteBody, plan_id: "max" } : null,
  )
  const scheduledStart = subscription.queued.at(-1)?.ends_at ?? subscription.ends_at
  return (
    <section className="flex min-w-0 flex-col gap-4" aria-label={t("tabs.purchase")}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-lg font-medium">{t("plans.title")}</h1>
        {channels.length > 0 && (
          <PaymentChannelPicker providers={channels} value={provider} onChange={setSelectedProvider} />
        )}
      </div>
      {provider && subscription.can_manage && <CouponField coupon={coupon} kind="subscription" />}
      <div className="grid min-w-0 grid-cols-1 gap-3 @min-[680px]/billing:grid-cols-3">
        {catalog.plans.map((plan) => {
          const quote = plan.id === "pro" ? proQuote : maxQuote
          const needsQuote =
            plan.id !== "free" && (!!coupon.code || (plan.id === "max" && subscription.upgrade_to_max))
          const quoted = quoteBody && !quote.isError && !quote.isFetching ? quote.data?.amount_fen : undefined
          const upgrading = quote.data?.upgrade === true
          return (
            <article
              key={plan.id}
              aria-label={t(`plans.names.${plan.id}`)}
              className={cn(
                "bg-card flex min-w-0 flex-col gap-4 rounded-xl border p-5",
                plan.recommended ? "border-ink" : "border-hair",
              )}
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-base font-medium">{t(`plans.names.${plan.id}`)}</h2>
                {plan.id === subscription.plan_id ? (
                  <span className="bg-n200 text-2xs rounded-full px-2 py-1">{t("plans.current")}</span>
                ) : plan.recommended ? (
                  <span className="bg-ink text-bg text-2xs rounded-full px-2 py-1">
                    {t("plans.recommended")}
                  </span>
                ) : null}
              </div>
              <div className="flex flex-wrap items-baseline gap-1">
                <span className="text-3xl font-medium tabular-nums">
                  ¥{formatNumber(plan.prices_fen.monthly / 100)}
                </span>
                {plan.id !== "free" && <span className="text-n600 text-xs">{t("plans.per.monthly")}</span>}
              </div>
              <p className="text-sm font-medium">
                {plan.id === "free"
                  ? t("plans.signup", { credits: formatCredits(plan.signup_gift_credits ?? "0") })
                  : t("plans.allowance.monthly", { credits: formatCredits(plan.credits) })}
              </p>
              <ul className="text-n700 flex flex-1 flex-col gap-2 text-xs">
                <li className="flex items-start gap-2">
                  <Check className="size-3.5 flex-none" />
                  {t(plan.id === "free" ? "plans.trialGpt" : "plans.weeklyGpt")}
                </li>
                <li className="flex items-start gap-2">
                  <Check className="size-3.5 flex-none" />
                  {plan.id === "free"
                    ? t("plans.completion", { credits: formatCredits(plan.completion_video_credits ?? "0") })
                    : t("plans.cloudDesktop")}
                </li>
                {plan.id !== "free" && (
                  <li className="flex items-start gap-2">
                    <Check className="size-3.5 flex-none" />
                    {t("plans.topupAvailable")}
                  </li>
                )}
              </ul>
              {needsQuote && !coupon.invalid && (
                <CouponPrice
                  price={quote.data}
                  error={quote.error}
                  checking={!coupon.ready || quote.isFetching}
                  upgradeOnly={!coupon.code}
                />
              )}
              <button
                type="button"
                disabled={
                  plan.id === "free" ||
                  !provider ||
                  !subscription.can_manage ||
                  create.isPending ||
                  (needsQuote && quoted === undefined)
                }
                className={cn(
                  "rounded-full px-4 py-2.5 text-sm disabled:opacity-50",
                  plan.recommended ? "bg-ink text-bg" : "bg-n200 text-ink",
                )}
                onClick={() => {
                  if (plan.id === "free") return
                  const params = `${provider}:${plan.id}:${coupon.code}:${upgrading}:${quoted ?? ""}`
                  if (attempt.current?.params !== params || create.data?.status === "paid")
                    attempt.current = { params, key: crypto.randomUUID() }
                  const planId = plan.id
                  const requestKey = attempt.current.key
                  void redirect(() =>
                    create.mutateAsync({
                      kind: "subscription",
                      plan_id: planId,
                      cycle: "monthly",
                      provider,
                      request_key: requestKey,
                      ...(coupon.code && { coupon_code: coupon.code }),
                      ...(quoted !== undefined && { expected_amount_fen: quoted }),
                      ...(upgrading && { upgrade: true }),
                    }),
                  )
                }}
              >
                {plan.id === "free"
                  ? t(subscription.plan_id === "free" ? "plans.current" : "plans.freeFallback")
                  : create.isPending &&
                      create.variables?.kind === "subscription" &&
                      create.variables.plan_id === plan.id
                    ? t("usage.creatingOrder")
                    : !subscription.can_manage
                      ? t("plans.managerOnly")
                      : !provider
                        ? t("usage.paymentUnavailable")
                        : t(
                            upgrading
                              ? "plans.upgradeAction"
                              : scheduledStart
                                ? "plans.renew"
                                : "plans.subscribe",
                          )}
              </button>
            </article>
          )
        })}
      </div>
      {providers.data?.reason === "PAYMENT_REGION_UNAVAILABLE" && (
        <p role="note" className="text-n700 text-xs">
          {t("usage.paymentRegionNote")}
        </p>
      )}
      {providers.isError && (
        <p role="alert" className="text-n600 text-xs">
          {t("usage.providerError")}
        </p>
      )}
      {create.isError && (
        <p role="alert" className="text-n600 text-xs">
          {t(couponError(create.error) ?? "usage.paymentError")}
        </p>
      )}
      {scheduledStart && !maxQuote.data?.upgrade && (
        <p className="text-n600 text-xs">
          {t("plans.renewStarts", { date: formatDateTime(scheduledStart) })}
        </p>
      )}
    </section>
  )
}
