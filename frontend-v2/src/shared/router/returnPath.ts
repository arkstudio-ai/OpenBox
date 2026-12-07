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
