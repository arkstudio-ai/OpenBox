import { afterEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react"
import { http } from "@/shared/api/http"
import { MemoryRouter } from "react-router"
import type { MessageWithParts } from "@/shared/types/api"
import type { AssistantSnapshot } from "../api/assistant"
import { mergeTurns, turnUsage } from "../lib/turn-view"
import { AssistantReadContext } from "../hooks/assistant-read-context"
import { AssistantTurn } from "./AssistantTurn"

vi.mock("react-i18next", async (original) => ({ ...await original<typeof import("react-i18next")>(),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en-US" } }),
}))
vi.mock("../api/config", () => ({ useConfigQuery: () => ({}) }))
vi.mock("../api/message-actions", () => ({
  useSessionQuery: () => ({}), usePreserveAssistantEvidence: () => true,
  useSetReaction: () => ({}), useForkMessage: () => ({}), useRegenerate: () => ({}), REACTION_REASONS: [],
}))
vi.mock("../api/recalled", () => ({ useRecalledMemories: () => ({ data: undefined, refetch: () => undefined }) }))
vi.mock("@/shared/appearance/companion", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/appearance/companion")>()),
  useCompanionAppearance: () => ({ data: undefined }),
}))
vi.mock("./Markdown", () => ({ default: ({ text }: { text: string }) => <p>{text}</p> }))
afterEach(cleanup)

const answer: MessageWithParts = {
  id: "report", session_id: "main", role: "assistant", finish: "stop",
  created_at: "2026-10-05T00:01:01.674Z",
  assistant_timing: { accepted_at: "2026-10-05T00:00:00.000000+00:00", settled_at: "2026-10-05T00:01:06.474375+00:00" },
  parts: [{ id: "text", type: "text", text: "Completed report.", channel: "final" },
    { id: "step", type: "step-finish", step: 1, duration: 4.8, input_tokens: 10, output_tokens: 5, cost: 0 }],
}
const snapshot = { answers: [], session: { id: "main" } } as unknown as AssistantSnapshot

/** `other` renders another session's turn while the assistant page context is present. */
function turn(messages: MessageWithParts[], scope: "main" | "other" | "ordinary" = "main", streaming = false, canRetryAnalysis = false) {
  const [group] = mergeTurns(messages)
  if (group.kind !== "assistant") throw new Error("Expected assistant group")
  const context = scope === "ordinary" ? null : { snapshot, displayed: vi.fn() }
  return <MemoryRouter><AssistantReadContext.Provider value={context}>
    <AssistantTurn sessionId={scope === "other" ? "execution" : "main"} messages={group.messages} meta={group.meta} streaming={streaming} canRetryAnalysis={canRetryAnalysis} />
  </AssistantReadContext.Provider></MemoryRouter>
}

describe("main assistant reply elapsed time", () => {
  it("keeps the personal assistant's answers free of model, token and timing badges", () => {
    render(turn([answer]))
    expect(screen.getByText("Completed report.")).toBeTruthy()
    expect(screen.queryByLabelText("assistant.replyDuration")).toBeNull()
    expect(screen.queryByLabelText("meta.totalDuration")).toBeNull()
    expect(screen.queryByText("4.8s")).toBeNull()
    expect(screen.queryByText("1m 6s")).toBeNull()
  })

  it("labels the personal assistant's answer as AI-generated, like any other answer", () => {
    render(turn([answer]))
    expect(screen.getAllByText("aigc.label")).toHaveLength(1)
    cleanup()
    render(turn([answer], "ordinary"))
    expect(screen.getAllByText("aigc.label")).toHaveLength(1)
  })

  it("still offers copying and rating a personal assistant answer", () => {
    const next = { ...answer, id: "coordination", finish: "tool_calls", assistant_timing: {
      accepted_at: "2026-10-05T00:03:00Z", settled_at: "2026-10-05T00:12:00Z" }, parts: [
      { id: "next-step", type: "step-finish" as const, step: 1, duration: 90, input_tokens: 0, output_tokens: 0, cost: 0 }],
    }
    render(turn([answer, next]))
    expect(screen.getByRole("button", { name: "meta.copyReply" })).toBeTruthy()
    expect(screen.getByRole("button", { name: "meta.likeReply" })).toBeTruthy()
    expect(screen.queryByLabelText("assistant.replyDuration")).toBeNull()
  })

  it.each([undefined, { accepted_at: "invalid", settled_at: "2026-10-05T00:00:00Z" },
    { accepted_at: "2026-10-05T00:02:00Z", settled_at: "2026-10-05T00:01:00Z" }])(
    "does not infer a completed duration when settlement timing is missing or invalid", (assistant_timing) => {
      render(turn([{ ...answer, assistant_timing }]))
      expect(screen.queryByLabelText("assistant.replyDuration")).toBeNull()
      expect(screen.queryByLabelText("meta.totalDuration")).toBeNull()
    })

  it.each(["ordinary", "other"] as const)("keeps the %s chat's existing step-duration convention", (scope) => {
    render(turn([answer], scope))
    expect(screen.getByLabelText("meta.totalDuration").textContent).toBe("4.8s")
    expect(screen.queryByLabelText("assistant.replyDuration")).toBeNull()
  })
})

it("counts each finished step once and separates shadow media usage from charged chat", () => {
  const submit = { ...answer, id: "submit", finish: "tool_calls",
    tokens: { input: 12000, output: 45, cache: 1024, total: 12045, cost: 0, context: 0, limit: 0, credits: "0.1" },
    credit_usage: [{ category: "media" as const, status: "shadow", credits: "12" },
      { category: "chat" as const, status: "charged", credits: "0.1" }],
    parts: [{ type: "tool" as const, id: "render", tool: "video_generate", status: "completed" as const,
      call_id: "render", input: {}, metadata: { duration: 233 } },
      { id: "step1", type: "step-finish" as const, step: 1, input_tokens: 12000, output_tokens: 45, cost: 0, duration: 241 }],
  }
  const final = { ...answer, tokens: { ...submit.tokens, input: 15000, output: 33, cache: 8192, credits: "0.2" },
    credit_usage: [{ category: "chat" as const, status: "charged", credits: "0.0371276" }] }
  render(turn([submit, final], "ordinary"))
  expect(screen.getByLabelText("meta.totalDuration").textContent).toBe("4m 6s")
  expect(screen.getByLabelText("meta.inputTokens").textContent).toBe("27,000")
  expect(screen.getByLabelText("meta.outputTokens").textContent).toBe("78")
  expect(screen.getByLabelText("meta.cacheTokens").textContent).toBe("9,216")
  expect(screen.getByLabelText("meta.usage.chat.charged").textContent).toContain("0.1371276")
  expect(screen.getByLabelText("meta.usage.media.uncharged").textContent).toContain("12")
})

it("distinguishes an explicit cold read from steps without cache details", () => {
  const tokens = { input: 100, output: 12, cache: 0, total: 112, cost: 0, context: 0, limit: 0 }
  const unreported = { ...answer, id: "unknown", tokens }
  const { rerender } = render(turn([unreported], "ordinary"))
  expect(screen.getByLabelText("meta.cacheReadCoverage").textContent).toContain("— · 0/1")
  const cold = { ...answer, id: "cold", tokens: { ...tokens, cache_read: 0 } }
  rerender(turn([unreported, cold], "ordinary"))
  expect(screen.getByLabelText("meta.cacheReadCoverage").textContent).toContain("0 · 1/2")
})

it("adds live time only while the latest step has no completion", async () => {
  vi.useFakeTimers()
  try {
    vi.setSystemTime(new Date("2026-10-05T00:02:04Z"))
    const active = { ...answer, id: "live", created_at: "2026-10-05T00:02:00Z", finish: null, parts: [] }
    const { rerender } = render(turn([answer, active], "ordinary", true))
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(screen.getByLabelText("meta.generationDuration").textContent).toBe("8.8s")
    rerender(turn([answer, { ...active, parts: answer.parts }], "ordinary", true))
    expect(screen.getByLabelText("meta.generationDuration").textContent).toBe("9.6s")
  } finally {
    vi.useRealTimers()
  }
})

it("uses live step counters until authoritative message totals and receipts arrive", () => {
  const step = { id: "live", type: "step-finish" as const, step: 1, duration: 1,
    input_tokens: 8, output_tokens: 3, cost: 0, credits: "1.5" }
  const message = { ...answer, parts: [step] }
  expect(turnUsage([message])).toEqual({ input: 8, output: 3, cache: 0, cacheRead: 0, reportedSteps: 0, usageSteps: 1,
    credits: [{ category: "chat", status: "recorded", amount: 1.5 }] })
  expect(turnUsage([{ ...message, tokens: { input: 8, output: 3, total: 11, cache: 4, context: 8, limit: 1024, cost: 0, credits: "1.5" },
    credit_usage: [{ category: "chat", status: "shadow", credits: "1.5" },
      { category: "media", status: "unpriced", credits: null }] }])).toEqual({ input: 8, output: 3, cache: 4, cacheRead: 0, reportedSteps: 0, usageSteps: 1,
    credits: [{ category: "chat", status: "uncharged", amount: 1.5 }, { category: "media", status: "unpriced", amount: 0 }] })
})


it.each(["completed", "in_progress"])("shows %s after retrying the original editable analysis receipt", async (status) => {
  const message: MessageWithParts = { ...answer, parts: [{
    type: "tool", id: "failed-analysis", tool: "video_analyze", status: "completed",
    metadata: { job_id: "analysis-one", retryable: true, status: "failed" },
  }] }
  const post = vi.spyOn(http, "post").mockResolvedValue({ metadata: { status, analysis: { topic: "Menu" } } })
  try {
    const { rerender } = render(turn([message], "ordinary"))
    expect(screen.queryByText("videoAnalysis.retry")).toBeNull()
    rerender(turn([message], "ordinary", false, true))
    await act(async () => { fireEvent.click(screen.getByText("videoAnalysis.retry")) })
    const label = status === "completed" ? "videoAnalysis.completed" : "videoAnalysis.running"
    expect(screen.getByText(label)).toBeTruthy()
    expect(Boolean(screen.queryByText("Menu"))).toBe(status === "completed")
    expect(post).toHaveBeenCalledExactlyOnceWith("/api/agent/session/main/video-analysis/failed-analysis/retry", {})
    expect(screen.queryByText("videoAnalysis.retry")).toBeNull()
  } finally {
    post.mockRestore()
  }
})
