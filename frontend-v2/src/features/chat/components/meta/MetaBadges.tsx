// The data badges that sit above an assistant turn's action row, the origin
// badge under a user bubble, plus the shared timestamp label. All
// colours/sizes are token-driven (design appendix D).
import type { ReactNode } from "react"
import { ArrowDownToLine, ArrowUpFromLine, Bot, Coins, ClockArrowUp, ClockCheck, Database } from "lucide-react"
import { useTranslation } from "react-i18next"
import { useAssistantNames } from "@/shared/appearance/useAssistantNames"
import { useLiveElapsed } from "@/shared/hooks/useLiveElapsed"
import { cn } from "@/shared/lib/cn"
import { formatCredits, formatDuration, formatNumber } from "@/shared/lib/format"
import { Tooltip } from "@/shared/ui/Tooltip"
import type { TurnUsage } from "../../lib/turn-view"
import { useConfigQuery } from "../../api/config"
import { useSessionQuery } from "../../api/message-actions"
import { ModelLogo } from "../ModelLogo"

const BADGE =
  "ms-0.5 inline-flex items-center gap-1.5 rounded bg-n200/40 px-1.5 py-0.5 font-mono text-2xs leading-3.5 text-n600/70 select-none whitespace-nowrap"

/** Use the composer's localized tier name without exposing the underlying model.
 *  An unknown tier stays hidden, including while its configuration is loading. */
export function ModelBadge({ sessionId }: { sessionId: string }) {
  const { t } = useTranslation("chat")
  const { data } = useSessionQuery(sessionId)
  const { data: config } = useConfigQuery()
  const model = data?.model?.trim()
  const tier = config?.model_tiers?.chat.find((row) => row.model === model)?.tier
  if (!model || !tier) return null
  return (
    <span aria-label={t("meta.model")} className={cn(BADGE, "max-w-48")}>
      {!config?.model_tiers?.product_chat && <ModelLogo id={model} className="size-3 shrink-0" />}
      <span className="truncate">{t(`tier.chat.${tier}`)}</span>
    </span>
  )
}

/** Under a user-role message the personal assistant sent on the user's behalf.
 *  Always visible: unlike the hover-revealed meta strip, it says who spoke. */
export function SentByAssistantBadge() {
  const { t } = useTranslation("chat")
  const name = useAssistantNames().mention
  return (
    <span className={BADGE}>
      <Bot className="size-3" strokeWidth={1.4} aria-hidden />
      {t("message.sentByAssistant", { name })}
    </span>
  )
}

function TokenMetric({ label, value, icon }: { label: string; value: string; icon: ReactNode }) {
  return (
    <Tooltip label={label}>
      <span className="inline-flex items-center gap-0.5" aria-label={label}>
        {icon}
        {value}
      </span>
    </Tooltip>
  )
}

/** Input / output / cache token counts, plus cost when the backend priced it. */
export function TokenBadge({ usage }: { usage: TurnUsage }) {
  const { t } = useTranslation("chat")
  const { input, output, cache, cacheRead, reportedSteps, usageSteps, credits } = usage
  if (!input && !output && !cache && !credits.length) return null
  return (
    <span className={BADGE}>
      {input > 0 && (
        <TokenMetric
          label={t("meta.inputTokens")}
          value={formatNumber(input)}
          icon={<ArrowUpFromLine className="size-3" strokeWidth={1.4} />}
        />
      )}
      {output > 0 && (
        <TokenMetric
          label={t("meta.outputTokens")}
          value={formatNumber(output)}
          icon={<ArrowDownToLine className="size-3" strokeWidth={1.4} />}
        />
      )}
      {cache > cacheRead && (
        <TokenMetric
          label={t("meta.cacheTokens")}
          value={formatNumber(cache)}
          icon={<Database className="size-3" strokeWidth={1.4} />}
        />
      )}
      {usageSteps > 0 && (
        <TokenMetric
          label={t("meta.cacheReadCoverage", { reported: reportedSteps, total: usageSteps })}
          value={reportedSteps ? `${formatNumber(cacheRead)} · ${reportedSteps}/${usageSteps}` : `— · 0/${usageSteps}`}
          icon={<Database className="size-3" strokeWidth={1.4} />}
        />
      )}
      {credits.map(({ category, status, amount }) => {
        const label = t(`meta.usage.${category}.${status}`)
        return <TokenMetric key={category + status} label={label}
          value={status === "unpriced" ? label : `${label} ${formatCredits(amount, 12)}`}
          icon={<Coins className="size-3" strokeWidth={1.4} />} />
      })}
    </span>
  )
}

/** Step durations already include their tools. Only the unfinished step adds live time. */
export function LatencyBadge({
  liveStepStart,
  streaming,
  durationSec,
  completedLabel,
}: {
  liveStepStart?: string
  streaming: boolean
  durationSec: number
  completedLabel?: string
}) {
  const { t } = useTranslation("chat")
  const liveMs = useLiveElapsed(liveStepStart, streaming && Boolean(liveStepStart))
  const seconds = durationSec + liveMs / 1000
  if (seconds <= 0) return null
  const desc = streaming ? t("meta.generationDuration") : completedLabel ?? t("meta.totalDuration")
  return (
    <Tooltip label={desc}>
      <span aria-label={desc} className={BADGE}>
        {streaming ? (
          <ClockArrowUp className="size-3" strokeWidth={1.4} />
        ) : (
          <ClockCheck className="size-3" strokeWidth={1.4} />
        )}
        {formatDuration(seconds)}
      </span>
    </Tooltip>
  )
}

interface TimestampParts {
  label: string
  title: string
}

/** Today → "Today HH:MM", otherwise the full localized date + time. */
function useTimestamp(iso: string): TimestampParts | null {
  const { t, i18n } = useTranslation("common")
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return null
  const now = new Date()
  const isToday = date.toDateString() === now.toDateString()
  const time = new Intl.DateTimeFormat(i18n.language, { hour: "2-digit", minute: "2-digit" }).format(date)
  const day = new Intl.DateTimeFormat(i18n.language, {
    year: "numeric",
    month: "short",
    day: "numeric",
  }).format(date)
  const title = t("time.fullDateTime", { date: day, time })
  return { label: isToday ? t("time.todayTime", { time }) : title, title }
}

export function MessageTimestamp({ iso }: { iso: string }) {
  const stamp = useTimestamp(iso)
  if (!stamp) return null
  return (
    <span className="text-n600 inline-flex h-6 items-center tabular-nums" title={stamp.title}>
      {stamp.label}
    </span>
  )
}
