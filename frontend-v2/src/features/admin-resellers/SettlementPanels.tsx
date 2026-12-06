import { useState } from "react"
import { useTranslation } from "react-i18next"
import { SectionCard } from "@/features/admin-billing/components/SectionCard"
import { formatDateTime } from "@/shared/lib/format"
import {
  exportAdminStatement,
  resellerAdminPath,
  useAdminResellerCommand,
  useAdminResellerData,
  type AdminStatement,
} from "./api"
import {
  AdminField,
  AdminPageControls,
  buttonClass,
  DataState,
  fieldClass,
  OperatorError,
  OperatorTable,
  plainButtonClass,
  yuan,
} from "./OperatorUI"

export function CommissionList({ resellerId }: { resellerId: string }) {
  const { t } = useTranslation("admin-resellers")
  const [page, setPage] = useState(1)
  const query = useAdminResellerData(resellerId, "commissions", page)
  const items = query.data?.items ?? []
  return (
    <div className="grid gap-3">
      <DataState busy={query.isPending} error={query.error} count={items.length}>
        <OperatorTable cols={[t("orderId"), t("salesId"), t("commission"), t("settleAfter"), t("status")]}>
          {items.map((row) => (
            <tr key={row.order_id}>
              <th scope="row" className="text-start font-medium tabular-nums">
                {row.order_id}
              </th>
              <td>{row.sales_member_id ?? "—"}</td>
              <td>{yuan(row.amount_fen)}</td>
              <td>{formatDateTime(row.available_at)}</td>
              <td>{t(`states.${row.status}`)}</td>
            </tr>
          ))}
        </OperatorTable>
      </DataState>
      <AdminPageControls
        page={page}
        size={query.data?.page_size ?? 50}
        total={query.data?.total ?? 0}
        onPage={setPage}
      />
    </div>
  )
}

function previousBeijingMonth() {
  const parts = new Intl.DateTimeFormat("en", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
  }).formatToParts(new Date())
  const year = Number(parts.find((part) => part.type === "year")?.value)
  const month = Number(parts.find((part) => part.type === "month")?.value)
  return new Date(Date.UTC(year, month - 2, 1)).toISOString().slice(0, 7)
}

function StatementRecord({
  id,
  statement,
  operation,
  onDone,
}: {
  id: string
  statement: AdminStatement
  operation: "invoice" | "payment"
  onDone: () => void
}) {
  const { t } = useTranslation("admin-resellers")
  const command = useAdminResellerCommand()
  const invoice = operation === "invoice"
  return (
    <SectionCard title={t(invoice ? "recordInvoice" : "recordPayment")}>
      <form
        className="grid gap-3"
        onSubmit={(event) => {
          event.preventDefault()
          const reference = String(new FormData(event.currentTarget).get("reference")).trim()
          void command
            .mutateAsync({
              path: `${resellerAdminPath(id)}/statements/${statement.month}/${operation}`,
              body: {
                expected_total_fen: statement.total_fen,
                [invoice ? "invoice_number" : "payment_reference"]: reference,
              },
            })
            .then(onDone, () => undefined)
        }}
      >
        <div className="text-n700 text-sm">
          {statement.month} · {yuan(statement.total_fen)}
        </div>
        <AdminField label={t(invoice ? "invoiceNumber" : "paymentReference")}>
          <input name="reference" className={fieldClass} maxLength={128} required />
        </AdminField>
        <div className="flex gap-2">
          <button type="submit" className={buttonClass} disabled={command.isPending}>
            {t("record")}
          </button>
          <button type="button" className={plainButtonClass} onClick={onDone}>
            {t("cancel")}
          </button>
        </div>
        <OperatorError error={command.error} />
      </form>
    </SectionCard>
  )
}

export function StatementList({ resellerId }: { resellerId: string }) {
  const { t } = useTranslation("admin-resellers")
  const [page, setPage] = useState(1)
  const [record, setRecord] = useState<{ statement: AdminStatement; operation: "invoice" | "payment" }>()
  const [error, setError] = useState<unknown>(null)
  const query = useAdminResellerData(resellerId, "statements", page)
  const generate = useAdminResellerCommand()
  const items = query.data?.items ?? []
  return (
    <div className="grid gap-4">
      <SectionCard title={t("prepareStatement")}>
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(event) => {
            event.preventDefault()
            const month = String(new FormData(event.currentTarget).get("month"))
            generate.mutate(
              { path: `${resellerAdminPath(resellerId)}/statements/${encodeURIComponent(month)}` },
              {
                onSuccess: () => {
                  setPage(1)
                  setRecord(undefined)
                },
              },
            )
          }}
        >
          <AdminField label={t("month")}>
            <input
              className={fieldClass}
              name="month"
              type="month"
              required
              defaultValue={previousBeijingMonth()}
            />
          </AdminField>
          <button type="submit" className={buttonClass} disabled={generate.isPending}>
            {t("generate")}
          </button>
        </form>
        <OperatorError error={generate.error} />
      </SectionCard>
      <DataState busy={query.isPending} error={query.error} count={items.length}>
        <OperatorTable
          cols={[t("month"), t("total"), t("invoiceNumber"), t("paymentReference"), t("actions")]}
        >
          {items.map((statement) => (
            <tr key={statement.id}>
              <th scope="row" className="text-start font-medium whitespace-nowrap">
                {statement.month}
              </th>
              <td>{yuan(statement.total_fen)}</td>
              <td>{statement.invoice_number ?? "—"}</td>
              <td>{statement.payment_reference ?? "—"}</td>
              <td>
                <div className="flex flex-wrap gap-1.5">
                  <button
                    className={plainButtonClass}
                    onClick={() => {
                      setError(null)
                      void exportAdminStatement(resellerId, statement.month).catch(setError)
                    }}
                  >
                    {t("download")}
                  </button>
                  {!statement.paid_at && (
                    <>
                      <button
                        className={plainButtonClass}
                        onClick={() => setRecord({ statement, operation: "invoice" })}
                      >
                        {t("recordInvoice")}
                      </button>
                      <button
                        className={plainButtonClass}
                        disabled={
                          !statement.period_closed || (statement.total_fen > 0 && !statement.invoice_number)
                        }
                        onClick={() => setRecord({ statement, operation: "payment" })}
                      >
                        {t("recordPayment")}
                      </button>
                    </>
                  )}
                </div>
              </td>
            </tr>
          ))}
        </OperatorTable>
      </DataState>
      <AdminPageControls
        page={page}
        size={query.data?.page_size ?? 24}
        total={query.data?.total ?? 0}
        onPage={setPage}
      />
      {record && (
        <StatementRecord
          key={`${record.statement.month}:${record.operation}`}
          id={resellerId}
          statement={record.statement}
          operation={record.operation}
          onDone={() => setRecord(undefined)}
        />
      )}
      <OperatorError error={error} />
    </div>
  )
}
