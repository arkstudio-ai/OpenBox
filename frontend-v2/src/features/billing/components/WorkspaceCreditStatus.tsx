import { useEffect, useRef } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router"
import { useCreditBalance } from "@/shared/api/billing"
import { formatCredits } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { GptQuotaStatus } from "@/shared/ui/GptQuotaStatus"
import { toast } from "@/shared/ui/Toast"

export function WorkspaceCreditStatus() {
  const { t } = useTranslation("billing")
  const { data } = useCreditBalance()
  const warned = useRef(new Map<string, string>())
  const quota = data?.gpt_quota
  const workspaceId = data?.workspace_id
  const percent = quota?.used_percent
  const resets = quota?.reset_at

  useEffect(() => {
    if (!workspaceId || percent == null || !Number.isFinite(percent) || percent < 80 || percent >= 100) return
    const key = `bossip:gpt-quota-warning:${workspaceId}:${resets ? "weekly" : "trial"}`
    const period = resets ?? "trial"
    if (resets && Date.parse(resets) <= Date.now()) return
    if (warned.current.get(key) === period) return
    warned.current.set(key, period)
    try {
      if (localStorage.getItem(key) === period) return
      localStorage.setItem(key, period)
    } catch {
      // The mounted shell still deduplicates when storage is unavailable.
    }
    toast.warning(t("quota.warning", { percent }))
  }, [workspaceId, percent, resets, t])

  if (!data) return null
  return (
    <Link to={paths.billing("usage")}
      className="hover:bg-hairsoft flex max-w-48 flex-none flex-col rounded-md px-2 py-1 text-xs">
      <span className="text-ink tabular-nums">
        {data.unlimited ? t("usage.videoUnlimited") : t("usage.videoBalanceShort", { value: formatCredits(data.balance) })}
      </span>
      <GptQuotaStatus quota={quota} mode={data.mode} compact />
    </Link>
  )
}
