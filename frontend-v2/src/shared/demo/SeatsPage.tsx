/* eslint-disable i18next/no-literal-string -- demo build: Simplified Chinese only */
// Demo build: what replaces the purchase page. Seats are opened by the
// operator, never bought here, so this page only reports.
import { Link } from "react-router"
import { CalendarClock, Gauge, UserRound, UsersRound } from "lucide-react"
import { useAuthStore } from "@/shared/api/auth-store"
import { useCreditBalance } from "@/shared/api/billing"
import { formatCredits } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { cn } from "@/shared/lib/cn"
import { expiryLabel, seatLabel } from "./EnterpriseStrip"

function Stat({ icon: Icon, label, value, note }: {
  icon: typeof Gauge
  label: string
  value: string
  note?: string
}) {
  return (
    <div className="border-hair bg-card flex min-w-0 flex-col gap-2 rounded-xl border p-5">
      <span className="text-n600 flex items-center gap-1.5 text-sm">
        <Icon className="size-4" />
        {label}
      </span>
      <span className="truncate text-2xl font-medium tabular-nums">{value}</span>
      {note && <span className="text-n600 text-xs">{note}</span>}
    </div>
  )
}

export function SeatsPage() {
  const user = useAuthStore((s) => s.user)
  const balance = useCreditBalance()
  const demo = user?.demo
  const total = demo?.seats_total ?? 5
  const current = demo?.seat ?? 1
  const base = user?.username ?? ""

  return (
    <div className="flex min-w-0 flex-col gap-5">
      {demo && (
        <section className="border-hair bg-card flex flex-col gap-1.5 rounded-xl border p-5" aria-label="企业账户">
          <span className="text-n600 text-xs">企业账户</span>
          <span className="text-xl font-medium">{demo.merchant_name}</span>
          <span className="text-n700 text-sm">企业账户 {demo.enterprise_no}</span>
        </section>
      )}

      <div className="grid min-w-0 grid-cols-1 gap-3 @min-[560px]/billing:grid-cols-3">
        <Stat icon={UsersRound} label="席位" value={`${total} 个`} note="一个主账号，四个子账号" />
        <Stat
          icon={CalendarClock}
          label="有效期"
          value="一年"
          note={`截止日期 ${expiryLabel(demo?.seat_expires_at)}`}
        />
        <Stat
          icon={Gauge}
          label="剩余额度"
          value={balance.isError ? "—" : formatCredits(balance.data?.balance)}
          note="企业额度，按实际使用扣减"
        />
      </div>

      <section className="flex min-w-0 flex-col gap-3" aria-label="席位列表">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-md font-medium">席位列表</h2>
          <Link to={paths.billing("usage")} className="text-a700 text-sm hover:underline">
            查看额度明细
          </Link>
        </div>
        <ul className="border-hair bg-card min-w-0 rounded-xl border">
          {Array.from({ length: total }, (_, i) => i + 1).map((seat) => (
            <li
              key={seat}
              className="border-hair flex items-center gap-3 border-t px-4 py-3.5 first:border-t-0"
            >
              <span
                className={cn(
                  "flex size-8 flex-none items-center justify-center rounded-full",
                  seat === current ? "bg-ink text-bg" : "bg-n200 text-n700",
                )}
              >
                <UserRound className="size-4" />
              </span>
              <span className="flex min-w-0 flex-1 flex-col leading-snug">
                <span className="text-sm font-medium">{seatLabel(seat)}</span>
                <span className="text-n600 truncate text-xs">编号 {`${base}-${seat}`}</span>
              </span>
              <span className="text-n700 flex-none text-xs">
                {seat === current ? "当前使用" : "已开通"}
              </span>
            </li>
          ))}
        </ul>
        <p className="text-n600 text-xs">
          席位与额度由管理员统一开通。如需增加席位、延长有效期或补充额度，请联系管理员。
        </p>
      </section>
    </div>
  )
}
