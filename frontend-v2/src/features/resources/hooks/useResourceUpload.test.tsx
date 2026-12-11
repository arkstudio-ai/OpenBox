import type { PropsWithChildren } from "react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, renderHook, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { putToStorage } from "@/shared/api/upload"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { toast } from "@/shared/ui/Toast"
import { useResourceUpload } from "./useResourceUpload"

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal<typeof import("react-i18next")>(),
  useTranslation: () => ({ t: (key: string) => key }),
}))
// Only the transfer to the object store is replaced; the API calls go through the real HTTP adapter.
vi.mock("@/shared/api/upload", () => ({ putToStorage: vi.fn(async () => undefined) }))
vi.mock("@/shared/ui/Toast", () => ({ toast: vi.fn() }))

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
})
let calls: Array<{ path: string; method: string }>
let completeReply: () => Response
let client: QueryClient

function wrapper({ children }: PropsWithChildren) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

beforeEach(() => {
  client = new QueryClient()
  useAuthStore.getState().setAuth("test-token", { id: "u1", username: "u1", role: "user" })
  useWorkspaceStore.getState().setCurrent("workspace")
  calls = []
  completeReply = () => json({ id: "asset-1", name: "photo.png" })
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://local.test").pathname
    const method = init?.method ?? "GET"
    calls.push({ path, method })
    if (path === "/api/assets" && method === "POST") return json({ id: "asset-1", name: "photo.png",
      sandboxPath: "/workspace/uploads/photo.png", putUrl: "https://object.invalid/upload", headers: {} })
    if (path === "/api/assets/asset-1/complete") return completeReply()
    if (path === "/api/assets/asset-1" && method === "DELETE") return json({ ok: true })
    throw new Error(`Unexpected test request: ${method} ${path}`)
  }))
})

afterEach(() => {
  client.clear()
  useAuthStore.getState().clearAuth()
  useWorkspaceStore.getState().clear()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

const deletions = () => calls.filter(({ method }) => method === "DELETE").map(({ path }) => path)

it.each([
  ["the transfer to storage fails", () => vi.mocked(putToStorage).mockRejectedValueOnce(new Error("storage PUT 403"))],
  ["/complete refuses the file", () => { completeReply = () => json({ detail: { code: "STORAGE_QUOTA_EXCEEDED",
    used: 900, limit: 1000, message: "Storage quota exceeded" } }, 413) }],
])("gives the ticket back when %s", async (_label, fail) => {
  fail()
  const { result } = renderHook(() => useResourceUpload(null), { wrapper })
  act(() => result.current.upload([new File(["png"], "photo.png", { type: "image/png" })]))
  await waitFor(() => expect(toast).toHaveBeenCalledOnce())
  await waitFor(() => expect(deletions()).toEqual(["/api/assets/asset-1"]))
})

it("keeps the ticket of a file that landed", async () => {
  const { result } = renderHook(() => useResourceUpload(null), { wrapper })
  act(() => result.current.upload([new File(["png"], "photo.png", { type: "image/png" })]))
  await waitFor(() => expect(result.current.tasks).toEqual([]))
  expect(deletions()).toEqual([])
  expect(toast).not.toHaveBeenCalled()
})
