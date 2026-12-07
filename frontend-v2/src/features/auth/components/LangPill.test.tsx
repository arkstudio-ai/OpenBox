import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

afterEach(() => {
  cleanup()
  localStorage.clear()
  document.documentElement.removeAttribute("lang")
})

it("restores Vietnamese before sign-in and offers it in the login language picker", async () => {
  vi.resetModules()
  localStorage.setItem("bossip:lang", "vi-VN")
  const { useAppearanceStore } = await import("@/shared/appearance/store")
  const { LangPill } = await import("./LangPill")
  expect(useAppearanceStore.getState().language).toBe("vi-VN")
  render(<LangPill />)
  fireEvent.click(screen.getByRole("button", { name: "EN" }))
  expect(localStorage.getItem("bossip:lang")).toBe("en-US")
  fireEvent.click(screen.getByRole("button", { name: "VI" }))
  expect(localStorage.getItem("bossip:lang")).toBe("vi-VN")
  expect(document.documentElement.lang).toBe("vi-VN")
})

it("applies a Vietnamese account preference over the current browser setting", async () => {
  vi.resetModules()
  localStorage.setItem("bossip:lang", "en-US")
  const { useAppearanceStore } = await import("@/shared/appearance/store")
  useAppearanceStore.getState().hydrateFromServer({ extra: { locale: "vi-VN" } })
  expect(useAppearanceStore.getState().language).toBe("vi-VN")
  expect(localStorage.getItem("bossip:lang")).toBe("vi-VN")
})
