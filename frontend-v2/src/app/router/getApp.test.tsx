import { cleanup, render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import GetAppRoute from "@/routes/get-app/GetAppRoute"
import { RedirectIfAuthed } from "@/app/router/guards"
import { useAuthStore } from "@/shared/api/auth-store"
import i18n from "@/shared/i18n"

const release = {
  version: "1.2.20",
  build: 147,
  bytes: 80_000_000,
  publishedAt: "2026-12-01",
  sha256: "a".repeat(64),
  format: "apk",
}

function show(location: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[location]}>
          <Routes>
            <Route path="/get-app" element={<GetAppRoute />} />
            <Route
              path="/register"
              element={
                <RedirectIfAuthed>
                  <p>sign-up form</p>
                </RedirectIfAuthed>
              }
            />
            <Route path="/app" element={<p>workspace</p>} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

function agent(value: string) {
  vi.spyOn(navigator, "userAgent", "get").mockReturnValue(value)
}

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json: async () => release }))
  useAuthStore.setState({ isAuthenticated: false, isLoading: false, user: null })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it("offers the Android package, the plans and the web version", async () => {
  show("/get-app")
  const download = await screen.findByRole("link", { name: /下载安卓安装包/ })
  expect(download.getAttribute("href")).toBe("/api/downloads/android/BossIP-1.2.20-147.apk")
  expect(screen.getByText(/下载后打开 APK 安装/)).toBeTruthy()
  expect(screen.getByRole("link", { name: "开通套餐" }).getAttribute("href")).toBe("/app/billing/purchase")
  expect(screen.getByRole("link", { name: "先用网页版" }).getAttribute("href")).toBe("/app")
  expect(screen.queryByRole("note")).toBeNull()
})

it("still serves legacy releases with archive installation instructions", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ ...release, version: "1.2.19", build: 146, format: undefined }),
    }),
  )
  show("/get-app")
  const download = await screen.findByRole("link", { name: /下载安卓安装包/ })
  expect(download.getAttribute("href")).toBe("/api/downloads/android/BossIP-1.2.19-146.zip")
  expect(screen.getByText(/下载后先解压 ZIP/)).toBeTruthy()
})

it("tells a WeChat visitor to switch to the browser and an iPhone visitor to use the web", async () => {
  agent("Mozilla/5.0 (Linux; Android 14) MicroMessenger/8.0")
  show("/get-app")
  expect((await screen.findByRole("note")).textContent).toContain("在浏览器打开")
  cleanup()
  agent("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)")
  show("/get-app")
  expect(await screen.findByText(/苹果手机可以先用网页版/)).toBeTruthy()
  expect(screen.queryByRole("link", { name: /下载安卓安装包/ })).toBeNull()
})

it("sends a signed-in visitor who opens a referral link to the guide, naming the account", async () => {
  useAuthStore.setState({
    isAuthenticated: true,
    user: { username: "shop-owner" } as never,
  })
  show("/register?reseller_referral=signed-token")
  expect(await screen.findByRole("heading", { name: "注册好了，下载 App" })).toBeTruthy()
  expect(screen.getByText(/你的账号是 shop-owner/)).toBeTruthy()
})
