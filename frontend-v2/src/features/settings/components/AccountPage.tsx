import { LegalFooter } from "@/shared/legal/LegalLinks"
import { useTranslation } from "react-i18next"
import { useAuthStore } from "@/shared/api/auth-store"
import { RowList, Row, ValueRow } from "./SettingsRow"
import { seatLabel } from "@/shared/demo/EnterpriseStrip"

function Value({ children }: { children: string }) {
  return <span className="text-n700 flex-none text-sm">{children}</span>
}

export function AccountPage() {
  const { t } = useTranslation("settings")
  const user = useAuthStore((s) => s.user)
  if (!user) return null
  return (
    <div className="space-y-6">
      <RowList>
        <Row label={t("account.username")} right={<Value>{user.demo?.login ?? user.username}</Value>} />
        <Row label={t("account.email")} right={<Value>{user.email || t("account.emailNone")}</Value>} />
        <Row label={t("account.role")} right={<Value>{user.role === "admin" ? "管理员" : seatLabel(user.demo?.seat)}</Value>} />
        {/* Demo build: every seat is its own account as far as the page shows. */}
        <ValueRow label={t("account.userId")} value={user.demo?.login ?? user.id} mono />
      </RowList>
      <LegalFooter />
    </div>
  )
}
