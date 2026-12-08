import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter, Route, Routes, useLocation } from "react-router"
import { afterEach, expect, it, vi } from "vitest"
import { RequireAuth } from "./guards"
import { LoginForm, RegisterForm } from "@/features/auth"
import { PurchasePage } from "@/features/billing/components/PurchasePage"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import i18n from "@/shared/i18n"
import { safeReturnPath } from "@/shared/router/returnPath"
import auth from "@/locales/zh-CN/auth.json"
import legal from "@/locales/zh-CN/legal.json"

vi.mock("@/shared/legal/consent", () => ({ stageLegalConsent: vi.fn(), recordLegalConsent: vi.fn() }))
vi.mock("@/features/billing/hooks/useCheckoutRedirect", () => ({ useCheckoutRedirect: () => vi.fn() }))
vi.mock("@/shared/api/logto", () => ({
  getLogtoConfig: async () => null,
  getRegistrationEnabled: async () => true,
}))
vi.mock("@/shared/api/http", async (load) => ({
  ...(await load<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn(), post: vi.fn() },
}))

function PurchaseLocation() {
  const { search } = useLocation()
  return (
    <>
      <output data-testid="purchase-query">{search}</output>
      <PurchasePage />
    </>
  )
}

afterEach(() => {
  cleanup()
  vi.resetAllMocks()
  useAuthStore.getState().clearAuth()
})

it.each(["login", "register"] as const)(
  "returns from %s to checkout with the coupon filled",
  async (method) => {
    await i18n.changeLanguage("zh-CN")
    useAuthStore.getState().clearAuth()
    useWorkspaceStore.setState({ currentId: "fixture-workspace" })
    vi.mocked(http.get).mockImplementation(async (url) => {
      if (url.endsWith("/subscription"))
        return { plan_id: "free", queued: [], can_manage: true, topup_allowed: false }
      if (url.endsWith("/plans"))
        return {
          plans: [{ id: "pro", prices_fen: { monthly: 49900 }, credits: "52500" }],
          topup: {
            min_amount_fen: 100,
            max_amount_fen: 100000,
            presets_fen: [1000],
            credits_per_yuan: "300",
          },
        }
      if (url.endsWith("/providers")) return { items: [{ id: "alipay", name: "支付宝" }] }
      return { balance: "0", mode: "enforce" }
    })
    vi.mocked(http.post).mockResolvedValue({
      access_token: "fixture",
      user: { id: "customer", role: "user" },
    })
    const search =
      method === "register" ? "?coupon_code=SAVE5&kind=subscription" : "?coupon=SAVE5&kind=subscription"
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <I18nextProvider i18n={i18n}>
          <MemoryRouter initialEntries={["/app/billing/purchase" + search]}>
            <Routes>
              <Route
                path="/app/billing/purchase"
                element={
                  <RequireAuth>
                    <PurchaseLocation />
                  </RequireAuth>
                }
              />
              <Route path="/login" element={<LoginForm />} />
              <Route path="/register" element={<RegisterForm />} />
            </Routes>
          </MemoryRouter>
        </I18nextProvider>
      </QueryClientProvider>,
    )
    if (method === "register") fireEvent.click(await screen.findByRole("link", { name: auth.noAccount }))
    fireEvent.change(await screen.findByLabelText(auth.accountLabel), { target: { value: "buyer" } })
    fireEvent.change(screen.getByLabelText(auth.pwLabel), { target: { value: "fixture-password" } })
    if (method === "register")
      fireEvent.change(screen.getByLabelText(auth.pwConfirmLabel), { target: { value: "fixture-password" } })
    fireEvent.click(screen.getByRole("checkbox", { name: legal.consentLabel }))
    fireEvent.click(
      screen.getByRole("button", { name: method === "register" ? auth.registerBtn : auth.signInBtn }),
    )
    expect(((await screen.findByLabelText("套餐券码")) as HTMLInputElement).value).toBe("SAVE5")
    expect(screen.getByTestId("purchase-query").textContent).toBe(search)
    expect(http.post).toHaveBeenCalledWith(
      `/api/auth/${method}`,
      expect.objectContaining({
        username: "buyer",
        ...(method === "register" && { coupon_code: "SAVE5" }),
      }),
    )
    client.clear()
  },
)

it.each(["https://outside.invalid", "//outside.invalid", "/\\outside.invalid", "/.//outside.invalid"])(
  "discards an external return address (%s)",
  (value) => expect(safeReturnPath(value)).toBeUndefined(),
)
