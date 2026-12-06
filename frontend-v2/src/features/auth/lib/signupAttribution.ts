export interface SignupAttribution {
  coupon_code?: string
  reseller_referral?: string
}

export function readSignupAttribution(search: string): SignupAttribution {
  const query = new URLSearchParams(search)
  const coupon = query.get("coupon_code")?.trim()
  const referral = query.get("reseller_referral")?.trim()
  return {
    ...(coupon && coupon.length <= 64 ? { coupon_code: coupon } : {}),
    ...(referral && referral.length <= 2048 ? { reseller_referral: referral } : {}),
  }
}
