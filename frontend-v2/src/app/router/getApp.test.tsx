import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import GetAppRoute from "@/routes/get-app/GetAppRoute"
import { androidDownloadStallMs } from "@/routes/landing/AndroidDownloadButton"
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
  expect((await screen.findByRole("button", { name: /下载安卓安装包/ })).hasAttribute("disabled")).toBe(false)
  expect(screen.getByText(/下载后打开 APK 安装/)).toBeTruthy()
  expect(screen.getByRole("link", { name: "开通套餐" }).getAttribute("href")).toBe("/app/billing/purchase")
  expect(screen.getByRole("link", { name: "先用网页版" }).getAttribute("href")).toBe("/app")
  expect(screen.queryByRole("note")).toBeNull()
})

it("downloads the raw APK from the existing OSS host with signed headers", async () => {
  const filename = "BossIP-1.2.20-147.apk"
  const url = `https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com/android/${filename}`
  const headers = { Authorization: "signed-get" }
  const fetcher = vi.fn(async (input: string) => {
    if (input === "/api/downloads/android/latest.json") {
      return { ok: true, json: async () => ({ ...release, bytes: 3 }) }
    }
    if (input === `/api/downloads/android/authorization?filename=${filename}`) {
      return { ok: true, json: async () => ({ url, headers }) }
    }
    if (input === url) return { ok: true, blob: async () => new Blob(["APK"]) }
    return { ok: true, json: async () => ({}) }
  })
  vi.stubGlobal("fetch", fetcher)
  vi.stubGlobal("URL", Object.assign(class extends URL {}, {
    createObjectURL: () => "blob:android-apk",
    revokeObjectURL: vi.fn(),
  }))
  const save = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    expect(this.download).toBe(filename)
  })

  show("/get-app")
  fireEvent.click(await screen.findByRole("button", { name: /下载安卓安装包/ }))
  await waitFor(() => expect(save).toHaveBeenCalledOnce())
  expect(fetcher).toHaveBeenCalledWith(
    `/api/downloads/android/authorization?filename=${filename}`,
    { cache: "no-store", signal: expect.any(AbortSignal) },
  )
  expect(fetcher).toHaveBeenCalledWith(url, {
    headers,
    credentials: "omit",
    redirect: "error",
    signal: expect.any(AbortSignal),
  })
})

function servePackage(body: () => ReadableStream<Uint8Array>) {
  const filename = "BossIP-1.2.20-147.apk"
  const url = `https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com/android/${filename}`
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      if (input === "/api/downloads/android/latest.json") {
        return { ok: true, json: async () => ({ ...release, bytes: 3 }) }
      }
      if (input === `/api/downloads/android/authorization?filename=${filename}`) {
        return { ok: true, json: async () => ({ url, headers: {} }) }
      }
      // A package response whose body is the only way to read it.
      return { ok: true, body: body(), blob: () => new Promise<Blob>(() => {}) }
    }),
  )
  vi.stubGlobal("URL", Object.assign(class extends URL {}, {
    createObjectURL: () => "blob:android-apk",
    revokeObjectURL: vi.fn(),
  }))
  return vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {})
}

it("fails a download that stops delivering bytes and lets the visitor try again", async () => {
  const save = servePackage(() => new ReadableStream({ pull: () => new Promise<void>(() => {}) }))
  show("/get-app")
  const button = await screen.findByRole("button", { name: /下载安卓安装包/ })
  vi.useFakeTimers()
  try {
    fireEvent.click(button)
    // Past the stall, plus room for the query client's batched notifications.
    await vi.advanceTimersByTimeAsync(androidDownloadStallMs + 1_000)
  } finally {
    vi.useRealTimers()
  }
  expect((await screen.findByRole("alert")).textContent).toBe("下载失败，请重试。")
  expect(screen.getByRole("button", { name: /下载安卓安装包/ }).hasAttribute("disabled")).toBe(false)
  expect(save).not.toHaveBeenCalled()
})

it("keeps a slow download that still makes progress", async () => {
  const save = servePackage(() => {
    let sent = 0
    return new ReadableStream<Uint8Array>({
      pull: (stream) =>
        new Promise<void>((resolve) => {
          setTimeout(() => {
            if (sent === 3) stream.close()
            else {
              stream.enqueue(new TextEncoder().encode("A"))
              sent += 1
            }
            resolve()
          }, androidDownloadStallMs - 10_000)
        }),
    })
  })
  show("/get-app")
  const button = await screen.findByRole("button", { name: /下载安卓安装包/ })
  vi.useFakeTimers()
  try {
    fireEvent.click(button)
    await vi.advanceTimersByTimeAsync(4 * androidDownloadStallMs)
  } finally {
    vi.useRealTimers()
  }
  await waitFor(() => expect(save).toHaveBeenCalledOnce())
  expect(screen.queryByRole("alert")).toBeNull()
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
  expect(screen.queryByRole("button", { name: /下载安卓安装包/ })).toBeNull()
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
