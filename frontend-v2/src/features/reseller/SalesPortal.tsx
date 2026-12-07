import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router"
import { useResellerPage, type ResellerCoupon, type ResellerProfile } from "@/shared/api/reseller"
import { formatDateTime } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { CouponCreator } from "./CouponCreator"
import { actionClass, inputClass, PageState, secondaryClass } from "./PortalUI"

const expiryTime = (date: string | null) => (date ? Date.parse(date) : Number.POSITIVE_INFINITY)
const sevenDays = 7 * 86_400_000

function CheckoutLink({ coupon }: { coupon: ResellerCoupon }) {
  const { t } = useTranslation("reseller")
  const [path, setPath] = useState("")
  const [copyState, setCopyState] = useState<"copied" | "manual">()
  const url = path ? new URL(path, window.location.origin).href : ""

  return (
    <section className="border-hair bg-card grid min-w-0 gap-3 rounded-2xl border p-4">
      <p role="status" className="font-medium break-all">
        {t("issuedCode", { code: coupon.code })}
      </p>
      {path ? (
        <>
          <label className="text-n700 grid min-w-0 gap-1 text-sm">
            {t("paymentLink")}
            <input
              className={inputClass + " w-full"}
              value={url}
              readOnly
              onFocus={(event) => event.target.select()}
            />
          </label>
          <div className="flex flex-wrap gap-2">
            <Link className={actionClass} to={path}>
              {t("openPayment")}
            </Link>
            <button
              className={secondaryClass}
              onClick={() => {
                if (!navigator.clipboard) {
                  setCopyState("manual")
                  return
                }
                void navigator.clipboard.writeText(url).then(
                  () => setCopyState("copied"),
                  () => setCopyState("manual"),
                )
              }}
            >
              {t("copyPayment")}
            </button>
          </div>
          {copyState && (
            <p role="status" className="text-n700 text-sm">
              {t(copyState)}
            </p>
          )}
        </>
      ) : (
        <button
          className={actionClass + " justify-self-start"}
          onClick={() => {
            const checkout = new URL(coupon.checkout_path, window.location.origin)
            if (
              checkout.origin === window.location.origin &&
              checkout.pathname === paths.billing("purchase")
            ) {
              setPath(checkout.pathname + checkout.search)
            }
          }}
        >
          {t("generatePayment")}
        </button>
      )}
    </section>
  )
}

export function SalesPortal({ profile }: { profile: ResellerProfile }) {
  const { t } = useTranslation(["reseller", "billing"])
  const [coupon, setCoupon] = useState<ResellerCoupon>()
  const [page, setPage] = useState(1)
  const customers = useResellerPage("customers", page)
  const items = [...(customers.data?.items ?? [])].sort(
    (a, b) => expiryTime(a.ends_at) - expiryTime(b.ends_at),
  )

  return (
    <main className="scr min-h-0 flex-1 overflow-auto">
      <div className="mx-auto grid max-w-3xl gap-5 px-4 py-5">
        <header>
          <h1 className="text-ink text-xl font-semibold">{t("salesTitle")}</h1>
          <p className="text-n600 mt-1 text-sm">{profile.reseller_name}</p>
        </header>
        <section className="grid min-w-0 gap-3" aria-label={t("issueCoupon")}>
          <CouponCreator profile={profile} onIssued={setCoupon} />
          {coupon && <CheckoutLink key={coupon.id} coupon={coupon} />}
        </section>
        <section className="grid min-w-0 gap-3" aria-label={t("tabs.customers")}>
          <h2 className="text-ink text-base font-semibold">{t("tabs.customers")}</h2>
          <PageState
            busy={customers.isPending}
            error={customers.error}
            count={items.length}
            total={customers.data?.total ?? 0}
            size={customers.data?.page_size ?? 30}
            page={page}
            setPage={setPage}
          >
            <ul className="grid gap-2">
              {items.map((customer) => {
                const remaining = expiryTime(customer.ends_at) - Date.now()
                return (
                  <li
                    key={customer.workspace_id}
                    className="border-hair bg-card grid min-w-0 gap-1.5 rounded-2xl border p-4"
                  >
                    <div className="flex flex-wrap justify-between gap-x-2 gap-y-1">
                      <span className="text-ink font-medium break-words">{customer.workspace_name}</span>
                      {remaining >= 0 && remaining <= sevenDays && (
                        <span className="text-danger text-xs">{t("expiringSoon")}</span>
                      )}
                    </div>
                    <div className="text-n600 flex flex-wrap items-baseline gap-x-2 gap-y-1 text-sm">
                      <span>{t(`billing:plans.names.${customer.plan_id}`)}</span>
                      {customer.ends_at && (
                        <span>{t("customerExpiry", { date: formatDateTime(customer.ends_at) })}</span>
                      )}
                    </div>
                  </li>
                )
              })}
            </ul>
          </PageState>
        </section>
      </div>
    </main>
  )
}
