/* eslint-disable i18next/no-literal-string -- demo build: Simplified Chinese only */
// Demo build: who is signed in, shown beside the page title. The enterprise
// facts come with the account (backend auth/demo_seats.py). The quota is
// deliberately not shown (customer change list, 2026-11-30).
import { useAuthStore } from "@/shared/api/auth-store"

const ORDINALS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]

export function seatLabel(seat: number | undefined): string {
  const n = seat ?? 1
  const name = `第${ORDINALS[n - 1] ?? n}席位`
  return n === 1 ? `${name}（主账号）` : `${name}（子账号）`
}

/** 2027-12-01 → 2027年12月1日 */
export function expiryLabel(date: string | undefined): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(date ?? "")
  return m ? `${m[1]}年${Number(m[2])}月${Number(m[3])}日` : "—"
}

function Field({ label, value, strong }: { label: string; value: string; strong?: boolean }) {
  return (
    <span className="flex min-w-0 flex-none items-baseline gap-1.5">
      <span className="text-n600">{label}</span>
      <span className={strong ? "text-ink truncate font-medium" : "text-n800 truncate"}>{value}</span>
    </span>
  )
}

export function EnterpriseStrip() {
  const demo = useAuthStore((s) => s.user?.demo)
  if (!demo) return null
  return (
    <div
      className="hidden min-w-0 items-center gap-x-4 overflow-hidden text-xs leading-4 sm:flex"
      aria-label="企业账户信息"
    >
      <Field label="编号" value={demo.login ?? demo.enterprise_no} strong />
      <span className="flex min-w-0 flex-initial items-baseline gap-1.5">
        <span className="text-n600 flex-none">商家</span>
        <span className="text-ink truncate font-medium" title={demo.merchant_name}>
          {demo.merchant_name}
        </span>
      </span>
      <Field label="使用者" value={seatLabel(demo.seat)} />
      <Field label="截止日期" value={expiryLabel(demo.seat_expires_at)} />
    </div>
  )
}
