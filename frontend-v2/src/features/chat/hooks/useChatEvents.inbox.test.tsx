// @vitest-environment jsdom
import type { PropsWithChildren } from "react"
import { act, cleanup, renderHook } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import type { MessageWithParts } from "@/shared/types/api"
import { optimisticUserMessage } from "../lib/message"
import { useStreamStore } from "../stores/stream"
import { useChatEvents } from "./useChatEvents"

type Frame = Record<string, unknown>
const { listeners } = vi.hoisted(() => ({ listeners: new Map<string, Set<(data: Frame) => void>>() }))
vi.mock("@/shared/ws/client", () => ({ wsClient: { connected: true, connect: vi.fn(), on: (event: string, callback: (data: Frame) => void) => {
  if (!listeners.has(event)) listeners.set(event, new Set())
  listeners.get(event)!.add(callback)
  return () => listeners.get(event)!.delete(callback)
} } }))
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (value: string) => value }) }))
vi.mock("@/shared/ui/Toast", () => ({ toast: vi.fn() }))

const emit = (event: string, data: Frame) => act(() => {
  listeners.get(event)?.forEach((callback) => callback(data))
})
const held = () => (useStreamStore.getState().messages.get("s1") ?? []).map((m) => m.client_message_id ?? m.id)
const confirmed: MessageWithParts = { id: "m1", session_id: "s1", role: "user", created_at: "1", client_message_id: "sent", parts: [] }

beforeEach(() => {
  listeners.clear()
  useAuthStore.setState({ user: { id: "owner" } as never })
  useStreamStore.getState().clearMessages("s1")
})
afterEach(() => cleanup())

it("drops the queued echo of an input canceled elsewhere, and nothing else", () => {
  const client = new QueryClient()
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  renderHook(() => useChatEvents("s1"), { wrapper })
  const stream = useStreamStore.getState()
  stream.mergeHistory("s1", [confirmed], true)
  stream.addMessage("s1", optimisticUserMessage("s1", "Use red", "queued"))
  stream.addMessage("s1", optimisticUserMessage("s1", "Then blue", "kept"))
  expect(held()).toEqual(["sent", "queued", "kept"])

  emit("agent.inbox.updated", { sessionId: "s1", userId: "owner",
    canceled: [{ id: "input-1", clientMessageId: "queued" }, { id: "input-2", clientMessageId: "sent" }] })
  // The confirmed message with a canceled id is the server's, never an echo.
  expect(held()).toEqual(["sent", "kept"])

  emit("agent.inbox.updated", { sessionId: "s1", userId: "owner" })
  expect(held()).toEqual(["sent", "kept"])
})
