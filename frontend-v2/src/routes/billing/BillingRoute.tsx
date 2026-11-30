/* eslint-disable i18next/no-literal-string -- demo build: Simplified Chinese only */
// Demo build: seats and quota in place of plans, top-ups and orders.
import { Link, useParams } from "react-router"
import { UsagePage } from "@/features/billing"
import { SeatsPage } from "@/shared/demo/SeatsPage"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { useAuthStore } from "@/shared/api/auth-store"
import { paths } from "@/shared/router/paths"
import { cn } from "@/shared/lib/cn"

const TABS = [
  { id: "seats", label: "席位" },
  { id: "usage", label: "额度明细" },
] as const

export default function BillingRoute() {
  const { tab } = useParams()
  const active = tab === "usage" ? "usage" : "seats"
  const workspaceId = useWorkspaceStore((state) => state.currentId)
  const userId = useAuthStore((state) => state.user?.id)
  return (
    <div className="scr @container/billing min-h-0 flex-1 overflow-auto px-4 pt-1.5 pb-7">
      <div className="mx-auto flex w-full max-w-[860px] flex-col gap-5">
        <nav className="flex flex-wrap gap-1" aria-label="席位与额度">
          {TABS.map(({ id, label }) => (
            <Link
              key={id}
              to={paths.billing(id)}
              aria-current={active === id ? "page" : undefined}
              className={cn(
                "rounded-full px-4 py-2 text-sm",
                active === id ? "bg-n300 text-ink font-medium" : "text-n700 hover:bg-n200",
              )}
            >
              {label}
            </Link>
          ))}
        </nav>
        <div key={`${userId}:${workspaceId}:${active}`}>
          {active === "usage" ? <UsagePage /> : <SeatsPage />}
        </div>
      </div>
    </div>
  )
}
