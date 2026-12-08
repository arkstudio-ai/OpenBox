import type { TFunction } from "i18next"

/** The `detail` of an approval card (docs/plans/durable-approvals.md「卡片」), read defensively. */
export interface ApprovalCardDetail {
  tool: string
  patterns: string[]
  /** What "Always allow" remembers; null when the card does not say. */
  always: string[] | null
  input: Record<string, unknown>
  /** When the live run stops waiting (ISO time); null once no run is waiting on a clock. */
  liveDeadline: string | null
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

function strings(value: unknown): string[] | null {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : null
}

/** The detail of an approval card, or null for any other question. */
export function readApprovalDetail(value: unknown): ApprovalCardDetail | null {
  const record = asRecord(value)
  if (!record || record.kind !== "approval") return null
  return {
    tool: typeof record.tool === "string" ? record.tool : "",
    patterns: strings(record.patterns) ?? [],
    always: strings(record.always),
    input: asRecord(record.input) ?? {},
    liveDeadline: typeof record.live_deadline === "string" ? record.live_deadline : null,
  }
}

/**
 * What "Always allow" remembers, for a session and an assistant Task alike.
 * The grant holds only in the call's project and kind of execution
 * environment: the whole tool (`*`), the exact secret paths asked, or nothing
 * when a target is a wildcard. Null when the request does not say.
 */
export function alwaysScope(tool: string, always: string[] | null | undefined, t: TFunction): string | null {
  if (!always) return null
  if (!always.length) return t("permission.alwaysNotRemembered")
  if (always.length === 1 && always[0] === "*") return t("permission.alwaysScopeProjectAll", { tool })
  return t("permission.alwaysScopeProject", { patterns: always.join(", ") })
}
