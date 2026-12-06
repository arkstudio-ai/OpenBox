import { useState } from "react"
import { useTranslation } from "react-i18next"
import type { ResellerCoupon, ResellerProfile, ResellerSale } from "@/shared/api/reseller"
import {
  downloadResellerStatement,
  useResellerCommand,
  useResellerPage,
  useResellerSalesChoices,
  useResellerSalesInvitations,
} from "@/shared/api/reseller"
import { formatCredits, formatDateTime } from "@/shared/lib/format"
import { paths } from "@/shared/router/paths"
import { CouponCreator } from "./CouponCreator"
import {
  actionClass,
  CommandError,
  Field,
  inputClass,
  money,
  PageState,
  secondaryClass,
  Table,
} from "./PortalUI"

export function CustomersPanel() {
  const { t } = useTranslation(["reseller", "billing"])
  const [page, setPage] = useState(1)
  const [target, setTarget] = useState<string | null>(null)
  const customers = useResellerPage("customers", page)
  const sales = useResellerSalesChoices()
  const transfer = useResellerCommand()
  const items = customers.data?.items ?? []
  return (
    <>
      <PageState
        busy={customers.isPending}
        error={customers.error}
        count={items.length}
        total={customers.data?.total ?? 0}
        size={customers.data?.page_size ?? 30}
        page={page}
        setPage={setPage}
      >
        <Table
          headers={[
            t("customer"),
            t("plan"),
            t("expires"),
            t("videoBalance"),
            t("gptUsed"),
            t("videoUsage"),
            t("assignedSales"),
            t("actions"),
          ]}
        >
          {items.map((customer) => {
            const current = sales.data?.find((person) => person.id === customer.sales_member_id)
            return (
              <tr key={customer.workspace_id}>
                <th scope="row" className="text-ink min-w-36 text-start font-medium">
                  {customer.workspace_name}
                </th>
                <td>{t(`billing:plans.names.${customer.plan_id}`)}</td>
                <td className="whitespace-nowrap">
                  {customer.ends_at ? formatDateTime(customer.ends_at) : "—"}
                </td>
                <td>{formatCredits(customer.video_balance)}</td>
                <td>{customer.gpt_quota.used_percent}%</td>
                <td>{formatCredits(customer.video_credits_used_30d)}</td>
                <td className="min-w-24">{current?.username ?? t("unassigned")}</td>
                <td className="min-w-32">
                  {target === customer.workspace_id ? (
                    <form
                      className="grid gap-2"
                      onSubmit={(event) => {
                        event.preventDefault()
                        const destination = String(new FormData(event.currentTarget).get("destination"))
                        void transfer
                          .mutateAsync({
                            path: "customers/transfer",
                            body: {
                              workspace_ids: [customer.workspace_id],
                              from_sales_member_id: customer.sales_member_id,
                              to_sales_member_id: destination,
                            },
                          })
                          .then(
                            () => setTarget(null),
                            () => undefined,
                          )
                      }}
                    >
                      <Field label={t("transferTo")}>
                        <select className={inputClass} name="destination" defaultValue="" required>
                          <option value="" disabled>
                            {t("chooseSales")}
                          </option>
                          {sales.data
                            ?.filter(
                              (person) =>
                                person.status === "active" && person.id !== customer.sales_member_id,
                            )
                            .map((person) => (
                              <option key={person.id} value={person.id}>
                                {person.username}
                              </option>
                            ))}
                        </select>
                      </Field>
                      <div className="flex gap-2">
                        <button className={actionClass} type="submit" disabled={transfer.isPending}>
                          {t("confirmTransfer")}
                        </button>
                        <button className={secondaryClass} type="button" onClick={() => setTarget(null)}>
                          {t("cancel")}
                        </button>
                      </div>
                    </form>
                  ) : (
                    <button
                      className={secondaryClass}
                      onClick={() => {
                        transfer.reset()
                        setTarget(customer.workspace_id)
                      }}
                    >
                      {t("transfer")}
                    </button>
                  )}
                </td>
              </tr>
            )
          })}
        </Table>
      </PageState>
      <CommandError error={sales.error ?? transfer.error} />
    </>
  )
}

function EditSales({ person, onClose }: { person: ResellerSale; onClose: () => void }) {
  const { t } = useTranslation("reseller")
  const command = useResellerCommand()
  return (
    <form
      className="grid gap-2"
      onSubmit={(event) => {
        event.preventDefault()
        const fields = new FormData(event.currentTarget)
        void command
          .mutateAsync({
            path: `members/${encodeURIComponent(person.id)}`,
            method: "patch",
            body: {
              max_discount_bps: Math.round(Number(fields.get("discount")) * 100),
              status: fields.get("status"),
            },
          })
          .then(onClose, () => undefined)
      }}
    >
      <Field label={t("discountLimitInput")}>
        <input
          className={inputClass}
          name="discount"
          type="number"
          step="0.01"
          min="0"
          max="100"
          defaultValue={person.max_discount_bps / 100}
          required
        />
      </Field>
      <Field label={t("status")}>
        <select className={inputClass} name="status" defaultValue={person.status}>
          <option value="active">{t("states.active")}</option>
          <option value="disabled">{t("states.disabled")}</option>
        </select>
      </Field>
      <div className="flex gap-2">
        <button type="submit" className={actionClass} disabled={command.isPending}>
          {t("save")}
        </button>
        <button type="button" className={secondaryClass} onClick={onClose}>
          {t("cancel")}
        </button>
      </div>
      <CommandError error={command.error} />
    </form>
  )
}

export function MembersPanel() {
  const { t } = useTranslation("reseller")
  const [page, setPage] = useState(1)
  const [editing, setEditing] = useState<string | null>(null)
  const members = useResellerPage("members", page)
  const invitations = useResellerSalesInvitations()
  const command = useResellerCommand()
  const items = members.data?.items ?? []
  return (
    <>
      <form
        className="border-hair bg-card grid items-end gap-3 rounded-2xl border p-4 sm:grid-cols-[1fr_1fr_auto]"
        onSubmit={(event) => {
          event.preventDefault()
          const form = event.currentTarget
          const fields = new FormData(form)
          void command
            .mutateAsync({
              path: "members",
              body: {
                user: String(fields.get("user")).trim(),
                max_discount_bps: Math.round(Number(fields.get("discount")) * 100),
              },
            })
            .then(
              () => form.reset(),
              () => undefined,
            )
        }}
      >
        <Field label={t("salesAccount")}>
          <input className={inputClass} name="user" maxLength={64} required />
        </Field>
        <Field label={t("discountLimitInput")}>
          <input
            className={inputClass}
            name="discount"
            type="number"
            step="0.01"
            min="0"
            max="100"
            defaultValue="0"
            required
          />
        </Field>
        <button type="submit" className={actionClass} disabled={command.isPending}>
          {t("addSales")}
        </button>
      </form>
      <CommandError error={command.error} />
      <CommandError error={invitations.error} />
      {Boolean(invitations.data?.items.length) && (
        <section className="border-hair bg-card grid gap-3 rounded-2xl border p-4">
          <h3 className="text-sm font-medium">{t("pendingSalesInvitations")}</h3>
          <ul className="grid gap-3">
            {invitations.data?.items.map((invite) => (
              <li key={invite.id} className="border-hair grid items-end gap-3 border-t pt-3 sm:grid-cols-[1fr_2fr_auto]">
                <div className="min-w-0 text-sm">
                  <p className="break-words font-medium">{invite.target}</p>
                  <p className="text-n600">{t("salesInvitationExpires", { date: formatDateTime(invite.expires_at) })}</p>
                </div>
                <Field label={t("salesInvitationLink")}>
                  <input className={inputClass} readOnly onFocus={(event) => event.currentTarget.select()}
                    value={new URL(paths.resellerInvitation(invite.id), window.location.origin).href} />
                </Field>
                <button type="button" className={actionClass} disabled={command.isPending}
                  onClick={() => command.mutate({ path: `invitations/${encodeURIComponent(invite.id)}/revoke`, body: {} })}>
                  {t("revokeSalesInvitation")}
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}
      <PageState
        busy={members.isPending}
        error={members.error}
        count={items.length}
        total={members.data?.total ?? 0}
        size={members.data?.page_size ?? 30}
        page={page}
        setPage={setPage}
      >
        <Table headers={[t("assignedSales"), t("discountLimitInput"), t("status"), t("actions")]}>
          {items.map((person) => (
            <tr key={person.id}>
              <th scope="row" className="text-start font-medium">
                {person.username}
              </th>
              <td>{person.max_discount_bps / 100}%</td>
              <td>{t(`states.${person.status}`)}</td>
              <td>
                {editing === person.id ? (
                  <EditSales person={person} onClose={() => setEditing(null)} />
                ) : (
                  <button type="button" className={secondaryClass} onClick={() => setEditing(person.id)}>
                    {t("edit")}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </Table>
      </PageState>
    </>
  )
}

export function CouponsPanel({ profile }: { profile: ResellerProfile }) {
  const { t } = useTranslation(["reseller", "billing"])
  const [page, setPage] = useState(1)
  const [issued, setIssued] = useState<ResellerCoupon>()
  const coupons = useResellerPage("coupons", page)
  const sales = useResellerSalesChoices()
  const items = coupons.data?.items ?? []
  return (
    <>
      <CouponCreator
        profile={profile}
        sales={sales.data}
        onIssued={(coupon) => {
          setIssued(coupon)
          setPage(1)
        }}
      />
      {issued && (
        <p role="status" className="text-ink text-sm">
          {t("issuedCode", { code: issued.code })}
        </p>
      )}
      <PageState
        busy={coupons.isPending}
        error={coupons.error}
        count={items.length}
        total={coupons.data?.total ?? 0}
        size={coupons.data?.page_size ?? 30}
        page={page}
        setPage={setPage}
      >
        <Table headers={[t("code"), t("couponType"), t("discountPercent"), t("expires"), t("status")]}>
          {items.map((coupon) => (
            <tr key={coupon.id}>
              <th scope="row" className="text-start font-mono font-medium">
                {coupon.code}
              </th>
              <td>{coupon.plan_id ? t(`billing:plans.names.${coupon.plan_id}`) : t(coupon.scope)}</td>
              <td>{coupon.discount_bps / 100}%</td>
              <td>{formatDateTime(coupon.expires_at)}</td>
              <td>{t(`states.${coupon.status}`)}</td>
            </tr>
          ))}
        </Table>
      </PageState>
    </>
  )
}

export function CommissionsPanel() {
  const { t } = useTranslation("reseller")
  const [page, setPage] = useState(1)
  const commissions = useResellerPage("commissions", page)
  const sales = useResellerSalesChoices()
  const items = commissions.data?.items ?? []
  return (
    <PageState
      busy={commissions.isPending}
      error={commissions.error}
      count={items.length}
      total={commissions.data?.total ?? 0}
      size={commissions.data?.page_size ?? 30}
      page={page}
      setPage={setPage}
    >
      <Table headers={[t("order"), t("assignedSales"), t("commission"), t("paidAt"), t("status")]}>
        {items.map((commission) => (
          <tr key={commission.order_id}>
            <th scope="row" className="text-start font-medium">
              {commission.order_id}
            </th>
            <td>{sales.data?.find((person) => person.id === commission.sales_member_id)?.username ?? "—"}</td>
            <td>{money(commission.amount_fen)}</td>
            <td>{formatDateTime(commission.paid_at)}</td>
            <td>{t(`states.${commission.status}`)}</td>
          </tr>
        ))}
      </Table>
    </PageState>
  )
}

export function StatementsPanel() {
  const { t } = useTranslation("reseller")
  const [page, setPage] = useState(1)
  const [sending, setSending] = useState("")
  const [error, setError] = useState<unknown>(null)
  const statements = useResellerPage("statements", page)
  const items = statements.data?.items ?? []
  return (
    <>
      <PageState
        busy={statements.isPending}
        error={statements.error}
        count={items.length}
        total={statements.data?.total ?? 0}
        size={statements.data?.page_size ?? 30}
        page={page}
        setPage={setPage}
      >
        <Table headers={[t("month"), t("statementTotal"), t("invoice"), t("paidAt"), t("actions")]}>
          {items.map((statement) => (
            <tr key={statement.id}>
              <th scope="row" className="text-start font-medium">
                {statement.month}
              </th>
              <td>{money(statement.total_fen)}</td>
              <td>{statement.invoice_number ?? "—"}</td>
              <td>{statement.paid_at ? formatDateTime(statement.paid_at) : "—"}</td>
              <td>
                <button
                  className={secondaryClass}
                  disabled={sending !== ""}
                  onClick={() => {
                    setSending(statement.month)
                    setError(null)
                    void downloadResellerStatement(statement.month)
                      .catch(setError)
                      .finally(() => setSending(""))
                  }}
                >
                  {t("download")}
                </button>
              </td>
            </tr>
          ))}
        </Table>
      </PageState>
      <CommandError error={error} />
    </>
  )
}
