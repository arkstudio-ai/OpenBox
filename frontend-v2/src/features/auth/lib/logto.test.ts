import { afterEach, describe, expect, it, vi } from "vitest"
import type { LogtoConfig } from "@/shared/api/logto"
import { beginLogtoLogin, completeLogtoLogin } from "./logto"
import { readSignupAttribution } from "./signupAttribution"

vi.mock("@/shared/api/logto", () => ({ getLogtoConfig: async () => config }))

const config: LogtoConfig = {
  enabled: true,
  endpoint: "https://auth.example.test",
  issuer: "https://auth.example.test/oidc",
  app_id: "web-app-id",
  redirect_uri: "https://app.example.test/callback",
  post_logout_redirect_uri: "https://app.example.test",
}

afterEach(() => {
  sessionStorage.clear()
  window.history.replaceState({}, "", "/")
  vi.unstubAllGlobals()
})

describe("beginLogtoLogin", () => {
  it("forces an interactive login so a stale SSO cookie cannot restore the old account", async () => {
    const redirect = vi.fn<(url: string) => void>()

    await beginLogtoLogin(config, { redirect })

    expect(redirect).toHaveBeenCalledOnce()
    const target = new URL(redirect.mock.calls[0][0])
    expect(`${target.origin}${target.pathname}`).toBe("https://auth.example.test/oidc/auth")
    expect(target.searchParams.get("client_id")).toBe("web-app-id")
    expect(target.searchParams.get("prompt")?.split(" ")).toEqual(["login", "consent"])
    expect(target.searchParams.get("code_challenge_method")).toBe("S256")
  })

  it("sends signup attribution only to the backend after verifying the callback", async () => {
    const redirect = vi.fn<(url: string) => void>()
    const signup = readSignupAttribution("?coupon_code=LAUNCH&reseller_referral=sample-token&unrelated=1")
    await beginLogtoLogin(config, { firstScreen: "register", signup, redirect })
    const target = new URL(redirect.mock.calls[0][0])
    expect(target.searchParams.has("coupon_code")).toBe(false)
    expect(target.searchParams.has("reseller_referral")).toBe(false)
    window.history.replaceState({}, "", `/callback?code=oidc-code&state=${target.searchParams.get("state")}`)
    const exchange = vi.fn<typeof fetch>(async () => new Response(JSON.stringify({ access_token: "fixture" })))
    vi.stubGlobal("fetch", exchange)
    await completeLogtoLogin()
    const body = JSON.parse(exchange.mock.calls[0][1]?.body as string)
    expect(body).toMatchObject({ code: "oidc-code", coupon_code: "LAUNCH", reseller_referral: "sample-token" })
    expect(body).not.toHaveProperty("unrelated")
    expect(sessionStorage.getItem("logto:signup_attribution")).toBeNull()
  })
})
