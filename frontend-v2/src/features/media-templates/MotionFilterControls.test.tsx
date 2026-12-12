import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { MotionFilterControls } from "./MotionFilterControls"

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces("skills")
})
afterEach(cleanup)

it("offers the available full template lengths as well as legacy lengths", () => {
  const apply = vi.fn()
  render(
    <I18nextProvider i18n={i18n}>
      <MotionFilterControls applied={{}} apply={apply} />
    </I18nextProvider>,
  )
  const duration = screen.getByLabelText(i18n.t("skills:mediaTemplates.motion.filters.duration_sec"))
  expect(
    within(duration)
      .getAllByRole("option")
      .map((option) => (option as HTMLOptionElement).value),
  ).toEqual(["", "4", "5", "6", "7", "8", "9", "10", "11", "12", "13", "14", "15", "30", "45", "60"])
  fireEvent.change(duration, { target: { value: "60" } })
  fireEvent.click(screen.getByRole("button", { name: i18n.t("skills:mediaTemplates.motion.filters.apply") }))
  expect(apply).toHaveBeenCalledWith({ duration_sec: "60", tags: [] })
})
