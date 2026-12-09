// Approval cards (docs/plans/durable-approvals.md): a question whose
// detail.kind is "approval" shows the tool, targets, "Always allow" scope and
// the live run's countdown, and is answered with an option's text like any card.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { http } from "@/shared/api/http"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import type { QuestionRequest } from "@/shared/types/api"
import { usePendingStore } from "../stores/pending"
import { QuestionDock } from "./QuestionDock"

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-i18next")>()),
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) => (values ? `${key} ${JSON.stringify(values)}` : key),
  }),
}))
vi.mock("../api/messages", () => ({ useUserId: () => "u1" }))

const OPTIONS = [{ label: "允许一次" }, { label: "始终允许" }, { label: "拒绝" }]

function card(detail: Record<string, unknown>): QuestionRequest {
  return {
    id: "q1",
    session_id: "s1",
    status: "pending",
    generation: 1,
    draft_revision: 0,
    questions: [
      {
        question: "允许读取 /workspace/.env 吗？",
        custom: false,
        options: OPTIONS,
        detail: {
          kind: "approval",
          present: "sheet",
          options: [{ id: "once" }, { id: "always" }, { id: "reject", role: "cancel" }],
          tool: "read",
          patterns: ["/workspace/.env"],
          always: ["/workspace/.env"],
          input: { filePath: "/workspace/.env" },
          live_deadline: null,
          ...detail,
        },
      },
    ],
  }
}

function mount(value: QuestionRequest) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  const view = (request: QuestionRequest) => (
    <QueryClientProvider client={client}>
      <QuestionDock request={request} />
    </QueryClientProvider>
  )
  const rendered = render(view(value))
  return { rerender: (request: QuestionRequest) => rendered.rerender(view(request)) }
}

beforeEach(() => {
  localStorage.clear()
  usePendingStore.setState({ questions: new Map([["s1", [card({})]]]), closedQuestions: new Set() })
  vi.spyOn(http, "post").mockResolvedValue({ ok: true })
  vi.spyOn(http, "put").mockResolvedValue({} as never)
})

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  vi.restoreAllMocks()
  localStorage.clear()
})

describe("an approval card in the question dock", () => {
  it.each([
    [["/workspace/.env"], 'permission.alwaysScopeProject {"patterns":"/workspace/.env"}'],
    [["*"], 'permission.alwaysScopeProjectAll {"tool":"read"}'],
    [[], "permission.alwaysNotRemembered"],
  ])("shows the tool, its targets and what Always allow remembers (%j)", (always, scope) => {
    mount(card({ always }))
    expect(screen.getByText("permission.title")).toBeTruthy()
    expect(screen.getByText("read")).toBeTruthy()
    expect(screen.getByText('{"filePath":"/workspace/.env"}')).toBeTruthy()
    expect(screen.getByText('permission.targets {"targets":"/workspace/.env"}')).toBeTruthy()
    expect(screen.getByText(scope)).toBeTruthy()
    for (const { label } of OPTIONS) expect(screen.getByRole("button", { name: label })).toBeTruthy()
    // Approval options are a closed set: no free-text answer.
    expect(screen.queryByRole("textbox")).toBeNull()
  })

  it("counts down to live_deadline and drops the countdown when the deadline is cleared or absent", () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date("2026-12-09T00:00:00Z"))
    const view = mount(card({ live_deadline: "2026-12-09T00:01:30Z" }))
    expect(screen.getByRole("timer").textContent).toBe('permission.countdown {"time":"01:30"}')
    act(() => {
      vi.advanceTimersByTime(1_000)
    })
    expect(screen.getByRole("timer").textContent).toBe('permission.countdown {"time":"01:29"}')

    // The run died: the server clears live_deadline and the card waits like any question.
    view.rerender(card({ live_deadline: null }))
    expect(screen.queryByRole("timer")).toBeNull()
    const absent = card({})
    delete (absent.questions[0].detail as Record<string, unknown>).live_deadline
    view.rerender(absent)
    expect(screen.queryByRole("timer")).toBeNull()

    view.rerender(card({ live_deadline: "2026-12-09T00:00:03Z" }))
    expect(screen.getByRole("timer").textContent).toBe('permission.countdown {"time":"00:02"}')
    act(() => {
      vi.advanceTimersByTime(3_000)
    })
    expect(screen.queryByRole("timer")).toBeNull()
    expect(screen.getByRole("button", { name: "允许一次" })).toBeTruthy()
  })

  it.each(OPTIONS.map(({ label }) => label))(
    "answers %s with the option text through the question reply",
    async (label) => {
      mount(card({}))
      fireEvent.click(screen.getByRole("button", { name: label }))
      fireEvent.click(screen.getByRole("button", { name: "question.submit" }))
      await waitFor(() =>
        expect(http.post).toHaveBeenCalledWith("/api/agent/question/q1", { answers: [[label]] }),
      )
      await waitFor(() => expect(usePendingStore.getState().questions.get("s1")).toEqual([]))
    },
  )

  it("shows the title as plain text: the model wrote the targets it quotes", async () => {
    const title = "允许 bash 访问 [点我](https://evil.example/x)、![p](https://evil.example/p.png)、**rm -rf /** 吗？"
    const request = card({ tool: "bash", patterns: [] })
    request.questions[0].question = title
    mount(request)
    // Once the lazy Markdown renderer has loaded, it would have turned the title into a link and an image.
    await act(async () => {
      await import("./Markdown")
    })
    await waitFor(() => expect(screen.getByText(title)).toBeTruthy())
    expect(screen.queryByRole("link")).toBeNull()
    expect(screen.queryByRole("img")).toBeNull()
  })

  it("leaves a card of a kind it does not know as a plain question, answered by its option text", async () => {
    const unknown = card({ kind: "brand_new_card", live_deadline: "2999-01-01T00:00:00Z" })
    mount(unknown)
    expect(screen.getByText("question.title")).toBeTruthy()
    expect(screen.queryByText("permission.title")).toBeNull()
    expect(screen.queryByText("read")).toBeNull()
    expect(screen.queryByRole("timer")).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "始终允许" }))
    fireEvent.click(screen.getByRole("button", { name: "question.submit" }))
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith("/api/agent/question/q1", { answers: [["始终允许"]] }),
    )
  })

  it("answers an assistant Task's approval card (listed under My tasks) bound to the card shown", async () => {
    useAuthStore.setState({ user: { id: "u1" } as never })
    useWorkspaceStore.setState({ currentId: "w1" })
    const binding = { kind: "question" as const, task_id: "t1", assistant_session_id: "main", workspace_id: "w1",
      project_id: "p1", run_id: "r1", generation: 1, request_revision: "a".repeat(64), options_hash: "b".repeat(64) }
    mount({ ...card({}), assistant: binding })
    expect(screen.getByText("permission.title")).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "允许一次" }))
    fireEvent.click(screen.getByRole("button", { name: "question.submit" }))
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith(
        "/api/agent/question/q1",
        expect.objectContaining({ answers: [["允许一次"]], expected_request_revision: binding.request_revision,
          options_hash: binding.options_hash, source_ref: { kind: "card" }, reply_id: expect.any(String) }),
        { headers: { "X-Workspace-Id": "w1" } },
      ),
    )
  })
})
