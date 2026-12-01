/* eslint-disable i18next/no-literal-string -- demo build: Simplified Chinese only */
// Demo build: the enterprise's business operations, read back from its own
// records (backend auth/demo_oplog.py, GET /api/auth/demo/operation-log).
import { useQuery } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { timeLabel } from "./LoginLogPage"

interface OperationRow {
  at: string
  kind: string
  detail: string
}

export function OperationLogPage() {
  const userId = useAuthStore((s) => s.user?.id)
  const { data, isLoading, isError } = useQuery({
    queryKey: ["demo", "operation-log", userId],
    queryFn: () => http.get<{ items: OperationRow[] }>("/api/auth/demo/operation-log"),
    enabled: !!userId,
    staleTime: 15_000,
  })
  const rows = data?.items ?? []

  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="border-hair bg-card scr min-w-0 overflow-x-auto rounded-xl border">
        <table className="w-full min-w-[560px] text-left text-sm">
          <thead className="text-n600 text-xs">
            <tr>
              <th className="px-4 py-3 font-medium">操作时间</th>
              <th className="px-4 py-3 font-medium">操作类型</th>
              <th className="px-4 py-3 font-medium">操作内容</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => (
              <tr key={`${row.at}-${row.kind}-${index}`} className="border-hair border-t">
                <td className="px-4 py-3 whitespace-nowrap tabular-nums">{timeLabel(row.at)}</td>
                <td className="px-4 py-3 whitespace-nowrap">{row.kind}</td>
                <td className="text-n700 px-4 py-3">{row.detail}</td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr className="border-hair border-t">
                <td colSpan={3} className="text-n600 px-4 py-8 text-center">
                  {isLoading ? "正在加载…" : isError ? "操作日志暂时读取不到，请稍后再试。" : "还没有操作记录。"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <p className="text-n600 text-xs">显示最近 200 条业务操作，最新的在最上面。</p>
    </div>
  )
}
