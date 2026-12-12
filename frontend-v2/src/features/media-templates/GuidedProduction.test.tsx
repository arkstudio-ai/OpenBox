import "@testing-library/jest-dom/vitest"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { I18nextProvider } from "react-i18next"
import { Suspense } from "react"
import { MemoryRouter } from "react-router"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { http } from "@/shared/api/http"
import i18n from "@/shared/i18n"
import type { Production } from "./api"
import { GuidedProduction } from "./GuidedProduction"

vi.mock("@/shared/api/http", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/shared/api/http")>()),
  http: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}))

const task: Production = {
  entry_id: "video",
  session_id: "paid-batch-session",
  revision: 6,
  title: "待交付视频",
  status: "failed",
  materials: [],
  shop: "门店",
  script: "现有剧本",
  reference_copy: "",
  dishes: [],
  template: "",
  keep_original: false,
}
const actions = `/api/light/productions/${task.session_id}/actions`

function mount() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={cache}>
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <Suspense fallback={null}>
            <GuidedProduction sessionId={task.session_id} onClose={() => {}} onConfirm={() => {}} />
          </Suspense>
        </MemoryRouter>
      </I18nextProvider>
    </QueryClientProvider>,
  )
}

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN")
  vi.resetAllMocks()
})

afterEach(cleanup)

it("continues a paid assembly with the original revision and no form save", async () => {
  vi.mocked(http.get).mockResolvedValue({ ...task, template_mode: "motion", assembly_retry_available: true })
  vi.mocked(http.post).mockResolvedValue({ ...task, status: "working" })
  mount()
  const resume = await screen.findByRole("button", { name: "继续拼接" })
  expect(screen.queryByRole("button", { name: "重试制作" })).toBeNull()
  fireEvent.click(resume)
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledExactlyOnceWith(actions, {
      action: "render",
      revision: 6,
      request_id: expect.any(String),
    }),
  )
  expect(http.patch).not.toHaveBeenCalled()
  await waitFor(() => expect(screen.queryByRole("button", { name: "继续拼接" })).toBeNull())
})

it("still saves an ordinary failed production before retrying it", async () => {
  vi.mocked(http.get).mockResolvedValue(task)
  vi.mocked(http.patch).mockResolvedValue({ ...task, revision: 7 })
  vi.mocked(http.post).mockResolvedValue({ ...task, status: "working", revision: 7 })
  mount()
  fireEvent.click(await screen.findByRole("button", { name: "重试制作" }))
  await waitFor(() => expect(http.patch).toHaveBeenCalledTimes(1))
  await waitFor(() =>
    expect(http.post).toHaveBeenCalledWith(actions, {
      action: "render",
      revision: 7,
      request_id: expect.any(String),
    }),
  )
})
