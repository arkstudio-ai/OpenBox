import type { PropsWithChildren } from "react"
import { cleanup, renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { http } from "@/shared/api/http"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { usePublishableVideos } from "./platform-accounts"

vi.mock("@/shared/api/http", async (original) => ({
  ...(await original<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn() },
}))

const video = (id: string, status: string) => ({
  id, name: `${id}.mp4`, mime: "video/mp4", size: 100, kind: "video", status, createdAt: "2026-12-01T00:00:00Z", url: "",
})

beforeEach(() => {
  useAuthStore.setState({ user: { id: "owner" } as never })
  useWorkspaceStore.setState({ currentId: "workspace" })
})
afterEach(() => { cleanup(); vi.resetAllMocks() })

it("offers no failed delivery for publishing", async () => {
  vi.mocked(http.get).mockResolvedValue({ items: [video("ready", "ready"), video("broken", "failed")] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(() => usePublishableVideos(true), { wrapper })
  await waitFor(() => expect(result.current.isSuccess).toBe(true))
  expect(result.current.data?.map((item) => item.id)).toEqual(["ready"])
})
