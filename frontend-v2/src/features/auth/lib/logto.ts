/**
 * Logto OIDC sign-in (Authorization Code + PKCE, public client).
 *
 * Ported from the v1 client (frontend/src/lib/logto.ts). The browser only
 * builds the authorize URL and holds the PKCE verifier; the code-for-token
 * exchange happens on the OpenBox backend — Logto restricts CORS to a fixed
 * origin allowlist, so a server-to-server exchange is simpler and safer.
 */
import { env } from "@/shared/config/env"
import { getLogtoConfig, type LogtoConfig } from "@/shared/api/logto"
import type { AuthUser } from "@/shared/types/api"
import { readSignupAttribution, type SignupAttribution } from "./signupAttribution"
import { safeReturnPath } from "@/shared/router/returnPath"

const VERIFIER_KEY = "logto:code_verifier"
const STATE_KEY = "logto:state"
const FROM_KEY = "logto:from"
const SIGNUP_ATTRIBUTION_KEY = "logto:signup_attribution"

export interface LogtoResult {
  access_token: string
  user: AuthUser
}

function base64UrlEncode(bytes: Uint8Array): string {
  let binary = ""
  for (const b of bytes) binary += String.fromCharCode(b)
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "")
}

function randomString(bytes = 32): string {
  const buf = new Uint8Array(bytes)
  crypto.getRandomValues(buf)
  return base64UrlEncode(buf)
}

async function pkceChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))
  return base64UrlEncode(new Uint8Array(digest))
}

/**
 * Remember where the visitor was headed before the redirect.
 *
 * `RequireAuth` passes the deep link through react-router state, which does not
 * survive leaving the origin — without this every sign-in would land on the
 * workspace root instead of the page the person actually asked for.
 */
export function rememberReturnPath(from: string | undefined): void {
  const target = safeReturnPath(from)
  if (target) sessionStorage.setItem(FROM_KEY, target)
  else sessionStorage.removeItem(FROM_KEY)
}

/** Reads and clears the path stashed by `rememberReturnPath`. */
export function takeReturnPath(): string | undefined {
  const from = sessionStorage.getItem(FROM_KEY)
  sessionStorage.removeItem(FROM_KEY)
  return safeReturnPath(from)
}

/** Which Logto screen the redirect should land on. */
export type SsoScreen = "sign_in" | "register"

/** Redirects the browser to Logto. Does not return. */
export async function beginLogtoLogin(
  config: LogtoConfig,
  opts: { firstScreen?: SsoScreen; redirect?: (url: string) => void; signup?: SignupAttribution } = {},
): Promise<void> {
  const verifier = randomString(32)
  const state = randomString(16)
  sessionStorage.setItem(VERIFIER_KEY, verifier)
  sessionStorage.setItem(STATE_KEY, state)
  if (opts.signup) {
    sessionStorage.setItem(SIGNUP_ATTRIBUTION_KEY, new URLSearchParams({ ...opts.signup }).toString())
  } else {
    sessionStorage.removeItem(SIGNUP_ATTRIBUTION_KEY)
  }

  const params = new URLSearchParams({
    client_id: config.app_id,
    redirect_uri: config.redirect_uri,
    response_type: "code",
    scope: "openid profile email phone offline_access",
    state,
    code_challenge: await pkceChallenge(verifier),
    code_challenge_method: "S256",
    // A completed logout should have removed the Logto cookie. Requiring the
    // login screen as well is the native/web parity fallback used by bossip:
    // a stale system-browser cookie must never silently restore the old user.
    // Keep consent too because this request includes offline_access; Logto's
    // guidance calls for the combined prompt in that case.
    prompt: "login consent",
  })
  // Logto opens its sign-in screen by default; a "get started" CTA means the
  // person expects the sign-up form instead.
  if (opts.firstScreen === "register") params.set("first_screen", "register")
  const redirect = opts.redirect ?? ((url: string) => window.location.assign(url))
  redirect(`${config.endpoint}/oidc/auth?${params.toString()}`)
}

/** True when the current URL carries a Logto authorization result. */
export function isLogtoCallback(): boolean {
  const q = new URLSearchParams(window.location.search)
  return q.has("code") || q.has("error")
}

/**
 * Finishes the redirect leg. Always clears the URL query and the stashed PKCE
 * state first, so a refresh on the callback route can't replay a spent code.
 */
export async function completeLogtoLogin(): Promise<LogtoResult> {
  const q = new URLSearchParams(window.location.search)
  const verifier = sessionStorage.getItem(VERIFIER_KEY)
  const expectedState = sessionStorage.getItem(STATE_KEY)
  const signup = readSignupAttribution(sessionStorage.getItem(SIGNUP_ATTRIBUTION_KEY) ?? "")
  sessionStorage.removeItem(VERIFIER_KEY)
  sessionStorage.removeItem(STATE_KEY)
  sessionStorage.removeItem(SIGNUP_ATTRIBUTION_KEY)
  // Strip the query string but stay on the callback path; the route navigates.
  window.history.replaceState({}, "", window.location.pathname)

  const error = q.get("error")
  if (error) throw new Error(q.get("error_description") || error)

  const code = q.get("code")
  if (!code) throw new Error("Logto returned no authorization code")
  if (!verifier) throw new Error("Sign-in state was lost — please try again")
  if (!expectedState || q.get("state") !== expectedState) {
    throw new Error("Sign-in state mismatch — please try again")
  }

  const config = await getLogtoConfig()
  const resp = await fetch(`${env.apiBase}/api/auth/logto/exchange`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include", // backend sets the refresh_token cookie
    body: JSON.stringify({ code, code_verifier: verifier, redirect_uri: config?.redirect_uri, ...signup }),
  })
  if (!resp.ok) {
    const detail = (await resp.json().catch(() => ({}))) as { detail?: string }
    throw new Error(detail.detail || `Sign-in failed (HTTP ${resp.status})`)
  }
  return (await resp.json()) as LogtoResult
}
