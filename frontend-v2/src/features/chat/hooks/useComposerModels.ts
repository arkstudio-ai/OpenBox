// The composer's two independent model choices, resolved in one place.
//
// Chat model and video model are picked separately and mean different things —
// one retargets the next turn, the other only reaches video segments not yet
// submitted. What they share is the same fallback shape (unsent pick → the
// session's record → the deployment default), and doing that twice inline put
// Composer over the complexity ceiling for no benefit to the reader.
//
// Tiers sit on top of both: a deployment declares presets for each kind,
// each resolving to a real model. The
// picker and reply badges show the tier; the wire, sessions and billing
// still carry the model.
import type {
  AppConfig,
  ChatTier,
  ChatTierRow,
  ModelInfo,
  VideoTier,
  VideoModelInfo,
  VideoTierRow,
} from "@/shared/types/api"
import { useModelChoice } from "./useModelChoice"
import { useReasoningChoice } from "./useReasoningChoice"
import { useVideoModelChoice } from "./useVideoModelChoice"

// Stable identities, so a picker is not handed a fresh array on every render.
const EMPTY_MODELS: ModelInfo[] = []
const EMPTY_VIDEO_MODELS: VideoModelInfo[] = []
const EMPTY_CHAT_TIERS: ChatTierRow[] = []
const EMPTY_VIDEO_TIERS: VideoTierRow[] = []

interface Options {
  config?: AppConfig
  sessionModel?: string
  sessionVariant?: string | null
  sessionVideoModel?: string
  sessionVideoResolution?: string
  sessionKey?: string
}

function videoModelFor(row: VideoTierRow, resolution: string | undefined) {
  return row.models_by_resolution?.[resolution ?? ""] ?? row.model
}

function useComposerVideo({
  config,
  sessionVideoModel,
  sessionVideoResolution,
  sessionKey,
}: Options, videoTiers: VideoTierRow[], videoModels: VideoModelInfo[], productVideo: boolean) {
  const savedTier = productVideo ? videoTiers.find((row) => row.model === sessionVideoModel) : undefined
  const video = useVideoModelChoice({
    videoTiers,
    sessionVideoModel,
    sessionVideoResolution,
    sessionKey,
    fallback: config?.default_video_model ?? videoModels[0]?.id,
    resolutionFallback: savedTier?.resolution ?? config?.default_video_resolution,
    resolutionsByModel: Object.fromEntries(videoModels.map((model) => [model.id, model.resolutions])),
  })
  const selectedResolution = productVideo && !video.pending && sessionVideoModel && sessionVideoResolution
    ? sessionVideoResolution : video.activeResolution
  const activeVideoTier = videoTiers.find(
    (row) => videoModelFor(row, selectedResolution) === video.activeId &&
      (row.resolutions.length === 0 || row.resolutions.includes(selectedResolution ?? "")),
  )?.tier

  const pickVideoTier = (tier: VideoTier, resolution?: string) => {
    const row = videoTiers.find((candidate) => candidate.tier === tier)
    if (!row) return
    const chosen = resolution && row.resolutions.includes(resolution) ? resolution : row.resolution
    video.pick(videoModelFor(row, chosen), chosen)
  }
  return { video, activeVideoTier, pickVideoTier }
}

export function useComposerModels({
  config,
  sessionModel,
  sessionVariant,
  sessionVideoModel,
  sessionVideoResolution,
  sessionKey,
}: Options) {
  const models = config?.models ?? EMPTY_MODELS
  const videoModels = config?.video_models ?? EMPTY_VIDEO_MODELS
  const chatTiers = config?.model_tiers?.chat ?? EMPTY_CHAT_TIERS
  const videoTiers = config?.model_tiers?.video ?? EMPTY_VIDEO_TIERS
  const productChat = config?.model_tiers?.product_chat === true
  const productVideo = config?.model_tiers?.product_video === true
  const allowedSessionModel = !productChat || chatTiers.some((row) => row.model === sessionModel)
    ? sessionModel : undefined

  const chat = useModelChoice({
    sessionModel: allowedSessionModel,
    sessionKey,
    fallback: config?.default_model ?? models[0]?.id,
  })
  const { video, activeVideoTier, pickVideoTier } = useComposerVideo({
    config, sessionVideoModel, sessionVideoResolution, sessionKey,
  }, videoTiers, videoModels, productVideo)
  const reasoning = useReasoningChoice({
    model: models.find((model) => model.id === chat.activeId),
    sessionModel: allowedSessionModel,
    sessionVariant,
    sessionKey,
  })

  const activeChatRow = chatTiers.find((row) => row.model === chat.activeId)

  const pickChatTier = (tier: ChatTier) => {
    const row = chatTiers.find((candidate) => candidate.tier === tier)
    if (!row) return
    chat.pick(row.model)
    // The strength travels with the tier. Stored against the tier's model,
    // not the one still active this render — see useReasoningChoice.pickFor.
    const target = models.find((model) => model.id === row.model)
    if (target) reasoning.pickFor(target, row.variant)
  }

  return {
    models,
    videoModels,
    chat,
    video,
    reasoning: productChat && activeChatRow ? { ...reasoning, value: activeChatRow.variant } : reasoning,
    tiers: {
      chat: chatTiers,
      video: videoTiers,
      productVideo,
      activeChat: activeChatRow?.tier,
      activeVideo: activeVideoTier,
      productChat,
      pickChat: pickChatTier,
      pickVideo: pickVideoTier,
    },
  }
}
