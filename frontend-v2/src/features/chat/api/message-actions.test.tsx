// @vitest-environment jsdom
import { beforeEach, expect, it, vi } from "vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, renderHook } from "@testing-library/react"
import type { PropsWithChildren } from "react"
import { ApiError, http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import type { MessageWithParts } from "@/shared/types/api"
import enErrors from "@/locales/en-US/errors.json"
import viErrors from "@/locales/vi-VN/errors.json"
import zhErrors from "@/locales/zh-CN/errors.json"
import { useStreamStore } from "../stores/stream"
import { chatKeys } from "./keys"
import { useDismissFailedTurn, useRegenerate } from "./message-actions"

vi.mock("@/shared/api/http", async (original) => ({
  ...(await original<typeof import("@/shared/api/http")>()),
  http: { post: vi.fn(), delete: vi.fn() },
}))

const failed: MessageWithParts = { id: "reply", session_id: "s1", role: "assistant", created_at: "1", parts: [] }

function harness() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  const invalidate = vi.spyOn(client, "invalidateQueries")
  const wrapper = ({ children }: PropsWithChildren) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return { invalidate, wrapper }
}

beforeEach(() => {
  vi.resetAllMocks()
  useAuthStore.setState({ user: { id: "owner" } as NonNullable<ReturnType<typeof useAuthStore.getState>["user"]> })
  useStreamStore.getState().clearMessages("s1")
  useStreamStore.getState().mergeHistory("s1", [failed], true)
})

const conflict = new ApiError(409, "TRANSCRIPT_CONFLICT", "A compaction summary cannot be dismissed")

async function expectReloaded(run: () => Promise<unknown>, invalidate: ReturnType<typeof harness>["invalidate"]) {
  await act(async () => {
    await expect(run()).rejects.toBe(conflict)
  })
  expect(useStreamStore.getState().messages.get("s1") ?? []).toEqual([])
  expect(invalidate).toHaveBeenCalledWith({ queryKey: chatKeys.messages("owner", "s1") })
}

it("a transcript conflict on dismiss reloads the transcript instead of keeping the stale turn", async () => {
  vi.mocked(http.delete).mockRejectedValue(conflict)
  const { invalidate, wrapper } = harness()
  const { result } = renderHook(() => useDismissFailedTurn("s1"), { wrapper })
  await expectReloaded(() => result.current.mutateAsync("reply"), invalidate)
})

it("a transcript conflict on regenerate reloads the transcript too", async () => {
  vi.mocked(http.post).mockRejectedValue(conflict)
  const { invalidate, wrapper } = harness()
  const { result } = renderHook(() => useRegenerate("s1"), { wrapper })
  await expectReloaded(() => result.current.mutateAsync({ messageId: "reply" }), invalidate)
})

it("keeps the transcript on a failure that says nothing about it", async () => {
  vi.mocked(http.delete).mockRejectedValue(new ApiError(500, "HTTP_500", "boom"))
  const { invalidate, wrapper } = harness()
  const { result } = renderHook(() => useDismissFailedTurn("s1"), { wrapper })
  await act(async () => {
    await expect(result.current.mutateAsync("reply")).rejects.toBeInstanceOf(ApiError)
  })
  expect(useStreamStore.getState().messages.get("s1")?.map((m) => m.id)).toEqual(["reply"])
  expect(invalidate).not.toHaveBeenCalled()
})

it("says why in every locale instead of the generic conflict copy", () => {
  for (const errors of [zhErrors, enErrors, viErrors] as Record<string, string>[]) {
    expect(errors.TRANSCRIPT_CONFLICT).toBeTruthy()
    expect(errors.TRANSCRIPT_CONFLICT).not.toBe(errors.HTTP_409)
  }
})
