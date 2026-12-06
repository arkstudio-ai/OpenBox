import { useTranslation } from "react-i18next"
import { Clapperboard } from "lucide-react"
import { useAuthStore } from "@/shared/api/auth-store"
import type { useComposerModels } from "../../hooks/useComposerModels"
import { TierPicker } from "./TierPicker"
import { VideoModelMenuRows, VideoModelPicker } from "./VideoModelPicker"

interface Props {
  choices: ReturnType<typeof useComposerModels>
  chatOnly?: boolean
}

export function ModelControls({ choices, chatOnly = false }: Props) {
  const { t } = useTranslation("chat")
  const { videoModels, video, tiers } = choices
  const isAdmin = useAuthStore((s) => s.user?.role) === "admin"

  const videoName = (id: string | undefined) => videoModels.find((m) => m.id === id)?.name ?? id ?? ""
  const videoTierOptions = tiers.video.map((row) => ({
    tier: row.tier,
    label: tiers.productVideo ? t(`tier.video.product.${row.tier}`, { defaultValue: row.label })
      : row.label || t(`tier.video.${row.tier}`),
    hint: tiers.productVideo ? "" : videoName(row.model),
    description: tiers.productVideo ? undefined : row.description || undefined,
    defaultChip: row.resolution,
    chips: row.resolutions.map((resolution) => {
      const quality = row.qualities?.[resolution]
      const price = row.prices?.[resolution]
      return { id: resolution, label: tiers.productVideo ? t(`tier.video.quality.${quality ?? "standard"}`) : resolution,
        note: tiers.productVideo && price ? t("tier.video.perSecond", { price }) : undefined }
    }),
  }))
  const videoFallbackLabel = tiers.productVideo ? t("tier.video.pick") : [videoName(video.activeId), video.activeResolution ?? ""]
    .filter(Boolean)
    .join(" ")

  const videoControl =
    videoTierOptions.length > 0 && videoModels.length > 0 ? (
      <TierPicker
        icon={<Clapperboard className="text-ink size-4 flex-none" />}
        title={t("tier.video.pick")}
        options={videoTierOptions}
        activeTier={tiers.activeVideo}
        activeChip={video.activeResolution}
        fallbackLabel={videoFallbackLabel}
        onPick={tiers.pickVideo}
        catalogue={
          isAdmin && !tiers.productVideo
            ? (close) => (
                <VideoModelMenuRows
                  models={videoModels}
                  activeId={video.activeId}
                  activeResolution={video.activeResolution}
                  onPick={(id, resolution) => {
                    video.pick(id, resolution)
                    close()
                  }}
                />
              )
            : undefined
        }
      />
    ) : tiers.productVideo ? null : (
      <VideoModelPicker
        models={videoModels}
        activeId={video.activeId}
        activeResolution={video.activeResolution}
        onPick={video.pick}
      />
    )

  return chatOnly && !tiers.productVideo ? null : videoControl
}
