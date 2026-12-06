import { useState } from "react"
import { useTranslation } from "react-i18next"
import { useResellerCommand } from "@/shared/api/reseller"
import type { ResellerCoupon, ResellerProfile, ResellerSale } from "@/shared/api/reseller"
import { actionClass, CommandError, Field, inputClass } from "./PortalUI"

export function CouponCreator({
  profile,
  sales,
  onIssued,
}: {
  profile: ResellerProfile
  sales?: ResellerSale[]
  onIssued: (coupon: ResellerCoupon) => void
}) {
  const { t } = useTranslation(["reseller", "billing"])
  const [scope, setScope] = useState<"subscription" | "topup">("subscription")
  const [plan, setPlan] = useState("pro")
  const [issuer, setIssuer] = useState("")
  const [discount, setDiscount] = useState("")
  const command = useResellerCommand<ResellerCoupon>()
  const validDays = Math.max(
    1,
    Math.floor((new Date(profile.contract_ends_at).getTime() - Date.now()) / 86400000),
  )
  const limit =
    profile.role === "sales"
      ? profile.max_discount_bps
      : (sales?.find((person) => person.id === issuer)?.max_discount_bps ?? 9999)
  const discountBps = Math.round(Number(discount) * 100)
  const overLimit = discountBps > limit

  return (
    <form
      className="border-hair bg-card grid gap-4 rounded-2xl border p-4 sm:p-5"
      onSubmit={(event) => {
        event.preventDefault()
        if (overLimit) return
        const fields = new FormData(event.currentTarget)
        const days = Number(fields.get("days"))
        void command
          .mutateAsync({
            path: "coupons",
            body: {
              scope,
              plan_id: scope === "subscription" ? plan : null,
              discount_bps: discountBps,
              expires_at: new Date(
                Math.min(Date.now() + days * 86400000, new Date(profile.contract_ends_at).getTime()),
              ).toISOString(),
              ...(issuer && { issuer_member_id: issuer }),
            },
          })
          .then(onIssued, () => undefined)
      }}
    >
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Field label={t("couponType")}>
          <select
            className={inputClass}
            value={scope}
            onChange={(event) => setScope(event.target.value as typeof scope)}
          >
            <option value="subscription">{t("subscription")}</option>
            <option value="topup">{t("topup")}</option>
          </select>
        </Field>
        {scope === "subscription" && (
          <Field label={t("plan")}>
            <select className={inputClass} value={plan} onChange={(event) => setPlan(event.target.value)}>
              <option value="pro">{t("billing:plans.names.pro")}</option>
              <option value="max">{t("billing:plans.names.max")}</option>
            </select>
          </Field>
        )}
        <Field label={t("discountPercent")}>
          <input
            className={inputClass}
            name="discount"
            type="number"
            inputMode="decimal"
            value={discount}
            onChange={(event) => setDiscount(event.target.value)}
            aria-invalid={overLimit}
            min={scope === "topup" ? 5 : 0.01}
            max={Math.min(limit, scope === "topup" ? 4900 : 9999) / 100}
            step="0.01"
            required
          />
        </Field>
        <Field label={t("validDays")}>
          <input
            className={inputClass}
            name="days"
            type="number"
            inputMode="numeric"
            min="1"
            max={scope === "topup" ? Math.min(30, validDays) : validDays}
            defaultValue={Math.min(7, validDays)}
            required
          />
        </Field>
        {profile.role === "admin" && !!sales?.length && (
          <Field label={t("assignedSales")}>
            <select className={inputClass} value={issuer} onChange={(event) => setIssuer(event.target.value)}>
              <option value="">{t("unassigned")}</option>
              {sales
                .filter((person) => person.status === "active")
                .map((person) => (
                  <option value={person.id} key={person.id}>
                    {person.username}
                  </option>
                ))}
            </select>
          </Field>
        )}
      </div>
      {profile.role === "sales" && (
        <p className="text-n600 text-xs">{t("discountLimit", { value: limit / 100 })}</p>
      )}
      {overLimit && (
        <p role="alert" className="text-danger text-sm">
          {t("errors.RESELLER_COUPON_SALES_LIMIT")}
        </p>
      )}
      <button
        type="submit"
        className={actionClass + " justify-self-start"}
        disabled={command.isPending || limit === 0 || overLimit}
      >
        {t("issueCoupon")}
      </button>
      <CommandError error={command.error} />
    </form>
  )
}
