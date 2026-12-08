export interface SignupAttribution {
  coupon_code?: string
  reseller_referral?: string
}

export function readSignupAttribution(search: string, from?: string): SignupAttribution {
  const query = new URLSearchParams(search)
  const returnPath = safeReturnPath(from)
  const returnQuery = returnPath ? new URL(returnPath, "https://return-path.invalid").searchParams : null
  const coupon = (returnQuery && checkoutCoupon(returnQuery)) || checkoutCoupon(query)
  const referral = query.get("reseller_referral")?.trim()
  return {
    ...(coupon ? { coupon_code: coupon } : {}),
    ...(referral && referral.length <= 2048 ? { reseller_referral: referral } : {}),
  }
}
import { checkoutCoupon } from "@/shared/lib/checkoutCoupon"
import { safeReturnPath } from "@/shared/router/returnPath"
