// A video pick applies to future segments and carries its specific resolution.
import type {
  AppConfig,
  VideoTier,
  VideoModelInfo,
  VideoTierRow,
} from "@/shared/types/api"
import { useVideoModelChoice } from "./useVideoModelChoice"

// Stable identities, so a picker is not handed a fresh array on every render.
const EMPTY_VIDEO_MODELS: VideoModelInfo[] = []
const EMPTY_VIDEO_TIERS: VideoTierRow[] = []

interface Options {
  config?: AppConfig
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
  sessionVideoModel,
  sessionVideoResolution,
  sessionKey,
}: Options) {
  const videoModels = config?.video_models ?? EMPTY_VIDEO_MODELS
  const videoTiers = config?.model_tiers?.video ?? EMPTY_VIDEO_TIERS
  const productVideo = config?.model_tiers?.product_video === true
  const { video, activeVideoTier, pickVideoTier } = useComposerVideo({
    config, sessionVideoModel, sessionVideoResolution, sessionKey,
  }, videoTiers, videoModels, productVideo)
  return {
    videoModels,
    video,
    tiers: {
      video: videoTiers,
      productVideo,
      activeVideo: activeVideoTier,
      pickVideo: pickVideoTier,
    },
  }
}
