import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import type { WorkEvent } from "../lib/content-view"
import { WorkLogTrace } from "./WorkLogTrace"

// Only `useTranslation` is stubbed: the shared i18n module is pulled in
// transitively and still needs the real `initReactI18next`.
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-i18next")>()),
  useTranslation: () => ({
    t: (key: string) =>
      ({
        "trace.work.titleActive": "Working",
        "trace.work.titleDone": "Work log",
      })[key] ?? key,
  }),
}))

vi.mock("@/shared/api/assets", () => ({ useAssetUrl: vi.fn(() => ({ data: undefined })) }))

function narration(id: string, text: string, order: number): WorkEvent {
  return { kind: "narration", id, order, text }
}

afterEach(cleanup)

describe("WorkLogTrace", () => {
  it("renders nothing when the turn produced no work", () => {
    const { container } = render(<WorkLogTrace events={[]} streaming={false} />)
    expect(container.innerHTML).toBe("")
  })

  // The log is the turn's only account of what it did. Behind a fold it read
  // as if the turn had said nothing at all.
  it("shows the narration without making the reader expand anything", () => {
    render(<WorkLogTrace events={[narration("a", "Compressing before upload.", 1)]} streaming={false} />)

    expect(screen.getByText("Compressing before upload.")).toBeTruthy()
    expect(screen.queryByRole("button", { expanded: false })).toBeNull()
  })

  // `finalMessageIndex` reclassifies prose between "final" and "progress" as a
  // turn streams, so an earlier paragraph must survive the arrival of a later
  // one rather than being replaced by it.
  it("keeps every earlier narration once a newer one arrives", () => {
    const events = [
      narration("a", "First step.", 1),
      narration("b", "Second step.", 2),
      narration("c", "Third step.", 3),
    ]
    render(<WorkLogTrace events={events} streaming />)

    for (const text of ["First step.", "Second step.", "Third step."]) {
      expect(screen.getByText(text)).toBeTruthy()
    }
    expect(screen.getAllByRole("listitem")).toHaveLength(3)
  })

  it("marks the log live while the turn is still working", () => {
    const { rerender } = render(<WorkLogTrace events={[narration("a", "Step.", 1)]} streaming />)
    expect(screen.getByLabelText("Working")).toBeTruthy()

    rerender(<WorkLogTrace events={[narration("a", "Step.", 1)]} streaming={false} />)
    expect(screen.getByLabelText("Work log")).toBeTruthy()
  })

  it("opens evidence in a separate panel and lets the media viewer close independently", () => {
    render(<WorkLogTrace streaming={false} compact events={[
      narration("step", "Checked the layout.", 1),
      {
        kind: "artifact", id: "screen", order: 2, label: "Browser checkpoint",
        role: "evidence", artifactKind: "computer_screenshot", caption: null,
        ordinal: null, revision: null, metadata: {}, sourceTool: null,
        parts: [{ type: "file", id: "screen-file", asset_id: "asset1", path: "screen.png", mime_type: "image/png" }],
      },
    ]} />)
    expect(screen.queryByText("Browser checkpoint")).toBeNull()
    expect(screen.queryByText("Checked the layout.")).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "Work log" }))
    expect(screen.getByText("Checked the layout.")).toBeTruthy()
    const opener = screen.getByRole("button", { name: /trace.work.captures/ })
    opener.focus()
    fireEvent.click(opener)
    const sheet = screen.getByRole("dialog", { name: "trace.work.captures" })
    expect(within(sheet).getByText("Browser checkpoint")).toBeTruthy()
    const preview = within(sheet).getByRole("button", { name: "gallery.open" })
    preview.focus()
    fireEvent.click(preview)
    expect(screen.getByRole("dialog", { name: "screen.png" })).toBeTruthy()
    fireEvent.keyDown(window, { key: "Escape" })
    expect(screen.queryByRole("dialog", { name: "screen.png" })).toBeNull()
    expect(document.activeElement).toBe(preview)
    fireEvent.keyDown(window, { key: "Escape" })
    expect(screen.queryByRole("dialog")).toBeNull()
    expect(document.activeElement).toBe(opener)
  })
})
