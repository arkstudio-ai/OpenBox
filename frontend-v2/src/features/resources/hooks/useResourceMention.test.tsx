import type { PropsWithChildren } from "react"
import { cleanup, renderHook, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { http } from "@/shared/api/http"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import type { Resource } from "../types"
import { useResourceMention } from "./useResourceMention"

vi.mock("@/shared/api/http", async (original) => ({
  ...(await original<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn() },
}))
vi.mock("@/shared/ws/client", () => ({ wsClient: { on: () => () => {} } }))
vi.mock("@/shared/api/session-list", () => ({ useSessionProject: () => null }))

const resource = (id: string, status: string): Resource => ({
  id, name: `${id}.mp4`, mime: "video/mp4", size: 100, kind: "video", source: "agent", projectId: null,
  sessionId: null, status, createdAt: "2026-12-01T00:00:00Z", sandboxPath: `/workspace/uploads/${id}.mp4`, url: "",
})

beforeEach(() => {
  useAuthStore.setState({ user: { id: "owner" } as never })
  useWorkspaceStore.setState({ currentId: "workspace" })
  vi.mocked(http.get).mockImplementation(async (url) => url.startsWith("/api/assets?")
    ? { items: [resource("ready", "ready"), resource("broken", "failed")], total: 2, hasMore: false }
    : [])
})
afterEach(() => { cleanup(); vi.resetAllMocks() })

it("offers no failed delivery to attach, browsing or searching", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(() => useResourceMention(null), { wrapper })
  await waitFor(() => expect(result.current.loading).toBe(false))
  expect(result.current.items.map((item) => item.id)).toEqual(["ready"])
  expect((await result.current.search("mp4")).map((item) => item.id)).toEqual(["ready"])
})
