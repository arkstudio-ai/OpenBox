/* eslint-disable i18next/no-literal-string -- demo build: Simplified Chinese only */
// Demo build: the main account's view of when each of the enterprise's
// accounts signed in (backend auth/demo_seats.py, GET /api/auth/demo/login-log).
import { useQuery } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { seatLabel } from "./EnterpriseStrip"

interface LoginRow {
  at: string
  login: string
  seat: number
  ip: string | null
  user_agent: string | null
}

/** A browser's own description of itself, cut down to "Windows · Chrome". */
function deviceLabel(userAgent: string | null | undefined): string {
  const ua = userAgent ?? ""
  const system = /iPhone|iPad/.test(ua)
    ? "iOS"
    : /Android/.test(ua)
      ? "安卓"
      : /Windows/.test(ua)
        ? "Windows"
        : /Mac OS X|Macintosh/.test(ua)
          ? "Mac"
          : /Linux/.test(ua)
            ? "Linux"
            : ""
  const browser = /MicroMessenger/.test(ua)
    ? "微信"
    : /Edg\//.test(ua)
      ? "Edge"
      : /Firefox\//.test(ua)
        ? "Firefox"
        : /Chrome\//.test(ua)
          ? "Chrome"
          : /Safari\//.test(ua)
            ? "Safari"
            : ""
  return [system, browser].filter(Boolean).join(" · ") || "—"
}

// eslint-disable-next-line react-refresh/only-export-components -- shared with OperationLogPage
export function timeLabel(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return "—"
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function LoginLogPage() {
  const userId = useAuthStore((s) => s.user?.id)
  const { data, isLoading, isError } = useQuery({
    queryKey: ["demo", "login-log", userId],
    queryFn: () => http.get<{ items: LoginRow[] }>("/api/auth/demo/login-log"),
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
              <th className="px-4 py-3 font-medium">登录时间</th>
              <th className="px-4 py-3 font-medium">账号</th>
              <th className="px-4 py-3 font-medium">席位</th>
              <th className="px-4 py-3 font-medium">登录地址</th>
              <th className="px-4 py-3 font-medium">设备</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => (
              <tr key={`${row.at}-${row.login}-${index}`} className="border-hair border-t">
                <td className="px-4 py-3 whitespace-nowrap tabular-nums">{timeLabel(row.at)}</td>
                <td className="px-4 py-3 whitespace-nowrap">{row.login}</td>
                <td className="px-4 py-3 whitespace-nowrap">{seatLabel(row.seat)}</td>
                <td className="text-n700 px-4 py-3 whitespace-nowrap tabular-nums">{row.ip || "—"}</td>
                <td className="text-n700 px-4 py-3 whitespace-nowrap">{deviceLabel(row.user_agent)}</td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr className="border-hair border-t">
                <td colSpan={5} className="text-n600 px-4 py-8 text-center">
                  {isLoading ? "正在加载…" : isError ? "登录日志暂时读取不到，请稍后再试。" : "还没有登录记录。"}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <p className="text-n600 text-xs">显示最近 200 次登录，最新的在最上面。</p>
    </div>
  )
}
