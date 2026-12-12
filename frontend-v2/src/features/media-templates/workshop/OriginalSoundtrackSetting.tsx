import { useState } from "react"
import { ConfirmArtifactClear, panel, type StageProps } from "./fields"
import { useWorkshopText } from "./text"

export function OriginalSoundtrackSetting({
  draft,
  busy,
  save,
}: Pick<StageProps, "draft" | "busy" | "save">) {
  const t = useWorkshopText()
  const [pending, setPending] = useState<boolean | null>(null)
  if (!draft.source_asset_id) return null

  const setEnabled = (enabled: boolean) => {
    if (draft.samples.some((sample) => sample.asset_id)) setPending(enabled)
    else void save({ use_original_soundtrack: enabled })
  }
  return (
    <div className={`${panel} mt-4 grid gap-2`}>
      <label className="flex items-center gap-2 text-sm font-medium">
        <input
          type="checkbox"
          checked={draft.use_original_soundtrack === true}
          disabled={busy || Boolean(draft.active) || draft.status !== "draft"}
          aria-describedby="original-soundtrack-hint"
          onChange={(event) => setEnabled(event.target.checked)}
        />
        {t("originalSoundtrack.label")}
      </label>
      <p className="text-n600 text-sm" id="original-soundtrack-hint">
        {t("originalSoundtrack.hint")}
      </p>
      <ConfirmArtifactClear
        notice={pending === null ? null : t("originalSoundtrack.clearSamples")}
        cancel={() => setPending(null)}
        confirm={() => {
          if (pending !== null) void save({ use_original_soundtrack: pending })
          setPending(null)
        }}
      />
    </div>
  )
}
