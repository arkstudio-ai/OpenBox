import { useState } from "react"
import { NavLink, useParams } from "react-router"
import { useTranslation } from "react-i18next"
import { paths } from "@/shared/router/paths"
import { cn } from "@/shared/lib/cn"
import { CreateReseller, ResellerContract } from "@/features/admin-resellers/ContractsPanel"
import { CommissionList, StatementList } from "@/features/admin-resellers/SettlementPanels"
import { RefundPanel } from "@/features/admin-resellers/RefundPanel"
import { useAdminResellers } from "@/features/admin-resellers/api"
import {
  AdminField,
  AdminPageControls,
  fieldClass,
  OperatorError,
} from "@/features/admin-resellers/OperatorUI"

const tabs = ["contracts", "commissions", "statements", "refunds"] as const

export default function AdminResellersRoute() {
  const { t } = useTranslation("admin-resellers")
  const { tab } = useParams()
  const active = tabs.find((item) => item === tab) ?? "contracts"
  const [query, setQuery] = useState("")
  const [page, setPage] = useState(1)
  const [selectedId, setSelectedId] = useState("")
  const resellers = useAdminResellers(page, query)
  const items = resellers.data?.items ?? []
  const selected = items.find((row) => row.id === selectedId) ?? items[0]

  return (
    <div className="grid min-w-0 gap-4">
      <nav className="border-hair flex flex-wrap gap-1 border-b pb-2" aria-label={t("navigation")}>
        {tabs.map((item) => (
          <NavLink
            key={item}
            to={paths.adminResellers(item)}
            className={cn(
              "rounded-full px-3 py-2 text-sm",
              active === item ? "bg-n200 text-ink" : "text-n700 hover:bg-n100",
            )}
          >
            {t(`tabs.${item}`)}
          </NavLink>
        ))}
      </nav>
      {active === "contracts" && (
        <CreateReseller
          onCreated={(row) => {
            setPage(1)
            setQuery("")
            setSelectedId(row.id)
          }}
        />
      )}
      {active === "refunds" ? (
        <RefundPanel />
      ) : (
        <>
          <div className="grid gap-3 sm:grid-cols-2">
            <AdminField label={t("search")}>
              <input
                className={fieldClass}
                value={query}
                maxLength={128}
                onChange={(event) => {
                  setQuery(event.target.value)
                  setPage(1)
                }}
              />
            </AdminField>
            <AdminField label={t("chooseReseller")}>
              <select
                className={fieldClass}
                value={selected?.id ?? ""}
                disabled={!items.length}
                onChange={(event) => setSelectedId(event.target.value)}
              >
                {!items.length && <option value="">{t(resellers.isPending ? "loading" : "empty")}</option>}
                {items.map((row) => (
                  <option key={row.id} value={row.id}>
                    {row.name}
                  </option>
                ))}
              </select>
            </AdminField>
          </div>
          <OperatorError error={resellers.error} />
          <AdminPageControls
            page={page}
            size={resellers.data?.page_size ?? 30}
            total={resellers.data?.total ?? 0}
            onPage={(value) => {
              setSelectedId("")
              setPage(value)
            }}
          />
          {selected && (
            <div key={`${selected.id}:${active}`}>
              {active === "contracts" && <ResellerContract reseller={selected} />}
              {active === "commissions" && <CommissionList resellerId={selected.id} />}
              {active === "statements" && <StatementList resellerId={selected.id} />}
            </div>
          )}
        </>
      )}
    </div>
  )
}
