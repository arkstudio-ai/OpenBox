import { useQuery } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { MEDIA, useMediaScope, type MediaStatus } from "../api"
import type { HandheldShape } from "../motion-filters"

export const WORKSHOP = `${MEDIA}/workshop`
export const RESOLUTIONS = ["480p", "768p", "1080p", "2k"] as const
export const TEMPLATE_DURATIONS = [15, 30, 45, 60] as const
export const SEGMENT_SECONDS = 15
export const RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"] as const

export type Resolution = (typeof RESOLUTIONS)[number]
export type ImageNeed = "optional" | "required"
export type SampleImageSource = "generated" | "uploaded" | "none"
export type SampleImageMode = "upload" | "generate" | "model"
export type SampleImageTask = {
  role: string
  status: "queued" | "in_progress" | "ready" | "failed"
  source: SampleImageSource
  asset_id?: string | null
  error?: string | null
  name?: string
}
export type SampleImageError = { role: string; reason: string }
export type SpeechLine = { speaker: "hero"; text: string }
export type SkeletonItem = {
  key: string
  fact: string
  physical?: string
  max_chars?: number
  segment?: number
}
export type SpeechWindow = { from_sec: number; to_sec: number; speaker: string; chars?: number }
export type Direction = { name: string; example: string }
export type SegmentRules = { action: string; speech: SpeechWindow[] }
export interface Rules {
  segments?: SegmentRules[]
  action: string
  speech: SpeechWindow[]
  skeleton: SkeletonItem[]
  core: string
  directions: Direction[]
  scope: string
  industry_hints: Record<string, string>
  /** The template's reference pictures, in order: none, one or several. */
  needs: Record<string, ImageNeed>
  /** What the author calls each picture; the two built-in ones need no name. */
  need_names?: Record<string, string>
}

export type SamplePart = {
  prompt: string
  mapping: Record<string, string>
  spoken_lines: SpeechLine[]
  no_speech?: boolean
}
export interface SamplePlan {
  id: string
  idea: string
  continuity?: string
  segments?: SamplePart[]
  prompt: string
  mapping: Record<string, string>
  spoken_lines: SpeechLine[]
  no_speech?: boolean
  hero_image_id?: string | null
  product_image_id?: string | null
  hero_image_mode?: SampleImageMode
  product_image_mode?: SampleImageMode
  /** Pictures for the template's own slots, keyed by slot. */
  extra_images?: Record<string, { mode: SampleImageMode; asset_id?: string | null }>
  resolution?: Resolution
}

export interface Job {
  job_id?: string | null
  status: string
  asset_id?: string | null
  media_url?: string | null
  approved?: boolean
  error?: string | null
}

export interface Whitebox extends Job {
  retain_source_audio?: boolean
  facts?: {
    duration_sec?: number
    duration_matches?: boolean
    ratio_matches?: boolean
    width?: number
    height?: number
    has_audio?: boolean
    has_subtitles?: boolean
    has_text?: boolean | null
    findings?: string[]
    text_items?: { text: string; seconds?: number | null }[]
  } | null
  text_override?: DialogueOverride | null
}

export type SegmentProgress = { segment: number; status: string; error?: string; failure_code?: string }
export interface Sample extends Job {
  parts?: SegmentProgress[]
  sample_id: string
  image_sources?: Record<string, SampleImageSource>
  image_error?: SampleImageError
  transcript?: string | null
  transcription_error?: string | null
  soundtrack_fallback?: boolean
  dialogue_matches?: boolean | null
  dialogue_override?: DialogueOverride | null
}

export type DialogueOverride = { reason: string; operator_id: string; created_at: string }

export type ActionName =
  | "start_whitebox"
  | "refresh"
  | "review_whitebox"
  | "draft_rules"
  | "start_sample"
  | "transcribe_sample"
  | "review_sample"
  | "cancel"
  | "abandon_unknown"
  | "submit"
  | "withdraw"
  | "reopen"

export type Action = {
  action: ActionName
  sample_id?: string
  segment?: number
  approved?: boolean
  override_reason?: string
  resolution_reason?: string
}
export type UploadAsset = (file: File, onProgress: (fraction: number) => void) => Promise<string>
export type UploadWorkshopAsset = (
  sessionId: string,
  ...parameters: Parameters<UploadAsset>
) => Promise<string>

export interface DraftSummary {
  id: string
  session_id: string
  revision: number
  title: string
  status: MediaStatus
}

export type VoiceSelection =
  { kind: "upload"; asset_id: string } | { kind: "source"; start_sec: number; duration_sec: number }

export type SavedVoice = { asset_id: string; duration_sec: number } & (
  { kind: "upload" } | { kind: "source"; start_sec: number; window_sec: number }
)

export interface Draft extends DraftSummary {
  voice_reference?: SavedVoice | null
  voice_reference_media_url?: string | null
  source_asset_id?: string | null
  source_media_url?: string | null
  whitebox_prompt?: string | null
  retain_source_audio?: boolean
  start_sec?: number | null
  use_original_soundtrack?: boolean
  duration_sec?: number | null
  segment_starts?: number[]
  whiteboxes?: (Whitebox | null)[]
  aspect_ratio?: string | null
  rules?: Rules | null
  sample_plans: SamplePlan[]
  scene?: string | null
  scenes?: string[]
  industries: string[]
  handheld_shape?: HandheldShape | null
  tags: string[]
  whitebox?: Whitebox | null
  samples: Sample[]
  sample_images?: Record<string, SampleImageTask[]>
  active?: {
    action: ActionName
    request_id: string
    sample_id?: string | null
    segment?: number
    parts?: SegmentProgress[]
    job_id?: string
    status?: string
    image_tasks?: SampleImageTask[]
    can_abandon?: boolean
  } | null
  edition_id?: string | null
  can_submit?: boolean
  step_error?: string | null
  step_image_error?: (SampleImageError & { sample_id: string }) | null
  rejection_reason?: string | null
}

export type DraftPatch = Partial<
  Pick<
    Draft,
    | "title"
    | "source_asset_id"
    | "whitebox_prompt"
    | "retain_source_audio"
    | "start_sec"
    | "use_original_soundtrack"
    | "duration_sec"
    | "segment_starts"
    | "aspect_ratio"
    | "rules"
    | "sample_plans"
    | "scene"
    | "scenes"
    | "industries"
    | "handheld_shape"
    | "tags"
  >
> & { voice_reference?: VoiceSelection | null }

export function segmentCount(duration?: number | null) {
  return Math.max(1, Math.floor((duration ?? SEGMENT_SECONDS) / SEGMENT_SECONDS))
}

export function whiteboxesReady(draft: Draft) {
  if (segmentCount(draft.duration_sec) === 1) return draft.whitebox?.approved === true
  return (
    draft.whiteboxes?.length === segmentCount(draft.duration_sec) &&
    draft.whiteboxes.every((box) => box?.approved === true)
  )
}

export function workshopPath(id: string) {
  return `${WORKSHOP}/${encodeURIComponent(id)}`
}

export function useWorkshopScope() {
  return [...useMediaScope(), "workshop"] as const
}

export function useWorkshopList() {
  const scope = useWorkshopScope()
  return useQuery({
    enabled: !!scope[2],
    queryKey: scope,
    queryFn: ({ signal }) => http.get<{ items: DraftSummary[] }>(WORKSHOP, { signal }),
    staleTime: 15_000,
    retry: false,
  })
}

export function useWorkshopDraft(id: string | undefined) {
  const scope = useWorkshopScope()
  return useQuery({
    enabled: !!id && !!scope[2],
    queryKey: [...scope, id],
    queryFn: ({ signal }) => http.get<Draft>(workshopPath(id ?? ""), { signal }),
    retry: false,
  })
}
