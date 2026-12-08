import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { createInstance } from "i18next"
import { I18nextProvider } from "react-i18next"
import { MemoryRouter } from "react-router"
import { afterEach, expect, it, vi } from "vitest"
import zhSettings from "@/locales/zh-CN/settings.json"
import { useAppearanceStore } from "@/shared/appearance/store"
import { AppearancePage } from "./AppearancePage"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

it("offers every supported language, Vietnamese included", async () => {
  const i18n = createInstance()
  await i18n.init({ lng: "zh-CN", resources: { "zh-CN": { settings: zhSettings } } })
  const setLanguage = vi.fn()
  useAppearanceStore.setState({ language: "zh-CN", setLanguage })
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <AppearancePage />
        </I18nextProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  for (const label of ["简体中文", "英文", "越南语"]) {
    expect(screen.getByRole("button", { name: new RegExp(label) })).toBeTruthy()
  }
  fireEvent.click(screen.getByRole("button", { name: /越南语/ }))
  expect(setLanguage).toHaveBeenCalledWith("vi-VN")
})
