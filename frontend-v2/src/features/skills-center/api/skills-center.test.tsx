import type { PropsWithChildren } from "react"
import { cleanup, renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { http } from "@/shared/api/http"
import { useInstalledSkills } from "./skills-center"

vi.mock("@/shared/api/http", async (original) => ({
  ...await original<typeof import("@/shared/api/http")>(), http: { get: vi.fn(), post: vi.fn() },
}))

let client: QueryClient
const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>

beforeEach(() => {
  vi.clearAllMocks()
  useAuthStore.setState({ user: { id: "owner" } as never })
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.mocked(http.get).mockResolvedValue([{ name: "restored" }])
})
afterEach(() => { cleanup(); client.clear() })

it("syncs the desktop before listing, because reading the list no longer restores", async () => {
  const calls: string[] = []
  vi.mocked(http.post).mockImplementation(async (url: string) => { calls.push(`POST ${url}`); return {} })
  vi.mocked(http.get).mockImplementation(async (url: string) => { calls.push(`GET ${url}`); return [{ name: "restored" }] })
  const { result } = renderHook(() => useInstalledSkills(), { wrapper })
  await waitFor(() => expect(result.current.data).toEqual([{ name: "restored" }]))
  expect(calls).toEqual(["POST /api/agent/skill/sync", "GET /api/agent/skill"])
})

it("still lists when the sync fails", async () => {
  vi.mocked(http.post).mockRejectedValue(new Error("no desktop"))
  const { result } = renderHook(() => useInstalledSkills(), { wrapper })
  await waitFor(() => expect(result.current.data).toEqual([{ name: "restored" }]))
  expect(result.current.error).toBeNull()
})
