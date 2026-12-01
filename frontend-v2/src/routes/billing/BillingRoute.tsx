// Demo build: the seats page in place of plans, top-ups and orders. The quota
// ledger has no entry on the user side (customer change list, 2026-11-30);
// any /billing/* address lands here.
import { SeatsPage } from "@/shared/demo/SeatsPage"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { useAuthStore } from "@/shared/api/auth-store"

export default function BillingRoute() {
  const workspaceId = useWorkspaceStore((state) => state.currentId)
  const userId = useAuthStore((state) => state.user?.id)
  return (
    <div className="scr @container/billing min-h-0 flex-1 overflow-auto px-4 pt-1.5 pb-7">
      <div className="mx-auto flex w-full max-w-[860px] flex-col gap-5">
        <div key={`${userId}:${workspaceId}`}>
          <SeatsPage />
        </div>
      </div>
    </div>
  )
}
