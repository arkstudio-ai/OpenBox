import { useState } from "react"
import { button, field, primary } from "../shared"
import type { UploadAsset, VoiceSelection } from "./api"
import { Block, ConfirmArtifactClear, FileUploadField, label, type StageProps } from "./fields"
import { useWorkshopText } from "./text"

type Props = Pick<StageProps, "draft" | "busy" | "save"> & { upload: UploadAsset }

export function VoiceReferenceStage({ draft, busy, save, upload }: Props) {
  const t = useWorkshopText()
  const saved = draft.voice_reference
  const [kind, setKind] = useState<VoiceSelection["kind"]>(saved?.kind ?? "upload")
  const [assetId, setAssetId] = useState(saved?.kind === "upload" ? saved.asset_id : "")
  const [start, setStart] = useState(
    String(saved?.kind === "source" ? saved.start_sec : (draft.start_sec ?? 0)),
  )
  const [duration, setDuration] = useState(String(saved?.kind === "source" ? saved.window_sec : 5))
  const [pending, setPending] = useState<VoiceSelection | null>()
  const sourceWindow =
    start !== "" &&
    duration !== "" &&
    Number(start) >= 0 &&
    Number(start) <= 3600 &&
    Number(duration) >= 2 &&
    Number(duration) <= 15 &&
    !!draft.source_asset_id
  const selection: VoiceSelection | undefined =
    kind === "upload"
      ? assetId
        ? { kind, asset_id: assetId }
        : undefined
      : sourceWindow
        ? { kind, start_sec: Number(start), duration_sec: Number(duration) }
        : undefined
  const unchanged =
    saved?.kind === selection?.kind &&
    (saved?.kind === "upload"
      ? selection?.kind === "upload" && selection.asset_id === saved.asset_id
      : selection?.kind === "source" &&
        selection.start_sec === saved?.start_sec &&
        selection.duration_sec === saved.window_sec)
  const change = (value: VoiceSelection | null) => {
    if (draft.samples.length) setPending(value)
    else void save({ voice_reference: value })
  }

  return (
    <div className="mt-4">
      <Block title={t("voiceReference.title")} hint={t("voiceReference.rights")}>
        {draft.voice_reference_media_url && (
          <audio
            controls
            preload="none"
            className="w-full"
            src={draft.voice_reference_media_url}
            aria-label={t("voiceReference.current")}
          />
        )}
        <label className={label}>
          {t("voiceReference.method")}
          <select
            className={field}
            value={kind}
            disabled={busy}
            onChange={(event) => setKind(event.target.value === "source" ? "source" : "upload")}
          >
            <option value="upload">{t("voiceReference.upload")}</option>
            <option value="source" disabled={!draft.source_asset_id}>
              {t("voiceReference.extract")}
            </option>
          </select>
        </label>
        {kind === "upload" ? (
          <FileUploadField
            accept=".wav,.mp3,.m4a,audio/wav,audio/mpeg,audio/mp4"
            name={t("voiceReference.file")}
            value={assetId}
            onChange={setAssetId}
            upload={upload}
            disabled={busy}
          />
        ) : (
          <div className="grid gap-2 sm:grid-cols-2">
            <label className={label}>
              {t("voiceReference.start")}
              <input
                className={field}
                type="number"
                min={0}
                max={3600}
                step="any"
                value={start}
                disabled={busy}
                onChange={(event) => setStart(event.target.value)}
              />
            </label>
            <label className={label}>
              {t("voiceReference.duration")}
              <input
                className={field}
                type="number"
                min={2}
                max={15}
                step="any"
                value={duration}
                disabled={busy}
                onChange={(event) => setDuration(event.target.value)}
              />
            </label>
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className={primary}
            disabled={busy || !selection || unchanged}
            onClick={() => selection && change(selection)}
          >
            {t("voiceReference.save")}
          </button>
          {saved && (
            <button type="button" className={button} disabled={busy} onClick={() => change(null)}>
              {t("voiceReference.remove")}
            </button>
          )}
        </div>
      </Block>
      <ConfirmArtifactClear
        notice={pending === undefined ? null : t("voiceReference.clearSamples")}
        cancel={() => setPending(undefined)}
        confirm={() => {
          if (pending !== undefined) void save({ voice_reference: pending })
          setPending(undefined)
        }}
      />
    </div>
  )
}
