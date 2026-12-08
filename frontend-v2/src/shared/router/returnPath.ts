/** Validate a return address before navigating or persisting it across SSO. */
export function safeReturnPath(value: unknown): string | undefined {
  if (typeof value !== "string" || !value.startsWith("/") || value.startsWith("//")) return
  const path = value.split(/[?#]/, 1)[0]
  if (/[\\\x00-\x20\x7f]/.test(path)) return
  const origin = "https://return-path.invalid"
  const parsed = new URL(value, origin)
  if (parsed.origin !== origin || parsed.pathname.startsWith("//")) return
  return parsed.pathname + parsed.search + parsed.hash
}

export function stateReturnPath(state: unknown): string | undefined {
  return safeReturnPath((state as { from?: unknown } | null)?.from)
}

/**
 * Where an auth screen sends the visitor afterwards. A reseller referral link
 * has no return address of its own, so it leads to the App download guide.
 */
export function authReturnPath(location: { state: unknown; search: string }): string | undefined {
  const from = stateReturnPath(location.state)
  if (from) return from
  return new URLSearchParams(location.search).has("reseller_referral") ? "/get-app" : undefined
}
