import { cleanup, renderHook, waitFor } from "@testing-library/react"
import { Suspense, type ReactNode } from "react"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter } from "react-router"
import { afterEach, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { paths } from "@/shared/router/paths"
import { useTopbarHeading } from "./useTopbarHeading"

vi.mock("../api/projects", () => ({ useProjectsQuery: () => ({ data: [] }) }))
vi.mock("../api/sessions", () => ({ useSessionsQuery: () => ({ data: [] }) }))

function renderHeading(path: string) {
  return renderHook(useTopbarHeading, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={[path]}>
          <Suspense fallback={null}>{children}</Suspense>
        </MemoryRouter>
      </I18nextProvider>
    ),
  })
}

afterEach(cleanup)

describe("workshop topbar heading", () => {
  it.each([
    ["zh-CN", paths.mediaWorkshop(), "动作模板工坊"],
    ["en-US", paths.mediaWorkshop("draft-1"), "Motion template workshop"],
    ["vi-VN", paths.mediaWorkshop("draft-2"), "Xưởng mẫu chuyển động"],
  ])("uses the %s workshop title for %s", async (language, path, title) => {
    await i18n.changeLanguage(language)
    const { result } = renderHeading(path)

    await waitFor(() =>
      expect(result.current).toEqual({ page: "mediaWorkshop", session: null, title, subtitle: "" }),
    )
  })

  it("keeps the chat title and project subtitle on the greeting page", async () => {
    await i18n.changeLanguage("zh-CN")
    const { result } = renderHeading(paths.newChat())

    await waitFor(() =>
      expect(result.current).toMatchObject({ page: null, title: "新对话", subtitle: "未归类" }),
    )
  })
})
