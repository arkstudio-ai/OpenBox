import { useState } from "react"
import { useTranslation } from "react-i18next"
import { useMutation } from "@tanstack/react-query"
import { ConfirmDialog, type FleetConfirm } from "@/features/admin/ConfirmDialog"
import { SectionCard } from "@/features/admin-billing/components/SectionCard"
import { http } from "@/shared/api/http"
import { formatDateTime } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { Link } from "react-router"
import { resellerAdminPath, useAdminResellerCommand, type AdminReseller } from "./api"
import { AdminField, buttonClass, fieldClass, OperatorError, plainButtonClass } from "./OperatorUI"

export function CreateReseller({ onCreated }: { onCreated: (reseller: AdminReseller) => void }) {
  const { t } = useTranslation("admin-resellers")
  const mutation = useAdminResellerCommand<AdminReseller>()
  return (
    <SectionCard title={t("create")}>
      <form
        className="grid gap-3 sm:grid-cols-2"
        onSubmit={(event) => {
          event.preventDefault()
          const form = event.currentTarget
          const fields = new FormData(form)
          const payee = String(fields.get("payee")).trim()
          void mutation
            .mutateAsync({
              path: "/api/admin/resellers",
              body: {
                name: String(fields.get("name")).trim(),
                contract_starts_at: new Date(String(fields.get("starts"))).toISOString(),
                contract_ends_at: new Date(String(fields.get("ends"))).toISOString(),
                settlement_info: payee ? { payee } : {},
              },
            })
            .then(
              (reseller) => {
                form.reset()
                onCreated(reseller)
              },
              () => undefined,
            )
        }}
      >
        <AdminField label={t("name")}>
          <input name="name" className={fieldClass} maxLength={128} required />
        </AdminField>
        <AdminField label={t("payee")}>
          <input name="payee" className={fieldClass} maxLength={128} />
        </AdminField>
        <AdminField label={t("contractStart")}>
          <input name="starts" className={fieldClass} type="datetime-local" required />
        </AdminField>
        <AdminField label={t("contractEnd")}>
          <input name="ends" className={fieldClass} type="datetime-local" required />
        </AdminField>
        <button type="submit" className={buttonClass + " justify-self-start"} disabled={mutation.isPending}>
          {t("create")}
        </button>
      </form>
      {mutation.data && (
        <p role="status" className="text-ink mt-3 text-sm">
          {t("created", { name: mutation.data.name })}
        </p>
      )}
      <OperatorError error={mutation.error} />
    </SectionCard>
  )
}

function MemberForm({ resellerId }: { resellerId: string }) {
  const { t } = useTranslation("admin-resellers")
  const command = useAdminResellerCommand<{ id: string; username: string }>()
  return (
    <SectionCard title={t("addMember")}>
      <form
        className="grid gap-3"
        onSubmit={(event) => {
          event.preventDefault()
          const data = new FormData(event.currentTarget)
          command.mutate({
            path: `${resellerAdminPath(resellerId)}/members`,
            body: {
              user: String(data.get("user")).trim(),
              role: data.get("role"),
              max_discount_bps: Math.round(Number(data.get("discount")) * 100),
            },
          })
        }}
      >
        <AdminField label={t("accountId")}>
          <input className={fieldClass} name="user" maxLength={64} required />
        </AdminField>
        <div className="flex flex-wrap gap-3">
          <AdminField label={t("role")}>
            <select className={fieldClass} name="role" defaultValue="sales">
              <option value="sales">{t("sales")}</option>
              <option value="admin">{t("manager")}</option>
            </select>
          </AdminField>
          <AdminField label={t("discountLimit")}>
            <input
              className={fieldClass}
              name="discount"
              type="number"
              step="0.01"
              min="0"
              max="100"
              defaultValue="0"
              required
            />
          </AdminField>
        </div>
        <div className="flex items-center gap-3">
          <button type="submit" className={buttonClass} disabled={command.isPending}>
            {t("addMember")}
          </button>
          <Link className="text-n600 text-sm underline" to={paths.adminAccounts}>
            {t("findAccount")}
          </Link>
        </div>
        {command.data && (
          <p role="status" className="text-sm break-all">
            {t("memberAdded", { name: command.data.username, id: command.data.id })}
          </p>
        )}
        <OperatorError error={command.error} />
      </form>
    </SectionCard>
  )
}

function CouponForm({ resellerId }: { resellerId: string }) {
  const { t } = useTranslation(["admin-resellers", "billing"])
  const [scope, setScope] = useState("subscription")
  const command = useAdminResellerCommand<{ code: string }>()
  return (
    <SectionCard title={t("issueCoupon")}>
      <form
        className="grid grid-cols-2 gap-3"
        onSubmit={(event) => {
          event.preventDefault()
          const data = new FormData(event.currentTarget)
          const code = String(data.get("code")).trim()
          const issuer = String(data.get("issuer")).trim()
          command.mutate({
            path: `${resellerAdminPath(resellerId)}/coupons`,
            body: {
              scope,
              plan_id: scope === "subscription" ? data.get("plan") || null : null,
              discount_bps: Math.round(Number(data.get("discount")) * 100),
              expires_at: new Date(String(data.get("expires"))).toISOString(),
              ...(code && { code }),
              ...(issuer && { issuer_member_id: issuer }),
            },
          })
        }}
      >
        <AdminField label={t("couponScope")}>
          <select className={fieldClass} value={scope} onChange={(event) => setScope(event.target.value)}>
            <option value="subscription">{t("subscription")}</option>
            <option value="topup">{t("topup")}</option>
          </select>
        </AdminField>
        {scope === "subscription" && (
          <AdminField label={t("plan")}>
            <select className={fieldClass} name="plan">
              <option value="">{t("allPlans")}</option>
              <option value="pro">{t("billing:plans.names.pro")}</option>
              <option value="max">{t("billing:plans.names.max")}</option>
            </select>
          </AdminField>
        )}
        <AdminField label={t("couponCode")}>
          <input className={fieldClass} name="code" pattern={"[A-Za-z0-9_\\-]{1,64}"} maxLength={64} />
        </AdminField>
        <AdminField label={t("issuer")}>
          <input className={fieldClass} name="issuer" maxLength={64} />
        </AdminField>
        <AdminField label={t("discount")}>
          <input
            className={fieldClass}
            name="discount"
            type="number"
            step="0.01"
            min="0.01"
            max="99.99"
            required
          />
        </AdminField>
        <AdminField label={t("couponExpires")}>
          <input className={fieldClass} name="expires" type="datetime-local" required />
        </AdminField>
        <div className="col-span-2 grid gap-2">
          <button type="submit" className={buttonClass + " justify-self-start"} disabled={command.isPending}>
            {t("issueCoupon")}
          </button>
          {command.data && (
            <p role="status" className="text-sm">
              {t("couponIssued", { code: command.data.code })}
            </p>
          )}
          <OperatorError error={command.error} />
        </div>
      </form>
    </SectionCard>
  )
}

export function ResellerContract({ reseller }: { reseller: AdminReseller }) {
  const { t } = useTranslation("admin-resellers")
  const [confirm, setConfirm] = useState<FleetConfirm | null>(null)
  const actions = useAdminResellerCommand()
  const preview = useMutation({
    mutationFn: () =>
      http.get<{ name: string; affected_customers: number }>(
        `${resellerAdminPath(reseller.id)}/termination-preview`,
      ),
  })
  return (
    <div className="grid gap-4">
      <SectionCard title={reseller.name}>
        <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
          <div className="flex flex-wrap items-baseline gap-3">
            <span>{t(`states.${reseller.status}`)}</span>
            <span className="text-n600">
              {t("contractThrough", { date: formatDateTime(reseller.contract_ends_at) })}
            </span>
            <span className="text-n600">{t("customerCount", { count: reseller.active_customers })}</span>
          </div>
          {reseller.status !== "terminated" && (
            <button
              className={plainButtonClass + " text-danger"}
              disabled={preview.isPending || actions.isPending}
              onClick={() => {
                actions.reset()
                void preview.mutateAsync().then(
                  (result) =>
                    setConfirm({
                      body: t("terminatePrompt", { name: result.name, count: result.affected_customers }),
                      danger: true,
                      run: () =>
                        actions.mutate({
                          path: `${resellerAdminPath(reseller.id)}/terminate`,
                          body: { expected_customers: result.affected_customers },
                        }),
                    }),
                  () => undefined,
                )
              }}
            >
              {t("terminate")}
            </button>
          )}
        </div>
        {actions.isSuccess && (
          <p role="status" className="mt-3 text-sm">
            {t("terminated")}
          </p>
        )}
        <OperatorError error={preview.error ?? actions.error} />
      </SectionCard>
      {reseller.status !== "terminated" && (
        <div className="grid min-w-0 gap-4 lg:grid-cols-2">
          <MemberForm resellerId={reseller.id} />
          <CouponForm resellerId={reseller.id} />
        </div>
      )}
      <ConfirmDialog pending={confirm} onClose={() => setConfirm(null)} />
    </div>
  )
}
