// Wire types of the lite view (backend/trajectory/lite.py, turns.py; 4bb0d546:docs/SESSION_TRAJECTORY_LITE_PLAN.md §6.3).
import type { RecordSummary, Seq } from "../types/protocol"

export const TURN_STATUSES = [
  "completed",
  "completed_with_errors",
  "failed",
  "waiting",
  "running",
  "cancelled",
  "unknown",
] as const
export type TurnStatus = (typeof TURN_STATUSES)[number]

export function isTurnStatus(value: unknown): value is TurnStatus {
  return typeof value === "string" && (TURN_STATUSES as readonly string[]).includes(value)
}

/** The statuses an operator means by "异常". */
export const ABNORMAL_STATUSES: readonly TurnStatus[] = [
  "failed",
  "completed_with_errors",
  "waiting",
  "unknown",
]

export interface LiteUser {
  user_id: string
  username: string | null
  email: string | null
}

export interface LiteUserRow {
  user: LiteUser
  last_activity_at: string | null
  current_status: TurnStatus | string
  turns: number
  failed_turns: number
  waiting_turns: number
  running_turns: number
  sessions: number
  input_tokens: number | null
  output_tokens: number | null
  usage_complete: boolean
  /** Credits charged in the window (decimal string); null when nothing was charged or billing is unreachable. */
  credits?: string | null
}

export interface ToolCount {
  total: number
  failed: number
}

export interface TurnSummary {
  turn_id: string
  session_id: string
  session_title: string | null
  user_id: string
  workspace_id: string
  started_at: string | null
  finished_at: string | null
  last_activity_at: string | null
  duration_ms: number | null
  active_duration_ms?: number | null
  status: TurnStatus | string
  status_reason: string | null
  waiting_kind: string | null
  user_preview: string | null
  assistant_preview: string | null
  user_message_id: string | null
  assistant_message_id: string | null
  main_agent_id: string | null
  has_attachments: boolean
  tool_counts: Record<string, ToolCount>
  tool_failures: number
  agent_count: number
  job_count: number
  artifact_count: number
  retry_count: number
  request_count: number
  input_tokens: number | null
  output_tokens: number | null
  usage_complete: boolean
  first_seq: Seq
  last_seq: Seq
  through_seq: Seq
  /** Credits the user was charged for this turn (decimal string); null when none or unknown. */
  credits?: string | null
  /** What those credits were charged for, largest first. Turn detail only; absent on older servers. */
  credit_breakdown?: CreditPart[] | null
}

/** One usage kind's share of a turn's credits (`usage_events.kind`: chat, video_generate, …). */
export interface CreditPart {
  kind: string
  credits: string
  count: number
}

export type StepType =
  | "user_input"
  | "assistant"
  | "tool"
  | "question"
  | "permission"
  | "takeover"
  | "agent"
  | "job"
  | "artifact"
  | "gap"
  | "retry"
  | "control"
  | "hidden"

/** A record summary plus the server's classification for the step flow. */
export interface LiteStep extends RecordSummary {
  artifact_role?: string | null
  step_type: StepType | string
  label: string | null
  group: string | null
  collapsible: boolean
  transparent: boolean
  /** The tool a tool step ran (its title is the result's title, e.g. "exit code: 0"). Absent on older servers. */
  tool_id?: string | null
}

/** One request a generation model received: the prompt exactly as sent and the settings beside it (lite plan §15). */
export interface MediaPrompt {
  record_id: string
  tool_id: string
  medium: "video" | "image" | string
  agent_id: string | null
  status: string | null
  status_reason: string | null
  started_at: string | null
  shot: number | null
  /** Null when the stored content is no longer available. */
  prompt: string | null
  settings: Record<string, string | number | boolean>
  inputs: Array<{ asset_id: string; role: string | null }>
  result_preview: string | null
}

export interface TurnDetail {
  summary: TurnSummary
  steps: LiteStep[]
  through_seq: Seq
  labels_version: number
  /** Absent on servers before §15. */
  media_prompts?: MediaPrompt[]
}

/** A recorded file as the conversation shows it. Absent on servers before the media view. */
export interface ReplayFile {
  name: string | null
  media_type: string | null
  size_bytes: number | null
  /** `input`: the person attached it; `result`: the assistant produced it. */
  role: string | null
  /** The payload a signed link is asked for; null when no content was recorded. */
  payload_id: string | null
  availability: string | null
  /** Recorded by reference, so the worker can sign a link to the object itself. */
  linkable: boolean
}

interface ReplayBase {
  record_id: string
  at: string | null
  status: string | null
}

export type ReplayEvent =
  | (ReplayBase & { type: "user"; text: string | null; attachments: boolean; source_kind: string | null })
  | (ReplayBase & { type: "reply"; text: string | null; status_reason: string | null })
  | (ReplayBase & { type: "question"; questions: unknown; answers: unknown })
  | (ReplayBase & { type: "artifact"; title: string | null; preview: string | null } & Partial<ReplayFile>)
  | (ReplayBase & MediaPrompt & { type: "media_prompt" })

export interface ReplayTurn {
  summary: TurnSummary
  events: ReplayEvent[]
}

export interface SessionReplay {
  session: {
    session_id: string
    title: string | null
    user_id: string | null
    workspace_id: string | null
    username: string | null
    email: string | null
    /** Credits charged over the whole session; null when none or unknown. Absent on older servers. */
    credits?: string | null
    /** Turns of the session that failed. Absent on older servers. */
    failed_turns?: number
  }
  total_turns: number
  items: ReplayTurn[]
  next_cursor: string | null
  has_more: boolean
  through_seq: Seq
}

export interface Page<T> {
  items: T[]
  next_cursor: string | null
  has_more: boolean
}

export interface ToolLabel {
  label?: string
  args?: string[]
  result?: string | null
  group?: string | null
  transparent?: boolean
}

export interface LiteLabels {
  version: number
  tools: Record<string, ToolLabel>
  prefixes: Record<string, ToolLabel>
  groups: Record<string, { label?: string; collapse?: boolean }>
  statuses: Record<string, string>
  waiting_kinds: Record<string, string>
}

export const EMPTY_LABELS: LiteLabels = {
  version: 0,
  tools: {},
  prefixes: {},
  groups: {},
  statuses: {},
  waiting_kinds: {},
}
