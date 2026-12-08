// The approval card: a tool call waiting for the user's go-ahead.
//
// It rides on a durable question whose `detail.kind` is "approval"
// (docs/plans/durable-approvals.md「卡片」), so the three options (allow once,
// always allow, deny) and the reply are QuestionDock's; this only shows the
// tool, its targets, what "Always allow" would remember, and how long the
// waiting run holds on. The server clears `live_deadline` once that run has
// died; the card then waits like any question, without a countdown.
import { useTranslation } from "react-i18next"
import type { QuestionItem } from "@/shared/types/api"
import { formatClock } from "@/shared/lib/format"
import { useNow } from "../hooks/useNow"
import { alwaysScope, readApprovalDetail } from "../lib/approval-card"
import { previewInput } from "../lib/tool-map"

function Countdown({ deadline }: { deadline: string }) {
  const { t } = useTranslation("chat")
  const at = Date.parse(deadline)
  const now = useNow(Number.isFinite(at))
  const seconds = Number.isFinite(at) ? Math.ceil((at - now) / 1000) : 0
  // At zero the waiting run gives up and the card leaves with question.cancelled.
  if (seconds <= 0) return null
  return (
    <p role="timer" className="text-n600 text-xs tabular-nums">
      {t("permission.countdown", { time: formatClock(seconds) })}
    </p>
  )
}

export function ApprovalDetail({ item }: { item: QuestionItem }) {
  const { t } = useTranslation("chat")
  const detail = readApprovalDetail(item.detail)
  if (!detail) return null
  const preview = previewInput(detail.input)
  const scope = alwaysScope(detail.tool, detail.always, t)
  return (
    <div className="flex flex-col gap-1.5">
      <div className="bg-n100 flex flex-col gap-1 rounded-lg p-3">
        {detail.tool && <span className="text-ink font-mono text-sm">{detail.tool}</span>}
        {preview && <span className="text-n600 font-mono text-xs break-all">{preview}</span>}
        {/* A serialized object ends with "}", so a trailing ellipsis means the preview was cut. */}
        {preview.endsWith("…") && (
          <details className="text-xs">
            <summary className="cursor-pointer">{t("permission.details")}</summary>
            <pre className="mt-2 max-h-60 overflow-auto break-all whitespace-pre-wrap">
              {JSON.stringify(detail.input, null, 2)}
            </pre>
          </details>
        )}
        {detail.patterns.length > 0 && (
          <p className="text-xs break-all">
            {t("permission.targets", { targets: detail.patterns.join(", ") })}
          </p>
        )}
        {scope && <p className="text-xs break-all">{scope}</p>}
      </div>
      {detail.liveDeadline && <Countdown key={detail.liveDeadline} deadline={detail.liveDeadline} />}
    </div>
  )
}
