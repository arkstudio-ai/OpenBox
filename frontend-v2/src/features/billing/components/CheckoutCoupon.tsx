import { useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { ApiError } from "@/shared/api/http"
import type { PaymentQuote } from "@/shared/api/billing"
import { formatNumber } from "@/shared/lib/format"

export function useCoupon(initial: string) {
  const [value, setValue] = useState(initial)
  const code = value.trim().toUpperCase()
  const [checkedCode, setCheckedCode] = useState(code)
  const invalid = !!code && !/^[A-Z0-9_-]{1,64}$/.test(code)
  useEffect(() => {
    const timer = setTimeout(() => setCheckedCode(code), 300)
    return () => clearTimeout(timer)
  }, [code])
  return { value, setValue, code, invalid, ready: !invalid && checkedCode === code }
}

export function CouponField({
  coupon,
  kind,
}: {
  coupon: ReturnType<typeof useCoupon>
  kind: "subscription" | "topup"
}) {
  const { t } = useTranslation("billing")
  return (
    <label className="text-n600 flex max-w-xs flex-col gap-1 text-xs">
      {t(`coupon.${kind}`)}
      <input
        className="border-hair bg-bg text-ink w-full rounded-lg border px-3 py-2 text-sm"
        autoCapitalize="characters"
        spellCheck={false}
        maxLength={64}
        value={coupon.value}
        onChange={(event) => coupon.setValue(event.target.value)}
        aria-invalid={coupon.invalid}
      />
      {coupon.invalid && <span role="alert">{t("coupon.invalid")}</span>}
    </label>
  )
}

export function couponError(error: unknown) {
  return error instanceof ApiError &&
    (/^(RESELLER_(COUPON_|TOPUP_DISCOUNT_TOO_SMALL)|UPGRADE_)/.test(error.code) ||
      error.code === "PAYMENT_PRICE_CHANGED")
    ? `coupon.errors.${error.code}`
    : null
}

export function CouponPrice({
  price,
  error,
  checking,
  upgradeOnly = false,
}: {
  price?: PaymentQuote
  error: unknown
  checking: boolean
  upgradeOnly?: boolean
}) {
  const { t } = useTranslation("billing")
  if (checking)
    return (
      <span role="status" className="text-n600 text-xs">
        {t(upgradeOnly ? "plans.upgradeChecking" : "coupon.checking")}
      </span>
    )
  if (error)
    return (
      <span role="alert" className="text-n700 text-xs">
        {t(couponError(error) ?? (upgradeOnly ? "plans.upgradeFailed" : "coupon.failed"))}
      </span>
    )
  if (price && (!upgradeOnly || price.upgrade))
    return (
      <span className="text-ink text-sm font-medium">
        {t(upgradeOnly ? "plans.upgradeTotal" : "coupon.total", {
          amount: formatNumber(price.amount_fen / 100),
        })}
      </span>
    )
  return null
}
