import { expect, it } from "vitest"
import { authReturnPath } from "./returnPath"

it("sends a referral visitor to the App download guide unless a return address is set", () => {
  expect(authReturnPath({ state: null, search: "?reseller_referral=token" })).toBe("/get-app")
  expect(
    authReturnPath({ state: { from: "/app/billing/purchase?coupon=A" }, search: "?reseller_referral=token" }),
  ).toBe("/app/billing/purchase?coupon=A")
  expect(authReturnPath({ state: null, search: "?coupon=A" })).toBeUndefined()
  expect(authReturnPath({ state: { from: "//evil.example" }, search: "" })).toBeUndefined()
})
