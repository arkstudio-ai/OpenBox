import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, screen } from "@testing-library/react"
import type { DiffEntry } from "@/shared/types/api"
import { usePanelStore } from "@/features/workbench/stores/panel"
import { ReviewTab } from "./ReviewTab"

vi.mock("react-i18next", () => {
  const t = (key: string) => key
  return { useTranslation: () => ({ t }) }
})

const diff = vi.hoisted(() => ({ data: [] as DiffEntry[] }))
vi.mock("@/features/workbench/api/diff", () => ({
  useDiffQuery: () => ({ data: diff.data, isLoading: false }),
}))

const line = (n: number) => ({ type: "add" as const, content: `row ${n}`, new_line: n })
const entry = (path: string, truncated: boolean): DiffEntry => ({
  path,
  additions: 5000,
  deletions: 0,
  status: "added",
  hunks: [{ old_start: 0, old_count: 0, new_start: 1, new_count: 5000, lines: [line(1), line(2)] }],
  truncated,
})

describe("ReviewTab", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn()
  })

  afterEach(() => {
    cleanup()
    usePanelStore.setState({ reviewFile: null })
  })

  it("says when a file's diff was cut short, and keeps its whole counts", () => {
    diff.data = [entry("data.csv", true), entry("app.py", false)]
    render(<ReviewTab sessionId="s1" />)
    expect(screen.getByText("review.truncated")).toBeTruthy()
    expect(screen.getByText("row 2")).toBeTruthy()
    expect(screen.getAllByText("+5000").length).toBeGreaterThan(0)
  })

  it("adds nothing for a file shown in full", () => {
    diff.data = [entry("app.py", false)]
    render(<ReviewTab sessionId="s1" />)
    expect(screen.queryByText("review.truncated")).toBeNull()
    expect(screen.getByText("row 1")).toBeTruthy()
  })
})
