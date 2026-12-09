import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { RequireAdmin } from "@/app/router/guards"
import { useAuthStore } from "@/shared/api/auth-store"
import { ApiError, http, requestBlob } from "@/shared/api/http"
import i18n from "@/shared/i18n"
import AdminRoute from "./AdminRoute"
import AdminResellersRoute from "./AdminResellersRoute"

vi.mock("@/shared/api/http", async (original) => ({
  ...(await original<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn(), post: vi.fn() },
  requestBlob: vi.fn(),
}))

const root = "/api/admin/resellers"
const reseller = {
  id: "team",
  name: "示例服务商",
  status: "active",
  contract_ends_at: "2030-08-01T00:00:00Z",
  active_customers: 5,
}
const statement = {
  id: "statement",
  month: "2026-11",
  total_fen: 40908,
  invoice_number: null as string | null,
  paid_at: null as string | null,
  payment_reference: null as string | null,
  period_closed: true,
}
const order = {
  order_id: "ORDER-FIXTURE",
  paid_fen: 49900,
  refund_fen: 29940,
  used_ratios: { video: "0.20", gpt: "0.40", days: "0.15" },
  limiting_factor: "gpt",
  status: "quote",
}

function show(tab: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={["/app/admin/resellers/" + tab]}>
          <Routes>
            <Route path="/app" element={<p>工作区首页</p>} />
            <Route
              path="/app/admin"
              element={
                <RequireAdmin>
                  <AdminRoute />
                </RequireAdmin>
              }
            >
              <Route path="resellers/:tab?" element={<AdminResellersRoute />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 30 }
}

function enter(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } })
}

function press(label: string) {
  fireEvent.click(screen.getByRole("button", { name: label }))
}

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  useAuthStore.setState({
    isLoading: false,
    user: { id: "platform-admin", username: "operator", role: "admin" } as NonNullable<
      ReturnType<typeof useAuthStore.getState>["user"]
    >,
  })
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.startsWith(root + "?")) return page([reseller])
    if (path.endsWith("/termination-preview")) return { ...reseller, affected_customers: 7 }
    if (path.startsWith(root + "/team/statements?")) return page([statement])
    if (path.endsWith("/refund-quote")) return order
    throw new Error("Unexpected admin endpoint " + path)
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.resetAllMocks()
})

it("shows the current affected count before allowing termination and handles a stale preview", async () => {
  vi.mocked(http.post).mockRejectedValueOnce(new ApiError(409, "RESELLER_TERMINATION_CHANGED", "Changed"))
  show("contracts")
  expect((await screen.findByRole("link", { name: "服务商管理" })).getAttribute("aria-current")).toBe("page")
  fireEvent.click(await screen.findByRole("button", { name: "清退服务商" }))
  const confirmation = within(await screen.findByRole("dialog"))
  expect(confirmation.getByText(/7 个客户会转为平台直客/)).toBeTruthy()
  expect(http.post).not.toHaveBeenCalled()
  fireEvent.click(confirmation.getByRole("button", { name: "确认" }))
  expect(await screen.findByRole("alert")).toBeTruthy()
  expect(screen.getByText("受影响客户数已变化，请重新核对并确认。")).toBeTruthy()
  expect(http.post).toHaveBeenCalledWith(root + "/team/terminate", { expected_customers: 7 })
})

it("creates contracts and sends platform member and coupon operations for the selected reseller", async () => {
  vi.mocked(http.post)
    .mockResolvedValueOnce(reseller)
    .mockResolvedValueOnce({ id: "member-fixture" })
    .mockResolvedValueOnce({ code: "PLATFORM-5" })
  show("contracts")
  await screen.findByLabelText("已有账户 ID")
  enter("服务商名称", reseller.name)
  enter("结算收款人（选填）", "示例收款人")
  enter("合同开始", "2026-10-01T09:00")
  enter("合同结束", "2030-10-01T09:00")
  press("新建服务商")
  await screen.findByText("已新建 示例服务商")
  expect(http.post).toHaveBeenCalledWith(
    root,
    expect.objectContaining({
      name: reseller.name,
      settlement_info: { payee: "示例收款人" },
    }),
  )
  enter("已有账户 ID", "existing-user")
  enter("让利上限（%）", "12.5")
  press("添加成员")
  await screen.findByText("已添加成员 member-fixture")
  expect(http.post).toHaveBeenCalledWith(root + "/team/members", {
    user_id: "existing-user",
    role: "sales",
    max_discount_bps: 1250,
  })
  enter("自定义券码（选填）", "PLATFORM-5")
  enter("发券销售 ID（选填）", "member-fixture")
  enter("优惠幅度（%）", "5")
  enter("券有效至", "2030-01-01T09:00")
  press("发券")
  await screen.findByText("已发券 PLATFORM-5")
  expect(http.post).toHaveBeenCalledWith(
    root + "/team/coupons",
    expect.objectContaining({
      code: "PLATFORM-5",
      issuer_member_id: "member-fixture",
      scope: "subscription",
      discount_bps: 500,
    }),
  )
})

it("exports, generates and records invoice and payment for the reviewed statement amount", async () => {
  const reviewed = { ...statement }
  vi.mocked(http.get).mockImplementation(async (path) =>
    path.startsWith(root + "/team/statements?") ? page([reviewed]) : page([reseller]),
  )
  vi.mocked(http.post).mockImplementation(async (path) => {
    if (path.endsWith("/invoice")) reviewed.invoice_number = "INVOICE-FIXTURE"
    if (path.endsWith("/payment")) {
      reviewed.payment_reference = "TRANSFER-FIXTURE"
      reviewed.paid_at = "2026-12-01T01:00:00Z"
    }
    return { ...reviewed }
  })
  Object.defineProperty(URL, "createObjectURL", { value: vi.fn(() => "blob:fixture"), configurable: true })
  Object.defineProperty(URL, "revokeObjectURL", { value: vi.fn(), configurable: true })
  const download = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined)
  vi.mocked(requestBlob).mockResolvedValue({ blob: new Blob(["csv"]), filename: "statement.csv" })
  show("statements")
  const statementPath = root + "/team/statements/2026-11"
  const pay = await screen.findByRole<HTMLButtonElement>("button", { name: "登记打款" })
  expect(pay.disabled).toBe(true)
  press("下载 CSV")
  await waitFor(() => expect(download).toHaveBeenCalled())
  expect(requestBlob).toHaveBeenCalledWith(statementPath + "/export")
  enter("账单月份", "2026-11")
  press("生成对账单")
  await waitFor(() => expect(http.post).toHaveBeenCalledWith(statementPath, undefined))
  press("登记发票")
  enter("发票号", "INVOICE-FIXTURE")
  press("确认登记")
  expect(await screen.findByText("INVOICE-FIXTURE")).toBeTruthy()
  expect(http.post).toHaveBeenCalledWith(statementPath + "/invoice", {
    invoice_number: "INVOICE-FIXTURE",
    expected_total_fen: 40908,
  })
  press("登记打款")
  enter("打款或核销凭据", "TRANSFER-FIXTURE")
  press("确认登记")
  expect(await screen.findByText("TRANSFER-FIXTURE")).toBeTruthy()
  expect(http.post).toHaveBeenCalledWith(statementPath + "/payment", {
    payment_reference: "TRANSFER-FIXTURE",
    expected_total_fen: 40908,
  })
})

it("shows the three refund ratios and sends the exact previewed amount after review", async () => {
  vi.mocked(http.post).mockResolvedValueOnce({ ...order, status: "refunded" })
  show("refunds")
  enter("订单号", order.order_id)
  press("计算退款")
  expect(await screen.findByText("预计退款 ¥299.40")).toBeTruthy()
  expect(screen.getByText("视频积分已用").nextElementSibling?.textContent).toBe("20.00%")
  expect(screen.getByText("GPT 额度已用").nextElementSibling?.textContent).toBe("40.00%")
  expect(screen.getByText("已过天数").nextElementSibling?.textContent).toBe("15.00%")
  expect(screen.getByText("采用的最高比例来自「GPT 额度已用」。")).toBeTruthy()
  expect(http.post).not.toHaveBeenCalled()
  press("发起退款")
  const cancelled = within(await screen.findByRole("dialog"))
  expect(cancelled.getByText(/¥299.40/)).toBeTruthy()
  expect(http.post).not.toHaveBeenCalled()
  fireEvent.click(cancelled.getByRole("button", { name: "取消" }))
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
  expect(http.post).not.toHaveBeenCalled()

  press("发起退款")
  fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "确认" }))
  expect(await screen.findByText("退款已完成。")).toBeTruthy()
  expect(http.post).toHaveBeenCalledWith("/api/admin/billing/orders/ORDER-FIXTURE/refund", {
    expected_amount_fen: 29940,
  })
})

it("voids the pending refund request only after the operator confirms", async () => {
  const requestId = "REFUND-FIXTURE"
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/refund-quote")) return { ...order, status: "pending", request_id: requestId }
    throw new Error("Unexpected admin endpoint " + path)
  })
  vi.mocked(http.post).mockResolvedValueOnce({ order_id: order.order_id, request_id: requestId, status: "voided" })
  show("refunds")
  enter("订单号", order.order_id)
  press("计算退款")
  fireEvent.click(await screen.findByRole("button", { name: "作废退款请求" }))
  const confirmation = within(await screen.findByRole("dialog"))
  expect(confirmation.getByText(/支付宝确认尚未退款后才会作废/)).toBeTruthy()
  expect(http.post).not.toHaveBeenCalled()
  fireEvent.click(confirmation.getByRole("button", { name: "确认" }))
  expect(await screen.findByText("退款请求已作废。")).toBeTruthy()
  expect(http.post).toHaveBeenCalledExactlyOnceWith(`/api/admin/billing/orders/${order.order_id}/refund/void`, {
    request_id: requestId,
  })
  expect(screen.queryByRole("button", { name: "作废退款请求" })).toBeNull()
})

it("explains a refused void and shows the order's current refund state", async () => {
  const requestId = "REFUND-FIXTURE"
  let status = "pending"
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/refund-quote")) return { ...order, status, request_id: requestId }
    throw new Error("Unexpected admin endpoint " + path)
  })
  vi.mocked(http.post).mockImplementationOnce(async () => {
    status = "refunded"
    throw new ApiError(409, "REFUND_ALREADY_PAID", "The payment channel has already refunded this request")
  })
  show("refunds")
  enter("订单号", order.order_id)
  press("计算退款")
  fireEvent.click(await screen.findByRole("button", { name: "作废退款请求" }))
  fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "确认" }))
  expect(await screen.findByText("退款已完成。")).toBeTruthy()
  expect(screen.getByRole("alert").textContent).toBe("支付宝已退款，此请求不能作废。")
  expect(screen.queryByRole("button", { name: "作废退款请求" })).toBeNull()
  expect(vi.mocked(http.get).mock.calls.filter(([path]) => path.endsWith("/refund-quote"))).toHaveLength(2)
})

it("has copy in every language for each error the refund routes return", async () => {
  // billing/refunds.py and api/admin_billing.py `_refund_error`.
  const codes = [
    "PAYMENT_ORDER_NOT_FOUND", "PAYMENT_REFUND_UNCONFIRMED", "PAYMENT_UNAVAILABLE", "PAYMENT_QUERY_FAILED",
    "PAYMENT_INVALID_RECEIPT", "PAYMENT_INVALID_SIGNATURE", "REFUND_ALREADY_PAID",
    "REFUND_NOTHING_REMAINING", "REFUND_NOT_PAID", "REFUND_NO_SUBSCRIPTION", "REFUND_PRICE_CHANGED",
    "REFUND_PROVIDER_UNSUPPORTED", "REFUND_REQUEST_CHANGED", "REFUND_SUBSCRIPTION_ENDED",
    "REFUND_TOPUP_UNSUPPORTED", "REFUND_UPGRADE_PENDING", "REFUND_USAGE_PENDING", "REFUND_WINDOW_EXPIRED",
  ]
  for (const language of ["zh-CN", "en-US", "vi-VN"]) {
    await i18n.loadLanguages(language)
    const missing = codes.filter((code) => !i18n.exists(`admin-resellers:errors.${code}`, { lng: language }))
    expect(missing, language).toEqual([])
  }
})

it("blocks direct access for an authenticated non-platform user", async () => {
  const user = useAuthStore.getState().user!
  useAuthStore.setState({ user: { ...user, role: "user" } })
  show("contracts")
  expect(await screen.findByText("工作区首页")).toBeTruthy()
  expect(http.get).not.toHaveBeenCalled()
})
