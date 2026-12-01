import type { LucideIcon } from "lucide-react"
import { useMatch, useNavigate } from "react-router"
import { cn } from "@/shared/lib/cn"

interface NavTileProps {
  icon: LucideIcon
  label: string
  to: string
  /** Route pattern that counts as "here"; defaults to `to`. */
  pattern?: string
  /** One line on what the page holds, shown on hover. */
  hint?: string
  /** Unread count; hidden at zero, capped at 99+. */
  badge?: number
}

/** One centre page in the sidebar: a row with the icon and its name side by
 *  side, always visible, lit up while on that page. (Demo build: the customer
 *  asked for a vertical list instead of the icon grid, 2026-11-30.) */
export function NavTile({ icon: Icon, label, to, pattern, hint, badge = 0 }: NavTileProps) {
  const navigate = useNavigate()
  const active = useMatch(pattern ?? to) !== null
  return (
    <button
      type="button"
      onClick={() => navigate(to)}
      aria-current={active ? "page" : undefined}
      aria-label={label}
      title={hint ? `${label} · ${hint}` : label}
      className={cn(
        "text-n800 hover:bg-hairsoft hover:text-ink relative flex h-9 min-w-0 flex-none items-center gap-2.5",
        "rounded-full px-1.5 text-start text-base [@media(max-height:760px)]:h-8",
        active && "bg-n200 text-ink font-medium",
      )}
    >
      <span className="flex size-7 flex-none items-center justify-center">
        <Icon size={16} strokeWidth={2.1} aria-hidden />
      </span>
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {badge > 0 && (
        <span
          data-testid={`nav-badge-${to}`}
          className="bg-accent text-bg me-1 flex-none rounded-full px-1.5 text-[10px] leading-4 font-semibold"
        >
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </button>
  )
}
