import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { ScopeRail } from "./ScopeRail"

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}))

afterEach(cleanup)

it("uses the uploaded source for the Imported category", () => {
  const onPickSource = vi.fn()
  render(
    <ScopeRail
      projects={[]}
      project="all"
      source="all"
      onPickProject={vi.fn()}
      onPickSource={onPickSource}
    />,
  )

  fireEvent.click(screen.getByRole("button", { name: "source.imported" }))

  expect(onPickSource).toHaveBeenCalledWith("user")
})
