import "@testing-library/jest-dom/vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { Suspense } from "react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { ApiError, http } from "@/shared/api/http"
import i18n from "@/shared/i18n"
import { AdminMediaLibrary } from "./AdminMediaLibrary"

vi.mock("@/shared/api/http", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn(), post: vi.fn() },
}))

const base = "/api/media-templates/admin/motion/clip-reviews"
const assemblyBase = "/api/media-templates/admin/motion/assembly-retries"
const failedAssembly = {
  job_id: "render-paid",
  workspace_id: "workspace-1",
  session_id: "merchant-session",
  status: "failed",
  failed_at: "2026-12-12T00:05:00Z",
  failure_code: "MOTION_ASSEMBLY_UNAVAILABLE",
}
const entry = {
  review_id: "review-1",
  job_id: "job-1",
  workspace_id: "workspace-1",
  shot: 2,
  provider_task_id: "provider-original",
  status: "pending",
  reason: "retry_limit",
  opened_at: "2026-12-12T00:00:00Z",
}

function mount() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={cache}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Suspense fallback={null}>
            <AdminMediaLibrary LegacyExampleEditor={() => null} TaxonomyEditor={() => null} />
          </Suspense>
        </MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  vi.resetAllMocks()
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path === `${base}/job-1/preview`) return { media_url: "https://fixture.invalid/preview.mp4" }
    if (path.startsWith(`${base}?`)) return { items: [entry], total: 1 }
    return { items: [], entries: [], has_more: false }
  })
})

afterEach(cleanup)

async function openAssemblyRetry() {
  mount()
  const navigation = within(await screen.findByRole("navigation", { name: "审核" }))
  expect(navigation.getByRole("button", { name: "片段人工核验" })).toBeVisible()
  fireEvent.click(navigation.getByRole("button", { name: "重新拼接" }))
  const queue = within(screen.getByRole("region", { name: "重新拼接" }))
  fireEvent.click(await queue.findByRole("button", { name: "重新拼接" }))
  return within(screen.getByRole("dialog", { name: "重新拼接" }))
}

it("schedules reassembly with an audit reason and the selected failure version", async () => {
  let reopened = false
  vi.mocked(http.get).mockImplementation(async (path) =>
    path.startsWith(`${assemblyBase}?`)
      ? { items: reopened ? [] : [failedAssembly], total: reopened ? 0 : 1 }
      : { items: [], entries: [] },
  )
  vi.mocked(http.post).mockImplementation(async () => {
    reopened = true
    return { reopened: true }
  })
  const dialog = await openAssemblyRetry()
  expect(dialog.getByText(/沿用已付费的片段/)).toBeVisible()
  const confirm = dialog.getByRole("button", { name: "确认重新拼接" })
  expect(confirm).toBeDisabled()
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: "  存储已恢复  " } })
  fireEvent.click(confirm)
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledExactlyOnceWith(`${assemblyBase}/render-paid/retry`, {
      failed_at: failedAssembly.failed_at,
      reason: "存储已恢复",
    }),
  )
  await screen.findByText("已安排重新拼接。")
  await screen.findByText("当前没有需要重新拼接的批次。")
  expect(screen.queryByRole("dialog")).toBeNull()
})

it("shows a stale failure and refreshes the queue before allowing another selection", async () => {
  vi.mocked(http.get).mockImplementation(async (path) =>
    path.startsWith(`${assemblyBase}?`) ? { items: [failedAssembly], total: 1 } : { items: [], entries: [] },
  )
  vi.mocked(http.post).mockRejectedValue(new ApiError(409, "MOTION_BATCH_RETRY_STALE", ""))
  const dialog = await openAssemblyRetry()
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: "检查原片" } })
  fireEvent.click(dialog.getByRole("button", { name: "确认重新拼接" }))
  expect(await dialog.findByRole("alert")).toHaveTextContent("这条拼接记录已变化")
  expect(dialog.queryByRole("button", { name: "确认重新拼接" })).toBeNull()
  await waitFor(() =>
    expect(
      vi.mocked(http.get).mock.calls.filter(([path]) => path.startsWith(`${assemblyBase}?`)),
    ).toHaveLength(2),
  )
})

it("requires a reason and posts the pending review identity with the bad-clip decision", async () => {
  vi.mocked(http.post).mockResolvedValue({})
  mount()
  fireEvent.click(await screen.findByRole("button", { name: "片段人工核验" }))
  fireEvent.click(await screen.findByRole("button", { name: "查看片段" }))
  const dialog = within(screen.getByRole("dialog", { name: "第 2 段" }))
  await dialog.findByText(/provider-original/)
  await waitFor(() =>
    expect(dialog.getByLabelText("第 2 段")).toHaveAttribute("src", "https://fixture.invalid/preview.mp4"),
  )
  fireEvent.click(dialog.getByRole("button", { name: "确认坏片" }))
  expect(dialog.getByRole("button", { name: "提交裁定" })).toBeDisabled()
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: "  原片解码失败  " } })
  fireEvent.click(dialog.getByRole("button", { name: "提交裁定" }))
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledWith(`${base}/job-1/decision`, {
      review_id: "review-1",
      decision: "bad",
      reason: "原片解码失败",
    }),
  )
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
})

it("allows rechecking the original task without a preview and closes a stale decision", async () => {
  vi.mocked(http.get).mockImplementation(async (path) => {
    if (path === `${base}/job-1/preview`) throw new ApiError(404, "NOT_FOUND", "")
    if (path.startsWith(`${base}?`)) return { items: [entry], total: 1 }
    return { items: [], entries: [], has_more: false }
  })
  vi.mocked(http.post).mockRejectedValue(new ApiError(409, "CLIP_REVIEW_CHANGED", ""))
  mount()
  fireEvent.click(await screen.findByRole("button", { name: "片段人工核验" }))
  fireEvent.click(await screen.findByRole("button", { name: "查看片段" }))
  const dialog = within(screen.getByRole("dialog"))
  await dialog.findByText(/暂时无法预览/)
  fireEvent.click(dialog.getByRole("button", { name: "重新核验原片" }))
  fireEvent.change(dialog.getByRole("textbox"), { target: { value: "已从任务记录确认原片" } })
  fireEvent.click(dialog.getByRole("button", { name: "提交裁定" }))
  await dialog.findByText(/该片段已处理/)
  expect(http.post).toHaveBeenCalledWith(`${base}/job-1/decision`, {
    review_id: "review-1",
    decision: "retry",
    reason: "已从任务记录确认原片",
  })
  expect(dialog.queryByRole("button", { name: "提交裁定" })).toBeNull()
})
