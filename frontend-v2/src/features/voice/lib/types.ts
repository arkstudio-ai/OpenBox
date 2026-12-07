// The call contract (docs/VOICE_CALL_SPEC.md §4.1, §5.3). Event and field names
// are the server's, unchanged, so a frame can be read without a mapping layer.

export type CallStatus = "idle" | "requesting_mic" | "connecting" | "connected" | "ending" | "ended"
export type Phase = "greeting" | "listening" | "thinking" | "speaking" | "working"
export type EndReason =
  | "hangup"
  | "error"
  | "limit"
  | "quota"
  | "concurrent"
  | "mic_lost"
  | "network"
  | "unsupported"
  | "mic_denied"
  | "mic_missing"
  | "mic_busy"
export type TurnState = "accepted" | "working" | "late" | "delivered" | "timeout" | "failed"
export type PhraseKey = "greeting" | "progress" | "result_in_text" | "limit_reached" | "reconnected"
export type LimitReason = "max_duration" | "credits"
/** What an `error` ending was about, when the client knows: one `voice:errors.*` line each. */
export type ErrorKey = "connectFailed" | "disabled" | "backlog" | "assistantUnavailable"

export const COST_ITEMS = ["input_text", "input_audio", "output_text", "output_audio"] as const
export type CostItem = (typeof COST_ITEMS)[number]

/** The meter quantizes money to Decimal strings; numbers are accepted too. */
export type Yuan = string | number

export interface CostSnapshot {
  total_yuan: Yuan
  credits_per_cny?: string
  confirmed_yuan?: Yuan
  provisional_yuan?: Yuan
  costs_yuan?: Partial<Record<CostItem, Yuan>>
  tokens?: Record<string, number>
  settled_rounds?: number
  unreported_rounds?: number
  pending?: boolean
  final?: boolean
  price_date?: string
}

export interface ReadyEvent {
  type: "ready"
  call_id: string
  model: string
  input_sample_rate: number
  output_sample_rate: number
  max_seconds: number | null
  price_date: string
  playback_ack?: boolean
}

export interface TurnEvent {
  type: "turn"
  turn_id: string
  state: TurnState
  inbox_id?: string | null
  message_id?: string | null
  /** With `accepted` only: the user's words and the client id their message will carry
   *  once the assistant claims the turn (spec §5.3). */
  text?: string | null
  client_message_id?: string | null
}

export interface EndedEvent {
  type: "ended"
  reason: EndReason
  duration_seconds: number
  pending_turns: number
  cost: CostSnapshot | null
}

export interface ErrorEvent {
  type: "error"
  code: string
  /** Already in the user's language and safe to show. */
  message: string
}

/** One line of the call as it was said, for the conversation card (spec §5.3, 2026-11-02). */
export interface TranscriptEvent {
  type: "transcript"
  role: "user" | "assistant"
  text: string
  item_id: string
  /** False: the reply so far for this `item_id`; the final line replaces it. */
  final: boolean
  /** Epoch seconds on the server. */
  at: number
}

export interface FocusTask {
  task_id: string
  title: string
  session_id?: string | null
  /** What the room is doing right now, as a phrase; empty when idle or unknown. */
  progress?: string
}

export interface FocusEvent {
  type: "focus"
  task: FocusTask | null
  /** The call is inside that task's room: what the user says goes to the task. */
  bound?: boolean
}

export interface TranscriptLine {
  role: "user" | "assistant"
  text: string
  itemId: string
  final: boolean
  at: number
}

export type ServerEvent =
  | ReadyEvent
  | TranscriptEvent
  | FocusEvent
  | { type: "phase"; value: Phase; working?: boolean; late?: boolean; hearing?: boolean }
  | { type: "notice"; code: string; message?: string }
  | { type: "playback.clear" }
  | { type: "playback.started" | "playback.finished"; response_id: string }
  | { type: "phrase"; key: PhraseKey }
  | TurnEvent
  | ({ type: "cost" } & CostSnapshot)
  | { type: "heartbeat"; elapsed_seconds: number }
  | { type: "limit"; reason: LimitReason; elapsed_seconds: number }
  | ErrorEvent
  | EndedEvent

export interface TurnProgress {
  state: TurnState
  messageId?: string
}

export interface CallEnd {
  reason: EndReason
  durationSeconds: number
  pendingTurns: number
  cost: CostSnapshot | null
  errorKey: ErrorKey | null
  /** The server's own `error.message`, shown as is. */
  errorMessage: string | null
}

export interface CallState {
  status: CallStatus
  phase: Phase
  working: boolean
  late: boolean
  /** Model audio is still coming out of the speaker. */
  playing: boolean
  hearing: boolean
  handoffUnavailable: boolean
  callId: string | null
  /** Epoch ms of `ready`: the call clock starts there. */
  startedAt: number | null
  /** Epoch ms of the hang-up: the clock stops there while the server settles. */
  stoppedAt: number | null
  maxSeconds: number | null
  /** Set by `limit`: the server is saying goodbye and will end the call itself. */
  limit: LimitReason | null
  turns: Record<string, TurnProgress>
  cost: CostSnapshot | null
  ended: CallEnd | null
  /** What was said in this call, oldest first; at most TRANSCRIPT_LINES. */
  transcript: TranscriptLine[]
  /** The task this call is about right now, when the server named one. */
  focus: FocusTask | null
  /** Inside the focus task's room (voice/room.py). */
  bound: boolean
  /** Live loudness, 0–1, of the microphone and of the model's voice. */
  level: { mic: number; out: number }
}
