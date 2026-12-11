import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { MemoryRouter } from "react-router"
import { I18nextProvider } from "react-i18next"
import i18n from "@/shared/i18n"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { ApiError, http } from "@/shared/api/http"
import { UsagePage } from "./UsagePage"
import { CreditTopUp } from "./CreditTopUp"
import { PaymentHistory } from "./PaymentHistory"
import { PurchasePage } from "./PurchasePage"
import { WorkspaceCreditStatus } from "./WorkspaceCreditStatus"
import { useCreditBalance } from "@/shared/api/billing"
import { gptQuotaExhausted } from "@/shared/ui/GptQuotaStatus"
import { useToastStore } from "@/shared/ui/Toast"

vi.mock("@/shared/api/http", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn(), post: vi.fn() },
}))
const redirect = vi.hoisted(() => vi.fn())
vi.mock("../hooks/useCheckoutRedirect", () => ({
  useCheckoutRedirect: () => async (prepare: () => Promise<unknown>) => {
    try {
      redirect(await prepare())
    } catch {
      /* The mutation exposes errors to the component. */
    }
  },
}))

const clients: QueryClient[] = []
function BalanceProbe() {
  const balance = useCreditBalance()
  return <output>{`余额：${balance.data?.balance ?? "—"}`}</output>
}
function mount(element = <UsagePage />, location = "/") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  clients.push(client)
  return render(
    <QueryClientProvider client={client}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[location]}>{element}</MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  useAuthStore.setState({
    user: { id: "user", username: "tester", role: "user" } as NonNullable<
      ReturnType<typeof useAuthStore.getState>["user"]
    >,
  })
  useWorkspaceStore.setState({ currentId: "workspace" })
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/balance")) return { balance: "8.25", mode: "shadow" }
    if (path.endsWith("/summary"))
      return { total_tokens: 123, total_credits: "0.0000002", historical_count: 1, unpriced_count: 0 }
    if (path.endsWith("/providers")) return { items: [] }
    if (path.startsWith("/api/billing/orders?")) return { items: [], page: 1, total: 0, total_pages: 1 }
    const page = new URL(path, "http://test").searchParams.get("page") ?? "1"
    return {
      total: 21,
      total_pages: 2,
      page: Number(page),
      page_size: 20,
      items: [
        {
          id: page,
          session_id: "s" + page,
          session_title: "会话 " + page,
          session_available: true,
          model_id: "openai/gpt-5.6-luna",
          kind: "chat",
          tokens: { input: 1, output: 0, cache: 0 },
          credits: "0.0000002",
          status: "historical",
          created_at: "2026-09-05T01:00:00Z",
        },
      ],
    }
  })
})

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((client) => client.clear())
  vi.resetAllMocks()
  useWorkspaceStore.setState({ currentId: null })
  useToastStore.getState().clear()
  localStorage.clear()
})

describe("video credits and GPT quota", () => {
  it("shows the video balance and percentage, and warns only once per weekly period", async () => {
    const reset = new Date(Date.now() + 86_400_000).toISOString()
    const balance = { workspace_id: "workspace", balance: "6600", mode: "enforce",
      gpt_quota: { used_percent: 80, reset_at: reset } }
    vi.mocked(http.get).mockResolvedValue(balance)
    mount(<WorkspaceCreditStatus />)
    expect(await screen.findByText("视频积分 6,600")).toBeTruthy()
    expect(await screen.findByText("本周对话已用 80%")).toBeTruthy()
    await waitFor(() => expect(useToastStore.getState().items).toHaveLength(1))
    useToastStore.getState().clear()

    const cache = clients.at(-1)!
    const key = ["billing", "user", "workspace", "balance"]
    act(() => cache.setQueryData(key, { ...balance, gpt_quota: { used_percent: 93, reset_at: reset } }))
    expect(await screen.findByText("本周对话已用 93%")).toBeTruthy()
    expect(useToastStore.getState().items).toHaveLength(0)

    const nextReset = new Date(Date.now() + 8 * 86_400_000).toISOString()
    act(() => cache.setQueryData(key, { ...balance, gpt_quota: { used_percent: 100, reset_at: nextReset } }))
    expect(await screen.findByText(/额度已用完，北京时间 .+ 恢复/)).toBeTruthy()
    expect(gptQuotaExhausted({ used_percent: 100, reset_at: nextReset }, "enforce")).toBe(true)
    expect(gptQuotaExhausted({ used_percent: 100, reset_at: nextReset }, "shadow")).toBe(false)
    expect(gptQuotaExhausted({ used_percent: 100, reset_at: "2001-01-01T00:00:00Z" }, "enforce")).toBe(false)
  })

  it("keeps the video balance visible with a legacy response that has no quota field", async () => {
    vi.mocked(http.get).mockResolvedValue({ workspace_id: "workspace", balance: "5", mode: "shadow" })
    mount(<WorkspaceCreditStatus />)
    expect(await screen.findByText("视频积分 5")).toBeTruthy()
    expect(screen.queryByText(/GPT/)).toBeNull()
  })

  it("renders the weekly balance in Vietnamese", async () => {
    await i18n.changeLanguage("vi-VN")
    vi.mocked(http.get).mockResolvedValue({ workspace_id: "workspace", balance: "6600", mode: "enforce",
      gpt_quota: { used_percent: 38, reset_at: new Date(Date.now() + 86_400_000).toISOString() } })
    mount(<WorkspaceCreditStatus />)
    expect(await screen.findByText("Đã dùng 38% hạn mức GPT tuần này")).toBeTruthy()
    expect(screen.getByText(/Đặt lại lúc .+ theo giờ Bắc Kinh/)).toBeTruthy()
  })
})

it("only sells the two monthly plans and shows the one-time free grants", async () => {
  const plans = {
    version: "bossip-reseller", currency: "CNY",
    plans: [
      { id: "free", prices_fen: { monthly: 0 }, credits: "0", signup_gift_credits: "6675", completion_video_credits: "4725" },
      { id: "pro", prices_fen: { monthly: 49900 }, credits: "52500" },
      { id: "max", prices_fen: { monthly: 99900 }, credits: "127000" },
    ],
    topup: { min_amount_fen: 100, max_amount_fen: 10000000, presets_fen: [1000], credits_per_yuan: "300" },
  }
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/plans")) return plans
    if (path.endsWith("/subscription")) return { plan_id: "free", queued: [], can_manage: true, topup_allowed: false }
    if (path.endsWith("/providers")) return { items: [{ id: "alipay", name: "支付宝" }] }
    return { workspace_id: "workspace", balance: "6600", mode: "enforce" }
  })
  vi.mocked(http.post).mockResolvedValue({ id: "fixture-order", status: "pending" })
  mount(<PurchasePage />)
  const pro = await screen.findByRole("article", { name: "专业版" })
  const max = await screen.findByRole("article", { name: "旗舰版" })
  expect(within(pro).getByText("¥499")).toBeTruthy()
  expect(within(max).getByText("¥999")).toBeTruthy()
  expect(screen.getByText(/注册即领 6,675 视频积分/)).toBeTruthy()
  expect(screen.getByText(/加赠 4,725 视频积分/)).toBeTruthy()
  expect(screen.queryByText(/年付|1,999/)).toBeNull()
  fireEvent.click(within(pro).getByRole("button", { name: "订购套餐" }))
  await waitFor(() => expect(http.post).toHaveBeenCalledWith("/api/billing/orders", expect.objectContaining({
    kind: "subscription", plan_id: "pro", cycle: "monthly", provider: "alipay",
  }), expect.any(Object)))
})

it("prefills a subscription coupon and submits the quoted total", async () => {
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/plans")) return { plans: [
      { id: "pro", prices_fen: { monthly: 49900 }, credits: "52500" },
      { id: "max", prices_fen: { monthly: 99900 }, credits: "127000" },
    ], topup: { min_amount_fen: 100, max_amount_fen: 10000000, presets_fen: [1000], credits_per_yuan: "300" } }
    if (path.endsWith("/subscription")) return { plan_id: "free", queued: [], can_manage: true, topup_allowed: false }
    if (path.endsWith("/providers")) return { items: [{ id: "alipay", name: "支付宝" }] }
    return { workspace_id: "workspace", balance: "6600", mode: "enforce" }
  })
  vi.mocked(http.post).mockImplementation(async (path, body) => {
    if (path.endsWith("/quote")) {
      if ((body as { plan_id: string }).plan_id === "max")
        throw new ApiError(422, "RESELLER_COUPON_WRONG_PRODUCT", "Wrong plan")
      return { amount_fen: 47405, list_price_fen: 49900 }
    }
    return { id: "paid-fixture", amount_fen: 47405, status: "pending" }
  })
  mount(<PurchasePage />, "/app/billing/purchase?coupon=save5")
  expect((await screen.findByLabelText("套餐券码") as HTMLInputElement).value).toBe("save5")
  const pro = await screen.findByRole("article", { name: "专业版" })
  await within(pro).findByText("券后实付 ¥474.05")
  expect(await screen.findByText("此券不适用于这个商品。")).toBeTruthy()
  fireEvent.click(within(pro).getByRole("button", { name: "订购套餐" }))
  await waitFor(() => expect(http.post).toHaveBeenCalledWith("/api/billing/orders", expect.objectContaining({
    plan_id: "pro", coupon_code: "SAVE5", expected_amount_fen: 47405,
  }), expect.any(Object)))
})

it("checks the entered top-up coupon and quotes from its face value", async () => {
  vi.mocked(http.get).mockResolvedValue({ items: [{ id: "alipay", name: "支付宝" }] })
  const rules = { min_amount_fen: 100, max_amount_fen: 10000000, presets_fen: [100000], credits_per_yuan: "300" }
  vi.mocked(http.post).mockImplementation(async (path, body) => {
    if (path.endsWith("/quote") && (body as { coupon_code: string }).coupon_code === "USED")
      throw new ApiError(409, "RESELLER_COUPON_USED", "Used")
    if (path.endsWith("/quote")) return { amount_fen: 80000, list_price_fen: 100000 }
    return { id: "topup-fixture", amount_fen: 80000, status: "pending" }
  })
  mount(<CreditTopUp rules={rules} allowed canManage initialAmountFen={100000} />)
  const coupon = await screen.findByLabelText("充值券码")
  fireEvent.change(coupon, { target: { value: "USED" } })
  expect(await screen.findByText("此券已使用。")).toBeTruthy()
  fireEvent.change(coupon, { target: { value: "SAVE20" } })
  await screen.findByText("券后实付 ¥800")
  const checkoutButton = screen.getAllByRole("button").find((node) => (node as HTMLButtonElement).type === "submit")!
  fireEvent.click(checkoutButton)
  await waitFor(() => expect(http.post).toHaveBeenCalledWith("/api/billing/orders", expect.objectContaining({
    amount_fen: 100000, coupon_code: "SAVE20", expected_amount_fen: 80000,
  }), expect.any(Object)))
})

it("previews the immediate Max upgrade with no coupon and confirms its quoted price", async () => {
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path.endsWith("/plans")) return {
      plans: [{ id: "max", prices_fen: { monthly: 99900 }, credits: "127000" }],
      topup: { min_amount_fen: 100, max_amount_fen: 10000000, presets_fen: [1000], credits_per_yuan: "300" },
    }
    if (path.endsWith("/subscription")) return {
      plan_id: "pro", queued: [], can_manage: true, topup_allowed: true, upgrade_to_max: true,
    }
    if (path.endsWith("/providers")) return { items: [{ id: "alipay", name: "支付宝" }] }
    return { workspace_id: "workspace", balance: "52500", mode: "enforce" }
  })
  vi.mocked(http.post).mockImplementation(async (path) => path.endsWith("/quote")
    ? { amount_fen: 66633, list_price_fen: 66633, upgrade: true }
    : { id: "upgrade-fixture", status: "pending" })
  mount(<PurchasePage />)
  expect(await screen.findByText("立即升级实付 ¥666.33")).toBeTruthy()
  fireEvent.click(await screen.findByRole("button", { name: "立即升级" }))
  await waitFor(() => expect(http.post).toHaveBeenCalledWith("/api/billing/orders", expect.objectContaining({
    plan_id: "max", cycle: "monthly", upgrade: true, expected_amount_fen: 66633,
  }), expect.any(Object)))
})

describe("credit usage", () => {
  it("shows model, accurate small credit amounts and server pagination without currency", async () => {
    const { container } = mount()
    await screen.findByText("gpt-5.6-luna")
    expect(screen.getByText("8.25 积分")).toBeDefined()
    expect(screen.getByText("0.0000002 积分")).toBeDefined()
    expect(container.textContent).not.toMatch(/US\$|USD|人民币|￥/)
    expect(container.textContent).not.toMatch(/缓存包含在输入|暂未从余额扣除|历史记录按|充值渠道接入后/)
    expect((screen.getByRole("button", { name: "上一页" }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(screen.getByRole("button", { name: "下一页" }))
    await screen.findByRole("link", { name: "会话 2" })
    expect(http.get).toHaveBeenCalledWith("/api/billing/usage?page=2&page_size=20", {
      headers: { "X-Workspace-Id": "workspace" },
    })
    expect(screen.queryByRole("link", { name: "会话 1" })).toBeNull()
    fireEvent.change(screen.getByRole("combobox", { name: "每页" }), { target: { value: "10" } })
    await waitFor(() =>
      expect(http.get).toHaveBeenCalledWith("/api/billing/usage?page=1&page_size=10", {
        headers: { "X-Workspace-Id": "workspace" },
      }),
    )
  })

  it("filters totals and details together, resets pagination and restores all dates", async () => {
    const originalGet = vi.mocked(http.get).getMockImplementation()!
    vi.mocked(http.get).mockImplementation(async (path, options) => {
      const url = new URL(path, "http://test")
      if (url.searchParams.has("date_from")) {
        if (url.pathname.endsWith("/summary"))
          return { total_tokens: 45, total_credits: "0.02", historical_count: 0, unpriced_count: 0 }
        if (url.pathname.endsWith("/usage"))
          return {
            items: [
              {
                id: "filtered",
                session_id: "filtered-session",
                session_title: "筛选会话",
                session_available: true,
                model_id: "openai/gpt-5.6-luna",
                kind: "chat",
                tokens: { input: 40, output: 5, cache: 0 },
                credits: "0.02",
                status: "charged",
                created_at: "2026-09-04T01:00:00Z",
              },
            ],
            total: 1,
            total_pages: 1,
            page: 1,
            page_size: 20,
          }
      }
      return originalGet(path, options)
    })
    mount()
    await screen.findByRole("link", { name: "会话 1" })
    fireEvent.click(screen.getByRole("button", { name: "下一页" }))
    await screen.findByRole("link", { name: "会话 2" })
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-09-01" } })
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-09-04" } })
    fireEvent.click(screen.getByRole("button", { name: "筛选" }))
    await screen.findByRole("link", { name: "筛选会话" })
    expect(await screen.findByText("0.02")).toBeDefined()
    expect(screen.getByText("8.25 积分")).toBeDefined()
    expect(screen.getByText("筛选结果消耗积分")).toBeDefined()
    expect(screen.queryByText("筛选结果词元")).toBeNull()
    expect(screen.getByText("1 / 1 页")).toBeDefined()
    for (const endpoint of ["summary", "usage"]) {
      const request = vi.mocked(http.get).mock.calls.find(([path]) => {
        const url = new URL(path, "http://test")
        return url.pathname.endsWith("/" + endpoint) && url.searchParams.has("date_from")
      })!
      const params = new URL(request[0], "http://test").searchParams
      expect(params.get("date_from")).toBe("2026-09-01")
      expect(params.get("date_to")).toBe("2026-09-04")
      expect(params.get("tz")).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone)
      if (endpoint === "usage") expect(params.get("page")).toBe("1")
      expect(request[1]).toEqual({ headers: { "X-Workspace-Id": "workspace" } })
    }
    fireEvent.click(screen.getByRole("button", { name: "重置" }))
    await screen.findByRole("link", { name: "会话 1" })
    expect(screen.getByText("累计消耗积分")).toBeDefined()
    expect(screen.queryByText("累计词元")).toBeNull()
    expect(screen.queryByText("123")).toBeNull()
    expect((screen.getByLabelText("开始日期") as HTMLInputElement).value).toBe("")
    expect((screen.getByLabelText("结束日期") as HTMLInputElement).value).toBe("")
    expect(screen.queryByRole("link", { name: "筛选会话" })).toBeNull()
  })

  it("filters details and totals by usage kind and clears it on reset", async () => {
    const originalGet = vi.mocked(http.get).getMockImplementation()!
    vi.mocked(http.get).mockImplementation(async (path, options) => {
      const url = new URL(path, "http://test")
      if (url.searchParams.get("kind") === "video_compose") {
        if (url.pathname.endsWith("/summary"))
          return { total_tokens: 0, total_credits: "0.03", historical_count: 0, unpriced_count: 0 }
        if (url.pathname.endsWith("/usage"))
          return {
            items: [
              {
                id: "cut",
                session_id: "cut-session",
                session_title: "视频合成会话",
                session_available: true,
                model_id: "ims-compose-720p",
                kind: "video_compose",
                tokens: { duration_sec: 10, minutes_billed: 1, tier: "720p" },
                credits: "0.03",
                status: "charged",
                created_at: "2026-09-16T02:12:18Z",
              },
            ],
            total: 1,
            total_pages: 1,
            page: 1,
            page_size: 20,
          }
      }
      return originalGet(path, options)
    })
    mount()
    await screen.findByRole("link", { name: "会话 1" })
    fireEvent.change(screen.getByRole("combobox", { name: "类型" }), { target: { value: "video_compose" } })
    fireEvent.click(screen.getByRole("button", { name: "筛选" }))
    await screen.findByRole("link", { name: "视频合成会话" })
    expect(screen.getByText("0.03 积分")).toBeDefined()
    expect(screen.getByText("计费 1 分钟")).toBeDefined()
    expect(screen.getByText("视频合成 · 已扣积分")).toBeDefined()
    expect(screen.getByText("筛选结果消耗积分")).toBeDefined()
    for (const endpoint of ["summary", "usage"]) {
      const request = vi.mocked(http.get).mock.calls.find(([path]) => {
        const url = new URL(path, "http://test")
        return url.pathname.endsWith("/" + endpoint) && url.searchParams.get("kind") === "video_compose"
      })!
      const params = new URL(request[0], "http://test").searchParams
      expect(params.has("date_from")).toBe(false)
      if (endpoint === "usage") expect(params.get("page")).toBe("1")
    }
    fireEvent.click(screen.getByRole("button", { name: "重置" }))
    await screen.findByRole("link", { name: "会话 1" })
    expect((screen.getByRole("combobox", { name: "类型" }) as HTMLSelectElement).value).toBe("")
    expect(screen.queryByRole("link", { name: "视频合成会话" })).toBeNull()
  })

  it("rejects reversed dates without sending requests and accepts an open-ended range", async () => {
    mount()
    await screen.findByRole("link", { name: "会话 1" })
    vi.mocked(http.get).mockClear()
    vi.mocked(http.get).mockImplementation(async (path) =>
      path.startsWith("/api/billing/summary")
        ? { total_tokens: 0, total_credits: "0", historical_count: 0, unpriced_count: 0 }
        : { items: [], total: 0, total_pages: 1, page: 1, page_size: 20 },
    )
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-09-05" } })
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-09-01" } })
    fireEvent.click(screen.getByRole("button", { name: "筛选" }))
    expect(screen.getByRole("alert").textContent).toBe("开始日期不能晚于结束日期")
    expect(http.get).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "" } })
    fireEvent.click(screen.getByRole("button", { name: "筛选" }))
    await waitFor(() => expect(http.get).toHaveBeenCalledTimes(2))
    for (const [path] of vi.mocked(http.get).mock.calls) {
      const params = new URL(path, "http://test").searchParams
      expect(params.has("date_from")).toBe(false)
      expect(params.get("date_to")).toBe("2026-09-01")
    }
    expect(screen.queryByRole("alert")).toBeNull()
    await screen.findByText("没有符合条件的消耗记录")
  })

  it("offers retry on a failed usage request without claiming the history is empty", async () => {
    vi.mocked(http.get).mockRejectedValue(new Error("offline"))
    mount()
    await screen.findByText("积分与用量加载失败")
    expect(screen.queryByText("还没有模型消耗记录")).toBeNull()
    expect(screen.getAllByRole("button", { name: "重试" }).length).toBeGreaterThan(0)
  })

  it("reuses the request key after an uncertain payment response", async () => {
    vi.mocked(http.get).mockResolvedValue({ items: [{ id: "gateway", name: "测试渠道" }] })
    vi.mocked(http.post).mockRejectedValue(new Error("timeout"))
    mount(
      <CreditTopUp
        rules={{
          min_amount_fen: 100,
          max_amount_fen: 10000000,
          presets_fen: [1000, 5000, 10000, 50000],
          credits_per_yuan: "1",
        }}
        allowed
        canManage
      />,
    )
    const submit = await screen.findByRole("button", { name: "充值" })
    fireEvent.click(submit)
    await screen.findByRole("alert")
    fireEvent.click(submit)
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(2))
    const bodies = vi.mocked(http.post).mock.calls.map((call) => call[1])
    expect(bodies[1]).toEqual(bodies[0])
    expect(bodies[0]).toMatchObject({ provider: "gateway", amount_fen: 1000 })
  })

  it("recovers an existing order after remount without creating another order", async () => {
    const pending = {
      id: "pay-existing",
      kind: "topup",
      amount_fen: 1000,
      provider: "gateway",
      credits: "10",
      status: "pending",
      checkout_url: null,
      created_at: "2026-09-05T01:00:00Z",
      paid_at: null,
    }
    let order = { ...pending, checkout_url: null as string | null }
    vi.mocked(http.get).mockImplementation(async (path) =>
      path.endsWith("/providers")
        ? { items: [{ id: "gateway", name: "测试支付渠道" }] }
        : {
            items: [order],
            page: 1,
            total: 1,
            total_pages: 1,
          },
    )
    vi.mocked(http.post).mockImplementation(async () => {
      order = { ...order, checkout_url: "https://checkout.example.test/existing" }
      return order
    })
    const first = mount(<PaymentHistory />)
    await screen.findByRole("button", { name: "继续支付" })
    first.unmount()
    mount(<PaymentHistory />)
    fireEvent.click(await screen.findByRole("button", { name: "继续支付" }))
    await waitFor(() => expect(redirect).toHaveBeenCalled())
    expect(redirect.mock.calls[0][0]).toMatchObject({
      id: "pay-existing",
      checkout_url: "https://checkout.example.test/existing",
    })
    expect(http.post).toHaveBeenCalledExactlyOnceWith(
      "/api/billing/orders/pay-existing/checkout",
      undefined,
      { headers: { "X-Workspace-Id": "workspace" } },
    )
    expect(within(screen.getByRole("listitem")).getByText("待支付")).toBeDefined()
  })

  it("paginates payment history and refreshes balance after a paid order is observed", async () => {
    let credited = false
    vi.mocked(http.get).mockImplementation(async (path) => {
      if (path.endsWith("/balance")) return { balance: credited ? "10" : "0" }
      if (path.endsWith("/providers")) return { items: [] }
      if (path.startsWith("/api/billing/orders?")) {
        const page = new URL(path, "http://test").searchParams.get("page")
        if (page === "2") credited = true
        return {
          items: [
            {
              id: "pay-" + page,
              kind: "topup",
              amount_fen: 1000,
              provider: "gateway",
              credits: "10",
              status: page === "2" ? "paid" : "pending",
              checkout_url: "https://checkout.example.test/one",
              created_at: "2026-09-05T01:00:00Z",
            },
          ],
          page: Number(page),
          total: 11,
          total_pages: 2,
        }
      }
      return {}
    })
    mount(
      <>
        <PaymentHistory />
        <BalanceProbe />
      </>,
    )
    await screen.findByText("订单号：pay-1")
    await screen.findByText("余额：0")
    const pagination = within(screen.getByRole("navigation", { name: "订单分页" }))
    fireEvent.click(pagination.getByRole("button", { name: "下一页" }))
    await screen.findByText("订单号：pay-2")
    expect(within(screen.getByRole("listitem")).getByText("已支付")).toBeDefined()
    expect(screen.queryByRole("link")).toBeNull()
    await screen.findByText("余额：10")
  })

  it("clears the displayed checkout and pagination when switching workspace", async () => {
    mount()
    await screen.findByRole("link", { name: "会话 1" })
    fireEvent.click(screen.getByRole("button", { name: "下一页" }))
    await screen.findByRole("link", { name: "会话 2" })
    act(() => useWorkspaceStore.setState({ currentId: "second-workspace" }))
    await waitFor(() =>
      expect(http.get).toHaveBeenCalledWith("/api/billing/usage?page=1&page_size=20", {
        headers: { "X-Workspace-Id": "second-workspace" },
      }),
    )
    expect(screen.queryByRole("link", { name: "会话 2" })).toBeNull()
  })
})


describe("media usage rows", () => {
  it("shows duration and billed minutes instead of tokens for a video composition", async () => {
    vi.mocked(http.get).mockImplementation(async (path) => {
      if (path.endsWith("/balance")) return { balance: "8.25", mode: "shadow" }
      if (path.endsWith("/summary"))
        return { total_tokens: 0, total_credits: "0.03", historical_count: 0, unpriced_count: 0 }
      if (path.endsWith("/providers")) return { items: [] }
      if (path.startsWith("/api/billing/orders?")) return { items: [], page: 1, total: 0, total_pages: 1 }
      return {
        total: 3, total_pages: 1, page: 1, page_size: 20,
        items: [{
          id: "e1", session_id: "s1", session_title: "口播成片", session_available: true,
          model_id: "ims-compose-720p", kind: "video_compose",
          tokens: { duration_sec: 14.4, minutes_billed: 1, tier: "720p" },
          total_tokens: 0, credits: "0.030000000000", status: "shadow",
          created_at: "2026-09-09T10:58:17Z", pricing_version: "2026-09-05.2",
        }, {
          id: "e2", session_id: "s1", session_title: "封面图", session_available: true,
          model_id: "image-gen:gpt-image-2", kind: "image_gen",
          tokens: { images: 2 },
          total_tokens: 0, credits: "0.6", status: "shadow",
          created_at: "2026-09-09T10:59:17Z", pricing_version: "2026-09-05.2",
        }, {
          id: "e3", session_id: "s2", session_title: "分段动作模板", session_available: true,
          model_id: "video-gen:Metaso-MiniMax-H3:720p", kind: "video_generate",
          tokens: { duration_sec: 15, seconds_billed: 15 },
          total_tokens: 0, credits: "0.000000000000", status: "reversed",
          created_at: "2026-09-09T11:00:17Z", pricing_version: "2026-09-05.2",
        }],
      }
    })
    mount()
    await waitFor(() => expect(screen.getByText("口播成片")).toBeDefined())
    expect(screen.getByText("时长 14.4 秒")).toBeDefined()
    expect(screen.getByText("计费 1 分钟")).toBeDefined()
    expect(screen.getByText("档位 720p")).toBeDefined()
    expect(screen.getByText(/视频合成 · 已统计/)).toBeDefined()
    expect(screen.getByText("2 张")).toBeDefined()
    expect(screen.getByText(/图片生成 · 已统计/)).toBeDefined()
    const reversed = screen.getByRole("link", { name: "分段动作模板" }).closest("li")!
    expect(within(reversed).getByText("0 积分")).toBeDefined()
    expect(within(reversed).getByText("视频生成 · 积分已退回")).toBeDefined()
    expect(screen.queryByText(/输入/)).toBeNull()
    expect(screen.queryByText("累计词元")).toBeNull()
  })
})
