import type { PropsWithChildren } from "react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter, Route, Routes } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { useAuthStore } from "@/shared/api/auth-store"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import type { Session } from "@/shared/types/api"
import { putToOss } from "@/features/chat/api/assets"
import { PARALLEL_UPLOADS } from "@/shared/api/assets"
import { useReturnedDrafts } from "@/features/chat/stores/returned-drafts"
import ChatRoute, { ChatSessionView } from "./ChatRoute"
import EmptyChatRoute from "./EmptyChatRoute"

const { send, events } = vi.hoisted(() => ({ send: vi.fn(), events: vi.fn() }))
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal<typeof import("react-i18next")>(),
  // The composer's AI disclosure links the legal page in the current language.
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "zh-CN" } }),
}))
// Keep the real route, Session query, Composer, attachments and HTTP adapters.
// Transcript/socket/request orchestration is unrelated to uploading a draft.
vi.mock("@/features/chat", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/chat")>(),
  ChatFlow: () => null,
  EmptyState: () => null,
  useStartChat: () => send,
  useChatEvents: events,
  useSendChat: () => send,
  useAbortSession: () => ({ isPending: false, mutate: vi.fn() }),
  useQuestionsQuery: () => ({}),
}))
vi.mock("@/features/chat/hooks/useChatHistory", () => ({
  useChatHistory: () => ({ messagesQ: {}, hasMore: false, loadingOlder: false, loadOlder: vi.fn() }),
}))
vi.mock("@/features/resources", () => ({ useResourceMention: () => undefined }))
vi.mock("@/features/chat/api/assets", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/features/chat/api/assets")>(),
  putToOss: vi.fn(async () => undefined),
}))

const actor = { id: "attachment-owner", username: "owner", role: "user" }
const session: Session = {
  id: "attachment-session", user_id: actor.id, workspace_id: "workspace",
  title: "Execution", agent: "build", model: "test/model", status: "idle",
  created_at: "2026-10-05T00:00:00Z", updated_at: "2026-10-05T00:00:00Z",
  visibility: "private", memory_policy: "assistant_isolated", kind: "normal", assistant_managed: true,
}
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
})
let client: QueryClient
let calls: Array<{ path: string; init?: RequestInit }>
let sessionReply: () => Promise<Response>
let assetStatus: number
let desktopRunning: boolean
let ticketReply: () => Promise<Response>
let completeReply: () => Promise<Response>

function wrapper({ children }: PropsWithChildren) {
  return <QueryClientProvider client={client}><MemoryRouter initialEntries={[`/chat/${session.id}`]}>{children}</MemoryRouter></QueryClientProvider>
}

function upload(container: HTMLElement) {
  const input = container.querySelector('input[type="file"]')
  expect(input).not.toBeNull()
  fireEvent.change(input!, { target: { files: [new File(["private draft bytes"], "draft.txt", { type: "text/plain" })] } })
}

function assetCalls() {
  return calls.filter(({ path }) => path === "/api/assets")
}

function completions() {
  return calls.filter(({ path }) => path.endsWith("/complete"))
}

function ticketDeletions() {
  return calls.filter(({ path, init }) => path.startsWith("/api/assets/") && init?.method === "DELETE").map(({ path }) => path)
}

const refusal = (status: number, code: string) => json({ detail: { code, used: 50, limit: 50, message: `${code} in English` } }, status)

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  useAuthStore.getState().setAuth("test-token", actor)
  useWorkspaceStore.getState().setCurrent("workspace")
  calls = []
  assetStatus = 200
  desktopRunning = true
  sessionReply = async () => json(session)
  ticketReply = async () => assetStatus === 200
    ? json({ id: "asset-draft", name: "draft.txt", sandboxPath: "/workspace/uploads/draft.txt", putUrl: "https://object.invalid/upload", headers: {} })
    : json({ detail: "OSS unavailable" }, assetStatus)
  completeReply = async () => json({ id: "asset-draft", name: "draft.txt", sandboxPath: "/workspace/uploads/draft.txt" })
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://local.test").pathname
    calls.push({ path, init })
    if (path === `/api/agent/session/${session.id}`) return sessionReply()
    if (path === "/api/containers") return json({ containers: [{ id: "shared", name: "shared", status: desktopRunning ? "running" : "stopped" }] })
    if (path === "/api/agent/agent") return json([{ name: "build" }, { name: "plan" }])
    if (path === "/api/agent/config" || path === "/api/auth/me/preferences") return json({})
    if (path === "/api/agent/skill" || path === "/api/agent/command") return json([])
    if (path === "/api/assets") return ticketReply()
    if (path === "/api/assets/asset-draft/complete") return completeReply()
    if (path === "/api/assets/asset-draft" && init?.method === "DELETE") return json({ ok: true })
    if (path === "/api/containers/shared/files/upload") return json({ path: "/workspace/uploads/draft.txt" })
    throw new Error(`Unexpected test request: ${path}`)
  }))
})

afterEach(() => {
  cleanup()
  client.clear()
  useAuthStore.getState().clearAuth()
  useWorkspaceStore.getState().clear()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

it("binds an execution route upload while retaining its build/plan composer and send contract", async () => {
  const { container } = render(<Routes><Route path="/chat/:sessionId" element={<ChatRoute />} /></Routes>, { wrapper })
  await screen.findByRole("button", { name: "mode.label" })
  expect(screen.queryByText("mode.assistant")).toBeNull()
  upload(container)
  await waitFor(() => expect(calls.some(({ path }) => path.endsWith("/complete"))).toBe(true))
  expect(JSON.parse(String(assetCalls()[0].init?.body)).session_id).toBe(session.id)
  expect(calls.some(({ path }) => path.startsWith("/api/containers"))).toBe(false)
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "continue execution" } })
  await waitFor(() => expect((screen.getByRole("button", { name: "send" }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole("button", { name: "send" }))
  expect(send).toHaveBeenCalledExactlyOnceWith("continue execution\n\n[attachments]\n- /workspace/uploads/draft.txt", expect.objectContaining({ agent: "build", attachments: ["asset-draft"] }))
  expect(events).toHaveBeenCalledWith(session.id, "workspace")
})

it("blocks even the file input callback until Session metadata resolves, then uses the private audience", async () => {
  let reply!: (response: Response) => void
  sessionReply = () => new Promise<Response>((resolve) => { reply = resolve })
  const { container } = render(<ChatSessionView sessionId={session.id} />, { wrapper })
  upload(container)
  expect(assetCalls()).toEqual([])
  expect(calls.some(({ path }) => path.startsWith("/api/containers"))).toBe(false)
  await act(async () => { reply(json(session)) })
  await waitFor(() => expect((screen.getByTestId("composer-tools") as HTMLButtonElement).disabled).toBe(false))
  upload(container)
  await waitFor(() => expect(putToOss).toHaveBeenCalledOnce())
  expect(JSON.parse(String(assetCalls()[0].init?.body)).session_id).toBe(session.id)
})

it("does not upload using retained Session data when its fresh query fails", async () => {
  client.setQueryData(["session", actor.id, session.id], session)
  sessionReply = async () => json({ detail: "Session unavailable" }, 403)
  const { container } = render(<ChatSessionView sessionId={session.id} />, { wrapper })
  await waitFor(() => expect(client.getQueryState(["session", actor.id, session.id])?.status).toBe("error"))
  upload(container)
  expect(assetCalls()).toEqual([])
  expect(putToOss).not.toHaveBeenCalled()
})

it("keeps main-assistant attachments in the asset service without adding sandbox paths to the request", async () => {
  sessionReply = async () => json({ ...session, kind: "assistant", agent: "assistant" })
  const { container } = render(<ChatSessionView sessionId={session.id} assistant />, { wrapper })
  await waitFor(() => expect((screen.getByTestId("composer-tools") as HTMLButtonElement).disabled).toBe(false))
  upload(container)
  await waitFor(() => expect(calls.some(({ path }) => path.endsWith("/complete"))).toBe(true))
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "read my file" } })
  await waitFor(() => expect((screen.getByRole("button", { name: "send" }) as HTMLButtonElement).disabled).toBe(false))
  fireEvent.click(screen.getByRole("button", { name: "send" }))
  expect(send).toHaveBeenCalledExactlyOnceWith("read my file", expect.objectContaining({ agent: "assistant", attachments: ["asset-draft"] }))
  expect(JSON.parse(String(assetCalls()[0].init?.body)).session_id).toBe(session.id)
  expect(calls.some(({ path }) => path.startsWith("/api/containers"))).toBe(false)
})

it("keeps the ordinary shared route's legacy upload when OSS is unavailable", async () => {
  sessionReply = async () => json({ ...session, visibility: "workspace", memory_policy: "standard", assistant_managed: false })
  assetStatus = 503
  const { container } = render(<Routes><Route path="/chat/:sessionId" element={<ChatRoute />} /></Routes>, { wrapper })
  await waitFor(() => expect((screen.getByTestId("composer-tools") as HTMLButtonElement).disabled).toBe(false))
  upload(container)
  await waitFor(() => expect(calls.some(({ path }) => path.endsWith("/files/upload"))).toBe(true))
  expect(JSON.parse(String(assetCalls()[0].init?.body))).not.toHaveProperty("session_id")
})

it("puts what a Stop handed back into the composer once, even after the page was left", async () => {
  // Stop answered while another conversation was open: the words wait for this one.
  useReturnedDrafts.getState().hold(session.id, { text: "Use red", selectedSkills: [], attachments: [{
    id: "asset-brief", name: "brief.png", mime: "image/png", size: 1, kind: "image",
    sandboxPath: "/workspace/uploads/brief.png", url: "https://object.invalid/brief.png" }] })
  const first = render(<ChatSessionView sessionId={session.id} />, { wrapper })
  await waitFor(() => expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("Use red"))
  expect(screen.getByText("brief.png")).toBeTruthy()
  expect(useReturnedDrafts.getState().drafts.has(session.id)).toBe(false)
  first.unmount()

  render(<ChatSessionView sessionId={session.id} />, { wrapper })
  await screen.findByRole("button", { name: "mode.label" })
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("")
  expect(screen.queryByText("brief.png")).toBeNull()
})

it("uploads a video from the new-chat route with a stopped desktop and includes it in the first send", async () => {
  desktopRunning = false
  const { container } = render(<EmptyChatRoute />, { wrapper })
  const input = container.querySelector<HTMLInputElement>('input[type="file"]')!
  expect(input.disabled).toBe(false)
  const video = new File(["mp4 fixture"], "clip.mp4", { type: "video/mp4" })
  fireEvent.change(input, { target: { files: [video] } })
  await waitFor(() => expect(calls.some(({ path }) => path.endsWith("/complete"))).toBe(true))
  expect(JSON.parse(String(assetCalls()[0].init?.body))).toEqual({ name: video.name, mime: video.type, size: video.size })
  expect(putToOss).toHaveBeenCalledWith(expect.anything(), video, expect.any(Function))
  fireEvent.click(screen.getByRole("button", { name: "send" }))
  expect(send).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ attachments: ["asset-draft"] }))
})

it("clears new-chat attachments when switching workspaces before sending", async () => {
  const { container } = render(<EmptyChatRoute />, { wrapper })
  upload(container)
  await screen.findByText("draft.txt")
  await waitFor(() => expect(calls.some(({ path }) => path.endsWith("/complete"))).toBe(true))
  act(() => useWorkspaceStore.getState().setCurrent("another-workspace"))
  expect(screen.queryByText("draft.txt")).toBeNull()
  expect((screen.getByRole("button", { name: "send" }) as HTMLButtonElement).disabled).toBe(true)
})

it("gives back the ticket of an upload refused at /complete, says why, and holds the send until it is removed", async () => {
  completeReply = async () => refusal(413, "STORAGE_QUOTA_EXCEEDED")
  const { container } = render(<EmptyChatRoute />, { wrapper })
  upload(container)
  await screen.findByText("STORAGE_QUOTA_EXCEEDED")
  await waitFor(() => expect(ticketDeletions()).toEqual(["/api/assets/asset-draft"]))
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "use my file" } })
  const sendButton = screen.getByRole("button", { name: "send" }) as HTMLButtonElement
  expect(sendButton.disabled).toBe(true)
  expect(screen.getByText("attachFailedHint")).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "common:action.delete" }))
  expect(screen.queryByText("attachFailedHint")).toBeNull()
  fireEvent.click(sendButton)
  expect(send).toHaveBeenCalledExactlyOnceWith("use my file", expect.objectContaining({ attachments: [] }))
})

it("gives back the ticket of an upload whose transfer to storage failed", async () => {
  vi.mocked(putToOss).mockRejectedValueOnce(new Error("OSS PUT network error"))
  const { container } = render(<EmptyChatRoute />, { wrapper })
  upload(container)
  await screen.findByText("attachFailed")
  await waitFor(() => expect(ticketDeletions()).toEqual(["/api/assets/asset-draft"]))
  expect(completions()).toEqual([])
})

it("shows the server's reason when no ticket was opened, with nothing to give back", async () => {
  ticketReply = async () => refusal(429, "CONCURRENT_UPLOAD_QUOTA_EXCEEDED")
  const { container } = render(<EmptyChatRoute />, { wrapper })
  upload(container)
  await screen.findByText("CONCURRENT_UPLOAD_QUOTA_EXCEEDED")
  expect(ticketDeletions()).toEqual([])
  expect((screen.getByRole("button", { name: "send" }) as HTMLButtonElement).disabled).toBe(true)
})

it("keeps a few upload tickets open at a time, however many files are picked", async () => {
  const transfers: Array<() => void> = []
  vi.mocked(putToOss).mockImplementation(() => new Promise<void>((resolve) => { transfers.push(resolve) }))
  try {
    const { container } = render(<EmptyChatRoute />, { wrapper })
    const files = Array.from({ length: 9 }, (_, index) => new File(["bytes"], `file-${index}.txt`, { type: "text/plain" }))
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files } })
    await waitFor(() => expect(transfers).toHaveLength(PARALLEL_UPLOADS))
    expect(assetCalls()).toHaveLength(PARALLEL_UPLOADS)
    for (let finished = 0; finished < files.length; finished++) {
      await waitFor(() => expect(transfers.length).toBeGreaterThan(0))
      expect(assetCalls().length - completions().length).toBeLessThanOrEqual(PARALLEL_UPLOADS)
      await act(async () => { transfers.shift()!() })
    }
    await waitFor(() => expect(completions()).toHaveLength(files.length))
    expect(assetCalls()).toHaveLength(files.length)
  } finally {
    vi.mocked(putToOss).mockImplementation(async () => undefined)
  }
})
