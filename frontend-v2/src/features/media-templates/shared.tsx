import { Image as ImageIcon, Film } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/shared/lib/cn"
import type { Media, Template } from "./api"

export const field = "border-hair bg-bg text-ink min-h-9 w-full rounded-lg border px-3 py-2 text-sm"
export const button =
  "border-hair bg-card hover:bg-hairsoft text-ink inline-flex min-h-9 items-center justify-center gap-1.5 rounded-full border px-4 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-50"
export const primary = cn(button, "bg-ink text-bg hover:bg-n800 hover:text-bg border-transparent")

export function useMediaText() {
  const { t, i18n } = useTranslation("skills")
  return {
    tx: (key: string, values?: Record<string, string | number>) => t(`mediaTemplates.${key}`, values),
    title: (row: Template) => row.title_translations?.[i18n.language] ?? row.title,
  }
}

/** 功能 · 类型 · 行业 as one line; a template without industries serves all of them. */
export function useClassification() {
  const { tx } = useMediaText()
  const industries = (row: Template) =>
    row.industries === undefined ? "" : row.industry_labels?.join("、") || tx("universal")
  return {
    industries,
    line: (row: Template) =>
      [tx(`entries.${row.entry_id}`), row.scene_label, industries(row)].filter(Boolean).join(" · "),
  }
}

/** One or more types; the order shown is the taxonomy's, whatever order they were picked in. */
export function ScenePicker({
  options,
  value,
  onChange,
  disabled = false,
}: {
  options: { id: string; label: string }[]
  value: string[]
  onChange: (value: string[]) => void
  disabled?: boolean
}) {
  const { tx } = useMediaText()
  const chip = (on: boolean) => cn(button, "min-h-8 px-3", on && "border-a700 bg-hairsoft text-a700")
  return (
    <fieldset className="grid gap-1.5 text-sm" disabled={disabled}>
      <legend className="mb-1.5">{tx("category")}</legend>
      <div className="flex flex-wrap gap-2">
        {options.map((option) => {
          const on = value.includes(option.id)
          return (
            <button
              key={option.id}
              type="button"
              aria-pressed={on}
              className={chip(on)}
              onClick={() =>
                onChange(
                  options.map(({ id }) => id).filter((id) => (id === option.id ? !on : value.includes(id))),
                )
              }
            >
              {option.label}
            </button>
          )
        })}
      </div>
      <p className="text-n600 text-xs">{tx("categoryHint")}</p>
    </fieldset>
  )
}

/** The types a card is filed under; cards from before multiple types carry only ``scene``. */
export const scenesOf = (row: { scene?: string | null; scenes?: string[] }) =>
  row.scenes?.length ? row.scenes : row.scene ? [row.scene] : []

/** Any number of industries; none, or all of them, is the universal template. */
export function IndustryPicker({
  options,
  value,
  onChange,
  disabled = false,
}: {
  options: { id: string; label: string }[]
  value: string[]
  onChange: (value: string[]) => void
  disabled?: boolean
}) {
  const { tx } = useMediaText()
  const universal = value.length === 0 || value.length === options.length
  const chip = (on: boolean) => cn(button, "min-h-8 px-3", on && "border-a700 bg-hairsoft text-a700")
  return (
    <fieldset className="grid gap-1.5 text-sm" disabled={disabled}>
      <legend className="mb-1.5">{tx("industry")}</legend>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          aria-pressed={universal}
          className={chip(universal)}
          onClick={() => onChange([])}
        >
          {tx("universal")}
        </button>
        {options.map((option) => {
          const on = !universal && value.includes(option.id)
          return (
            <button
              key={option.id}
              type="button"
              aria-pressed={on}
              className={chip(on)}
              onClick={() => {
                const next = on
                  ? value.filter((id) => id !== option.id)
                  : [...(universal ? [] : value), option.id]
                onChange(next.length === options.length ? [] : next)
              }}
            >
              {option.label}
            </button>
          )
        })}
      </div>
      <p className="text-n600 text-xs">{tx("industryHint")}</p>
    </fieldset>
  )
}

export function Preview({ media, thumbnail = false }: { media?: Media | null; thumbnail?: boolean }) {
  const { tx } = useMediaText()
  const video = media?.mime?.startsWith("video/")
  const playable = video && !thumbnail && Boolean(media?.media_url)
  const url = thumbnail
    ? media?.poster_url || (video ? null : media?.media_url)
    : media?.media_url || media?.poster_url
  const placeholder = video ? <Film size={22} /> : <ImageIcon size={22} />
  if (!url)
    return (
      <div
        className="bg-hairsoft text-n500 flex min-h-20 items-center justify-center rounded-lg"
        title={tx("unavailable")}
      >
        {placeholder}
      </div>
    )
  return playable ? (
    <video
      controls
      preload="metadata"
      poster={media?.poster_url ?? undefined}
      src={url}
      aria-label={media?.name || tx("preview")}
      className="bg-n900 max-h-96 w-full rounded-lg"
    />
  ) : (
    <img
      src={url}
      loading="lazy"
      alt={media?.name || ""}
      className={cn("w-full rounded-lg", thumbnail ? "aspect-video object-cover" : "max-h-96 object-contain")}
    />
  )
}
