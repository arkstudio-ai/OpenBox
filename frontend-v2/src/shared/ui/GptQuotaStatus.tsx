import { useTranslation } from "react-i18next"
import type { CreditBalance, GptQuota } from "@/shared/api/billing"
import { cn } from "@/shared/lib/cn"

export function gptQuotaExhausted(quota: GptQuota | undefined, mode: CreditBalance["mode"] | undefined) {
  return mode === "enforce" && !!quota && !quota.unlimited && quota.used_percent >= 100
    && (quota.reset_at == null || Date.parse(quota.reset_at) > Date.now())
}

export function GptQuotaStatus({ quota, mode, compact = false }: {
  quota: GptQuota | undefined
  mode?: CreditBalance["mode"]
  compact?: boolean
}) {
  const { t, i18n } = useTranslation("billing")
  if (!quota || !Number.isFinite(quota.used_percent)) return null
  if (quota.unlimited)
    return <div className={cn("text-n700", compact ? "text-2xs leading-snug" : "text-sm")}>{t("quota.unlimited")}</div>
  const percent = Math.max(0, Math.min(100, quota.used_percent))
  const resets = quota.reset_at == null ? NaN : Date.parse(quota.reset_at)
  const date = Number.isFinite(resets) ? new Intl.DateTimeFormat(i18n.resolvedLanguage, {
    timeZone: "Asia/Shanghai", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(resets) : null
  const exhausted = gptQuotaExhausted(quota, mode)
  const status = t(date ? "quota.weeklyUsed" : "quota.trialUsed", { percent })
  const message = exhausted
    ? date ? t("quota.exhausted", { date }) : t("quota.trialExhausted")
    : date ? t("quota.reset", { date }) : null

  return (
    <div
      className={cn("flex flex-col gap-0.5", compact ? "text-2xs leading-snug" : "text-sm",
        exhausted ? "text-dangerink" : "text-n700")}
      role={exhausted ? "status" : undefined}
    >
      <span>{status}</span>
      {message && <span className={cn(!exhausted && "text-n600")}>{message}</span>}
    </div>
  )
}
