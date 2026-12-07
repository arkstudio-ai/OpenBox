// Wire types — mirrors the OpenBox backend contracts (backend/api/*.py).
// These are transport-level shapes shared across features; feature-internal
// view models live in each feature's own types/.

export type SessionStatus = "idle" | "busy" | "finalizing" | "retry" | "error" | "compacting" | "waiting_input" | "queued"

export interface TokenUsage {
  input: number
  output: number
  cache: number
  cache_read?: number
  cache_write?: number
  total: number
  limit: number
  cost: number
  credits?: string | null
  context: number
}

export interface Session {
  id: string
  user_id?: string
  workspace_id?: string
  owner_username?: string | null
  title: string
  agent: string
  model: string
  /** Persisted reasoning strength; null delegates to the model default. */
  variant?: string | null
  /** The video model this conversation generates with; "" = deployment default. */
  video_model?: string
  video_resolution?: string
  status: SessionStatus
  created_at: string
  updated_at: string
  slug?: string
  project_id?: string
  /** "normal" | "cron" — cron run transcripts get a clock badge in the sidebar. */
  kind?: string
  visibility?: "workspace" | "private"
  memory_policy?: "standard" | "assistant_isolated"
  assistant_managed?: boolean
  task_control?: {
    task_id: string
    expected_revision: number
    expected_run: { run_id: string; generation: number } | null
    desired_state: "running" | "paused" | "canceled"
    observed_state: string
    /** The task's own title and whether it is still watched (servers from 2026-11-02). */
    task_title?: string
    archived?: boolean
  } | null
  additions?: number
  deletions?: number
  files_changed?: number
  token_usage?: TokenUsage
}

export interface Project {
  id: string
  name: string
  slug?: string
  description?: string | null
  directory?: string
  session_count?: number
  created_at?: string
  updated_at?: string
}

export type PlanStatus = "writing" | "ready" | "accepted" | "rejected"
export type ToolStatus = "pending" | "running" | "completed" | "error" | "waiting_input"

/** Who authored a user-role input, recorded by the server (never the client).
 *  Old transcripts omit it, which reads as "unknown", never as human. */
export type InputOrigin = "human" | "assistant_delegation" | "task_result" | "system_recovery" | "unknown"

export interface TextPart {
  type: "text"
  id: string
  text: string
  /** Tool-step narration is commentary; only terminal prose is final. */
  channel?: "commentary" | "final" | null
  synthetic?: boolean
  /** User-role inputs only. `assistant_delegation` is an instruction the
   *  personal assistant sent on the user's behalf. */
  origin?: InputOrigin
  /** Server-side binding of a non-human input (task, command, inbox ids). */
  origin_ref?: Record<string, unknown>
}
export interface ReasoningPart {
  type: "reasoning"
  id: string
  text: string
}
export interface ToolPart {
  type: "tool"
  id: string
  tool: string
  status: ToolStatus
  input?: Record<string, unknown>
  output?: string
  error?: string
  title?: string
  duration?: number
  /** Tool-reported extras for display: exit_code, blocked, truncated, count. */
  metadata?: Record<string, unknown> | null
}
export interface StepStartPart {
  type: "step-start"
  id: string
  step: number
}
export interface StepFinishPart {
  type: "step-finish"
  id: string
  step: number
  input_tokens: number
  output_tokens: number
  cost: number
  credits?: string | null
  duration: number
}
export interface CompactionPart {
  type: "compaction"
  id: string
  auto?: boolean
  replacement_id?: string | null
  summary?: string
}
export interface SubtaskPart {
  type: "subtask"
  id: string
  agent: string
  description: string
  status: ToolStatus
  output?: string
}
export interface PatchFile {
  path: string
  additions: number
  deletions: number
  status: "added" | "modified" | "deleted"
}
export interface PatchPart {
  type: "patch"
  id: string
  files: PatchFile[]
  /** Snapshot range this patch covers — lets the UI fetch exactly this step's
   *  line-level diff rather than the session's cumulative one. */
  from_snapshot?: string | null
  to_snapshot?: string | null
}
export interface FileRelation {
  /** Tool part that produced this resource. */
  source_part_id?: string | null
  /** Resources in one semantic variant/result set share a group. */
  group_id?: string | null
  role?: "input" | "evidence" | "intermediate" | "result" | "final"
  /** Extensible renderer hint, e.g. computer_screenshot or video_segment. */
  kind?: string
  label?: string | null
  caption?: string | null
  ordinal?: number | null
  revision?: number | null
  metadata?: Record<string, unknown>
}

export interface FilePart {
  type: "file"
  id: string
  path: string
  mime_type?: string
  url?: string
  asset_id?: string
  size?: number
  /** Working evidence such as Computer screenshots; excluded from Resources. */
  transient?: boolean
  relation?: FileRelation | null
}
export interface AgentSwitchPart {
  type: "agent"
  id: string
  agent: string
}
export interface RetryPart {
  type: "retry"
  id: string
  attempt: number
  reason?: string
}
export interface PlanPart {
  type: "plan"
  id: string
  path: string
  status: PlanStatus
  content: string
  review_via_question?: boolean
}

/** The todo list as it stood at one moment. Appended on every change, so the
 *  order of these against the tool parts is what says which task each call
 *  belongs to — the todo *list* only ever holds the latest state. */
export interface TodoPart {
  type: "todo"
  id: string
  items: TodoItem[]
  source?: "model" | "user"
}

/** Historical platform-written receipt retained for old transcript rendering. */
export interface SkillJobPart {
  type: "skill_job"
  id: string
  jobId?: string
  skillKey?: string
  operation?: string
  status?: string
  errorCode?: string | null
  summary?: string
  /** Output files the job produced, embedded so the transcript keeps them. */
  artifacts?: { assetId?: string; name?: string; mime?: string }[]
}

export interface NextStepSuggestion {
  label: string
  prompt: string
  mode: "send" | "draft"
}

/** Cached per completed answer, separate from its visible text/tool trace. */
export interface SuggestionsPart {
  type: "suggestions"
  id: string
  /** Historical parts omit status and are completed results. */
  status?: "pending" | "completed" | "unavailable"
  expires_at?: string | null
  items: NextStepSuggestion[]
  context_summary?: string
  model?: string
}

export type MessagePart =
  | TextPart
  | ReasoningPart
  | ToolPart
  | StepStartPart
  | StepFinishPart
  | CompactionPart
  | SubtaskPart
  | PatchPart
  | FilePart
  | AgentSwitchPart
  | RetryPart
  | PlanPart
  | TodoPart
  | SkillJobPart
  | SuggestionsPart

export type MessageRole = "user" | "assistant" | "system"

export type MessageReaction = "up" | "down" | null
/** Why a thumbs-down was given (backend assistant/style.py REACTION_REASONS). */
export type ReactionReason = "too_long" | "too_short" | "off_topic" | "wrong" | "tone"

export interface MessageCreditUsage {
  category: "chat" | "media"
  status: string
  credits: string | null
}

export interface MessageWithParts {
  id: string
  session_id: string
  role: MessageRole
  parts: MessagePart[]
  created_at: string
  /** Main assistant only: when the input this final answer settled was
   *  accepted and when the answer settled. */
  assistant_timing?: { accepted_at: string; settled_at: string }
  client_message_id?: string
  agent?: string
  model?: string
  variant?: string | null
  parent_id?: string | null
  finish?: string | null
  summary?: boolean | null
  /** Per-message usage rolled up by the backend (preferred over summing steps). */
  tokens?: TokenUsage | null
  credit_usage?: MessageCreditUsage[]
  error?: Record<string, unknown> | null
  reaction?: MessageReaction
  reaction_reason?: ReactionReason | null
}

export interface DiffLine {
  type: "add" | "del" | "context"
  content: string
  old_line?: number
  new_line?: number
}
export interface DiffHunk {
  old_start: number
  old_count: number
  new_start: number
  new_count: number
  lines: DiffLine[]
}
export interface DiffEntry {
  path: string
  additions: number
  deletions: number
  status: "added" | "modified" | "deleted"
  hunks?: DiffHunk[]
}

export type TodoStatus = "pending" | "in_progress" | "completed" | "cancelled"
export interface TodoItem {
  id: string
  subject: string
  description?: string
  status: TodoStatus
  /** Present-tense wording used as the card's heading while this runs. */
  active_form?: string
  priority?: "high" | "medium" | "low"
  /** Who put this on the list — the user's own items can be removed outright. */
  source?: "model" | "user"
  /** ISO time this first became in_progress; the progress bar reads it. */
  started_at?: string | null
}
export interface TodoList {
  items: TodoItem[]
}

export interface ModelInfo {
  id: string
  name: string
  provider?: string
  /** Cap on a single response. */
  max_tokens?: number
  /** Size of the context window, resolved by the backend. */
  context_limit?: number
  /** Runtime input ceiling, including reasoning/output reserve; absent on older servers. */
  compaction?: {
    enabled: boolean
    threshold: number | null
    variants: Record<string, number>
  }
  /** Whether the model accepts image input. */
  vision?: boolean
  /** Reasoning strengths this model accepts, in display order. */
  variants?: string[]
  /** Effective strength when the conversation does not override it. */
  default_variant?: string | null
}
export interface AgentInfo {
  name: string
  description?: string
  model?: string
}
/** A selectable video model, declared by the deployment.
 *
 *  Kept separate from `ModelInfo`: the two are picked independently and share
 *  none of their fields — a video model has no context window, and a chat model
 *  has no wire channel or price tier.
 */
export interface VideoModelInfo {
  id: string
  name: string
  /** Wire channel behind it (`ark` | `sd2` | `task`); shown for diagnostics. */
  channel: string
  /** Free-text price tier, so an expensive switch is visible before it happens. */
  tier?: string
  resolutions?: string[]
  max_duration_seconds?: number | null
}

/** A composer tier: the only price signal a person has to read. */
export type ModelTier = "high" | "medium" | "low"
export type ChatTier = ModelTier | "standard" | "creative" | "deep" | "fast"
export type VideoTier = "ultra" | ModelTier | "fast"

/** One chat tier resolved by the deployment to a model and a strength. */
export interface ChatTierRow {
  tier: ChatTier
  model: string
  /** Reasoning strength sent with the tier; null keeps the model default. */
  variant: string | null
  prices?: { input?: string; output?: string; cache_read?: string }
}

/** One video tier: a model, what to call it, and the resolutions the person
 *  may pick inside it, each with its per-second price when the rate table
 *  knows one. */
export interface VideoTierRow {
  replaces_models?: string[]
  tier: VideoTier
  qualities?: Record<string, "standard" | "hd">
  model: string
  /** Where a quality uses a different route from the tier default. */
  models_by_resolution?: Record<string, string>
  /** Deployment wording; empty falls back to the UI's high/medium/low. */
  label: string
  description: string
  /** Resolutions offered inside the tier, in display order. */
  resolutions: string[]
  /** The tier's default resolution. */
  resolution: string
  /** Credits per second by resolution; absent means unpriced. */
  prices: Record<string, string>
  currency: string
}

/** Tier presets. Empty lists mean the deployment shows the full pickers. */
export interface ModelTiers {
  chat: ChatTierRow[]
  video: VideoTierRow[]
  product_video?: boolean
  product_chat?: boolean
}

export interface AppConfig {
  models: ModelInfo[]
  default_model?: string
  default_agent?: string
  video_models?: VideoModelInfo[]
  default_video_model?: string
  default_video_resolution?: string
  model_tiers?: ModelTiers
  /** Voice calls with the personal assistant are switched on for this deployment. */
  voice_enabled?: boolean
  voice_input_enabled?: boolean
}

export interface AssistantRequestBinding {
  kind: "question" | "permission"
  task_id: string
  assistant_session_id: string
  workspace_id: string
  project_id: string
  run_id: string
  generation: number
  request_revision: string
  options_hash: string
}

export interface PermissionRequest {
  id: string
  session_id: string
  tool: string
  action?: string
  input?: Record<string, unknown>
  title?: string
  created_at?: string
  patterns?: string[]
  always?: string[]
  expires_at?: string | null
  assistant?: AssistantRequestBinding | null
}
export interface QuestionOption {
  label: string
  description?: string
}
/** One question in a request. The agent may ask up to a handful at once. */
export interface QuestionItem {
  question: string
  header?: string
  options?: QuestionOption[]
  /** Allow picking more than one option. */
  multiple?: boolean
  /** Resource-library selection and upload are available for this answer. */
  allow_attachments?: boolean
  /** Whether a free-text answer is accepted. Absent means yes. */
  custom?: boolean
  /** Structured context rendered by first-party confirmation cards. */
  detail?: Record<string, unknown> | null
}
export interface QuestionRequest {
  id: string
  session_id: string
  /** The questions asked together. Answered as a set, in this order. */
  questions: QuestionItem[]
  /** The tool call waiting on this, when it came from one. */
  tool?: { messageID?: string; callID?: string } | null
  created_at?: string
  generation?: number
  status?: "pending" | "answered" | "rejected" | "superseded" | "cancelled" | "expired"
  draft?: QuestionDraftAnswer[]
  draft_revision?: number
  expires_at?: string | null
  assistant?: AssistantRequestBinding | null
}

export interface QuestionDraftAnswer {
  selected: string[]
  custom: string
  use_custom: boolean
  attachments?: string[] | null
}

export interface ContainerInfo {
  id: string
  name: string
  status: string
  image?: string
  created_at?: string
  port?: number | null
}

export interface AuthUser {
  id: string
  username: string
  email?: string
  role: string
}

export interface UserPreferences {
  theme?: string | null
  default_model?: string | null
  image_generation_provider?: "default" | "runninghub"
  default_agent?: string | null
  sidebar_open?: boolean | null
  extra?: Record<string, unknown> | null
}

export interface FileEntry {
  name: string
  path: string
  is_dir: boolean
  size?: number
}
