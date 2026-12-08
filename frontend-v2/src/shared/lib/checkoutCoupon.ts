export function checkoutCoupon(query: URLSearchParams): string | undefined {
  for (const name of ["coupon", "coupon_code"]) {
    const value = query.get(name)?.trim()
    if (value && /^[A-Za-z0-9_-]{1,64}$/.test(value)) return value
  }
}
