import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import ResellerRoute from "./ResellerRoute"
import { UserRow } from "@/features/workspace/components/UserRow"
import { useAuthStore } from "@/shared/api/auth-store"
import { ApiError, http, requestBlob } from "@/shared/api/http"
import i18n from "@/shared/i18n"
import QRCode from "qrcode"

vi.mock("qrcode", () => ({ default: { toCanvas: vi.fn().mockResolvedValue(undefined) } }))
vi.mock("@/shared/api/http", async (original) => ({
  ...(await original<typeof import("@/shared/api/http")>()),
  requestBlob: vi.fn(),
  http: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}))

function show(location: string, menu = false) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[location]}>
          {menu && <UserRow sessionCount={0} />}
          <Routes>
            <Route path="/app/reseller/:tab?" element={<ResellerRoute />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

const profile = {
  member_id: "manager",
  reseller_id: "team",
  reseller_name: "示例服务商",
  role: "admin",
  max_discount_bps: 1000,
  contract_ends_at: "2030-08-01T00:00:00Z",
}
const client = {
  workspace_id: "workspace",
  workspace_name: "示例工作区",
  plan_id: "pro",
  sales_member_id: "old",
  ends_at: "2026-12-22T06:00:00Z",
  video_balance: "40000",
  video_credits_used_30d: "1200",
  gpt_quota: { used_percent: 18, reset_at: null },
}
const members = [
  { id: "old", username: "销售甲", status: "active", max_discount_bps: 600 },
  { id: "new", username: "销售乙", status: "active", max_discount_bps: 800 },
]
const invitation = {
  id: "invite-fixture",
  target: "new.sales",
  max_discount_bps: 1025,
  expires_at: "2030-08-01T00:00:00Z",
}
let pendingInvitations: Array<typeof invitation>
const coupon = {
  id: "coupon",
  code: "FIXTURE20",
  scope: "subscription",
  plan_id: "pro",
  discount_bps: 2000,
  status: "active",
  expires_at: "2026-12-18T06:00:00Z",
  issuer_member_id: null,
}
function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 30 }
}

beforeEach(async () => {
  pendingInvitations = []
  await i18n.changeLanguage("zh-CN")
  useAuthStore.setState({
    user: { id: "fixture", username: "operator", role: "user" } as NonNullable<
      ReturnType<typeof useAuthStore.getState>["user"]
    >,
  })
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/me")) return profile
    if (path.includes("/members?")) return page(members)
    if (path.endsWith("/invitations")) return { items: pendingInvitations }
    if (path.includes("/customers?")) return page([client])
    if (path.includes("/coupons?")) return page([coupon])
    if (path.includes("/statements?"))
      return page([
        {
          id: "statement",
          month: "2026-11",
          total_fen: 20612,
          invoice_number: "invoice-fixture",
          paid_at: null,
        },
      ])
    return page([])
  })
  vi.mocked(http.post).mockResolvedValue(coupon)
  vi.mocked(http.patch).mockResolvedValue(members[0])
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.resetAllMocks()
})

it("recovers the invitation after editing or reloading, and allows revocation", async () => {
  vi.mocked(http.post).mockImplementationOnce(async () => {
    pendingInvitations = [invitation]
    return { status: "pending", invitation_id: invitation.id }
  })
  show("/app/reseller/members")
  fireEvent.change(await screen.findByLabelText("已有账号的用户名、手机号或 ID"), { target: { value: "new.sales" } })
  fireEvent.change(screen.getAllByLabelText("让利上限（%）")[0], { target: { value: "10.25" } })
  fireEvent.click(screen.getByRole("button", { name: "邀请销售" }))
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledWith("/api/reseller/members", {
      user: "new.sales",
      max_discount_bps: 1025,
    }),
  )
  expect(((await screen.findByLabelText("邀请链接，请转发给对方")) as HTMLInputElement).value).toContain(
    "/reseller-invitation/invite-fixture",
  )
  fireEvent.click((await screen.findAllByRole("button", { name: "编辑" }))[0])
  fireEvent.change(screen.getAllByLabelText("让利上限（%）").at(-1)!, { target: { value: "4" } })
  fireEvent.click(screen.getByRole("button", { name: "保存" }))
  await waitFor(() =>
    expect(http.patch).toHaveBeenCalledWith("/api/reseller/members/old", {
      max_discount_bps: 400,
      status: "active",
    }),
  )
  expect(((await screen.findByLabelText("邀请链接，请转发给对方")) as HTMLInputElement).value).toContain(
    "/reseller-invitation/invite-fixture",
  )
  cleanup()
  show("/app/reseller/members")
  expect(((await screen.findByLabelText("邀请链接，请转发给对方")) as HTMLInputElement).value).toContain(
    "/reseller-invitation/invite-fixture",
  )
  vi.mocked(http.post).mockImplementationOnce(async () => {
    pendingInvitations = []
    return { status: "revoked" }
  })
  fireEvent.click(screen.getByRole("button", { name: "撤销邀请" }))
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledWith("/api/reseller/invitations/invite-fixture/revoke", {}),
  )
  await waitFor(() => expect(screen.queryByLabelText("邀请链接，请转发给对方")).toBeNull())
})

it("issues a coupon and transfers a customer within the reseller", async () => {
  show("/app/reseller/coupons")
  fireEvent.change(await screen.findByLabelText("优惠幅度（%）"), { target: { value: "20" } })
  fireEvent.click(screen.getByRole("button", { name: "发券" }))
  expect(await screen.findByText("已发券 FIXTURE20")).toBeTruthy()
  expect(http.post).toHaveBeenCalledWith(
    "/api/reseller/coupons",
    expect.objectContaining({
      scope: "subscription",
      plan_id: "pro",
      discount_bps: 2000,
    }),
  )
  fireEvent.click(screen.getByRole("link", { name: "客户" }))
  fireEvent.click(await screen.findByRole("button", { name: "转移" }))
  fireEvent.change(await screen.findByLabelText("转给"), { target: { value: "new" } })
  fireEvent.click(screen.getByRole("button", { name: "确认转移" }))
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledWith("/api/reseller/customers/transfer", {
      workspace_ids: ["workspace"],
      from_sales_member_id: "old",
      to_sales_member_id: "new",
    }),
  )
})

it("downloads a statement from its authorized export endpoint", async () => {
  vi.stubGlobal(
    "URL",
    Object.assign(URL, { createObjectURL: vi.fn(() => "blob:fixture"), revokeObjectURL: vi.fn() }),
  )
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined)
  vi.mocked(requestBlob).mockResolvedValue({ blob: new Blob(["csv"]), filename: "statement.csv" })
  show("/app/reseller/statements")
  fireEvent.click(await screen.findByRole("button", { name: "下载 CSV" }))
  await waitFor(() => expect(requestBlob).toHaveBeenCalledWith("/api/reseller/statements/2026-11/export"))
  expect(HTMLAnchorElement.prototype.click).toHaveBeenCalled()
})

it("hides the entry and blocks direct navigation for a nonmember", async () => {
  vi.mocked(http.get).mockRejectedValue(new ApiError(403, "RESELLER_ACCESS_DENIED", "Denied"))
  show("/app/reseller/members", true)
  expect(await screen.findByText("当前账号无法访问服务商管理。")).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "更多" }))
  expect(await screen.findByText("设置")).toBeTruthy()
  expect(screen.queryByText("服务商管理")).toBeNull()
  expect(screen.queryByRole("button", { name: "邀请销售" })).toBeNull()
})

it("shows the sales workspace with an expiring customer and a capped payment coupon", async () => {
  const daysFromNow = (days: number) => new Date(Date.now() + days * 86_400_000).toISOString()
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/me")) return { ...profile, role: "sales", member_id: "old" }
    if (path.includes("/customers?"))
      return page([
        { ...client, workspace_id: "later", workspace_name: "稍后到期", ends_at: daysFromNow(12) },
        { ...client, workspace_id: "soon", workspace_name: "即将到期", ends_at: daysFromNow(4) },
      ])
    throw new Error(`Unexpected sales endpoint ${path}`)
  })
  const checkout = "/app/billing/purchase?coupon=SALES5&kind=subscription"
  vi.mocked(http.post).mockResolvedValue({ ...coupon, code: "SALES5", checkout_path: checkout })

  show("/app/reseller/members", true)
  expect(await screen.findByRole("heading", { name: "销售工作台" })).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "更多" }))
  expect(await screen.findByText("销售工作台", { selector: "button" })).toBeTruthy()
  expect(screen.queryByRole("button", { name: "邀请销售" })).toBeNull()
  fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" })

  const list = within(screen.getByRole("region", { name: "客户" }))
  const [soon, later] = await list.findAllByRole("listitem")
  expect(soon.textContent).toContain("即将到期")
  expect(soon.textContent).toContain("7 天内到期")
  expect(later.textContent).toContain("稍后到期")
  expect(later.textContent).not.toContain("7 天内到期")

  const discount = screen.getByLabelText("优惠幅度（%）")
  const issue = screen.getByRole<HTMLButtonElement>("button", { name: "发券" })
  fireEvent.change(discount, { target: { value: "10.01" } })
  expect(issue.disabled).toBe(true)
  expect(screen.getByRole("alert").textContent).toContain("超过发券销售的让利上限")
  fireEvent.click(issue)
  expect(http.post).not.toHaveBeenCalled()
  fireEvent.change(discount, { target: { value: "5" } })
  fireEvent.click(issue)
  await screen.findByText("已发券 SALES5")
  expect(http.post).toHaveBeenCalledWith(
    "/api/reseller/coupons",
    expect.objectContaining({ discount_bps: 500, plan_id: "pro" }),
  )
  fireEvent.click(screen.getByRole("button", { name: "生成付款链接" }))
  expect(screen.getByRole("link", { name: "打开付款页" }).getAttribute("href")).toBe(checkout)
  expect(screen.getByRole("img", { name: "让客户扫码打开付款页" })).toBeTruthy()
  expect(vi.mocked(QRCode.toCanvas).mock.lastCall?.[1]).toBe(window.location.origin + checkout)
})

it("gives a salesperson a referral sign-up link to copy", async () => {
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/me")) return { ...profile, role: "sales", member_id: "old" }
    if (path.includes("/customers?")) return page([])
    throw new Error(`Unexpected sales endpoint ${path}`)
  })
  vi.mocked(http.post).mockResolvedValue({
    path: "/register?reseller_referral=signed-token",
    expires_at: "2027-12-31T16:00:00Z",
  })
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })

  show("/app/reseller/members", true)
  const referral = within(await screen.findByRole("region", { name: "推荐注册链接" }))
  fireEvent.click(referral.getByRole("button", { name: "生成推荐链接" }))
  const url = `${window.location.origin}/register?reseller_referral=signed-token`
  expect((await referral.findByLabelText<HTMLInputElement>("推荐链接")).value).toBe(url)
  expect(http.post).toHaveBeenCalledWith("/api/reseller/referral", {})
  expect(referral.getByText(/有效期至/)).toBeTruthy()
  expect(referral.getByRole("img", { name: "让客户扫码注册" })).toBeTruthy()
  expect(vi.mocked(QRCode.toCanvas).mock.lastCall?.[1]).toBe(url)
  fireEvent.click(referral.getByRole("button", { name: "复制链接" }))
  expect(await referral.findByText("推荐链接已复制。")).toBeTruthy()
  expect(writeText).toHaveBeenCalledWith(url)
})
