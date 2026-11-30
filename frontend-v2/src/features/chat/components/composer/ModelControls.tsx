import { useTranslation } from "react-i18next"
import { Clapperboard, SlidersHorizontal } from "lucide-react"
import type { useComposerModels } from "../../hooks/useComposerModels"
import { ModelLogo } from "../ModelLogo"
import { ModelMenuRows } from "./ModelPicker"
import { ReasoningPicker } from "./ReasoningPicker"
import { TierPicker } from "./TierPicker"
import { VideoModelMenuRows } from "./VideoModelPicker"

interface Props {
  choices: ReturnType<typeof useComposerModels>
  chatOnly?: boolean
}

/** The composer's model controls: chat model, its strength, video model.
 *
 *  With tiers declared, each catalogue folds into a tier picker. The
 *  catalogue behind it is an admin's view — everyone else reads the tiers and
 *  nothing about routing — and the strength picker goes with it: a tier
 *  already carries its strength, and a second knob beside it would make
 *  tier preset ambiguous. Without tiers, the plain pickers stay as they were.
 */
/** Demo build: resolutions by their everyday Chinese names. */
function resolutionLabel(resolution: string): string {
  const lines = Number.parseInt(resolution, 10)
  if (!Number.isFinite(lines)) return resolution
  if (lines >= 2000) return "超高清"
  if (lines >= 1080) return "超清"
  if (lines >= 720) return "高清"
  return "标清"
}

export function ModelControls({ choices, chatOnly = false }: Props) {
  const { t } = useTranslation("chat")
  const { models, videoModels, chat, video, reasoning, tiers } = choices
  // Demo build: nobody gets the raw model catalogue — its names are English.
  const isAdmin = false as boolean

  const chatTierOptions = tiers.chat.map((row) => ({
    tier: row.tier,
    label: t(`tier.chat.${row.tier}`),
    // Demo build: tiers only; model names are English.
    hint: "",
    description: tiers.productChat && row.prices?.input && row.prices.output
      ? t("tier.chat.prices", { input: row.prices.input, output: row.prices.output })
      : undefined,
  }))
  const videoTierOptions = tiers.video.map((row) => ({
    tier: row.tier,
    label: row.label || t(`tier.video.${row.tier}`),
    hint: "",
    description: row.description || undefined,
    defaultChip: row.resolution,
    chips: row.resolutions.map((resolution) => ({
      id: resolution,
      label: resolutionLabel(resolution),
    })),
  }))
  const videoFallbackLabel = t("tier.video.pick")

  const chatControl =
    chatTierOptions.length > 0 ? (
      <TierPicker
        className="ms-auto"
        icon={tiers.productChat
          ? <SlidersHorizontal className="text-ink size-4 flex-none" />
          : <ModelLogo id={chat.activeId ?? ""} className="text-ink size-4 flex-none" />}
        title={t("tier.chat.pick")}
        options={chatTierOptions}
        activeTier={tiers.activeChat}
        fallbackLabel={t("tier.chat.standard")}
        onPick={tiers.pickChat}
        catalogue={
          isAdmin && !tiers.productChat
            ? (close) => (
                <ModelMenuRows
                  models={models}
                  activeId={chat.activeId}
                  onPick={(id) => {
                    chat.pick(id)
                    close()
                  }}
                />
              )
            : undefined
        }
      />
    ) : // Demo build: with no tiers configured there is only the raw (English) model list — show nothing.
    null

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
          isAdmin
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
    ) : null

  return (
    <>
      {chatControl}
      {!tiers.productChat && (chatTierOptions.length === 0 || isAdmin) && (
        <ReasoningPicker
          variants={reasoning.variants}
          activeId={reasoning.activeId}
          defaultId={reasoning.defaultId}
          onPick={reasoning.pick}
        />
      )}
      {/* Beside the chat model on purpose — the two are picked independently,
          and a person setting up a video turn expects to choose both in one
          place. */}
      {!chatOnly && videoControl}
    </>
  )
}
