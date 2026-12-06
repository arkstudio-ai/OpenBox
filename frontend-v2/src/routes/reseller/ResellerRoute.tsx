import { useTranslation } from "react-i18next"
import { Navigate, NavLink, useParams } from "react-router"
import { useResellerProfile } from "@/shared/api/reseller"
import { cn } from "@/shared/lib/cn"
import { paths } from "@/shared/router/paths"
import { Spinner } from "@/shared/ui/Spinner"
import {
  CommissionsPanel,
  CouponsPanel,
  CustomersPanel,
  MembersPanel,
  StatementsPanel,
} from "@/features/reseller/AdminPanels"
import { SalesPortal } from "@/features/reseller/SalesPortal"

const sections = ["customers", "members", "coupons", "commissions", "statements"] as const

export default function ResellerRoute() {
  const { t } = useTranslation("reseller")
  const { tab } = useParams()
  const profile = useResellerProfile()
  const active = sections.find((item) => item === tab) ?? "customers"
  const reseller = profile.data
  if (profile.isPending) return <Spinner className="m-auto size-6" />
  if (reseller?.role === "sales") {
    return tab === "sales" ? (
      <SalesPortal profile={reseller} />
    ) : (
      <Navigate to={paths.reseller("sales")} replace />
    )
  }
  if (!reseller || reseller.role !== "admin")
    return (
      <div className="p-6">
        <p role="alert" className="text-n700 text-sm">
          {t(profile.isError ? "failed" : "accessDenied")}
        </p>
      </div>
    )
  return (
    <main className="scr min-h-0 flex-1 overflow-auto">
      <div className="mx-auto grid w-full max-w-6xl gap-5 px-4 py-5 sm:px-6 sm:py-8">
        <header>
          <h1 className="text-ink text-2xl font-semibold">{reseller.reseller_name}</h1>
          <p className="text-n600 mt-1 text-sm">{t("title")}</p>
        </header>
        <nav className="border-hair flex flex-wrap gap-2 border-b pb-3" aria-label={t("title")}>
          {sections.map((item) => (
            <NavLink
              to={paths.reseller(item)}
              key={item}
              aria-current={active === item ? "page" : undefined}
              className={cn(
                "rounded-full px-4 py-2 text-sm",
                active === item ? "bg-n200 text-ink" : "text-n700 hover:bg-n100",
              )}
            >
              {t(`tabs.${item}`)}
            </NavLink>
          ))}
        </nav>
        <section
          className="grid min-w-0 gap-4"
          key={`${reseller.member_id}:${active}`}
          aria-label={t(`tabs.${active}`)}
        >
          {active === "customers" && <CustomersPanel />}
          {active === "members" && <MembersPanel />}
          {active === "coupons" && <CouponsPanel profile={reseller} />}
          {active === "commissions" && <CommissionsPanel />}
          {active === "statements" && <StatementsPanel />}
        </section>
      </div>
    </main>
  )
}
