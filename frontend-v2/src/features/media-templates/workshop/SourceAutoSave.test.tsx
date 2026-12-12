import "@testing-library/jest-dom/vitest"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { SourceStage } from "./SourceStage"
import type { Draft } from "./api"

vi.mock("./sourceProbe", () => ({
  probeSource: vi.fn(async () => ({ seconds: 28.2, duration: 15, ratio: "9:16" })),
}))

const fresh: Draft = {
  id: "draft",
  session_id: "session",
  revision: 1,
  status: "draft",
  title: "New template",
  start_sec: 0,
  duration_sec: 15,
  aspect_ratio: "16:9",
  whitebox_prompt: "Turn everyone into gray mannequins.",
  sample_plans: [],
  samples: [],
  industries: [],
  tags: [],
}

function mount(draft: Draft) {
  const save = vi.fn().mockResolvedValue(true)
  render(
    <I18nextProvider i18n={i18n}>
      <SourceStage
        part="source"
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={vi.fn()}
        upload={vi.fn().mockResolvedValue("uploaded-source")}
      />
    </I18nextProvider>,
  )
  const file = new File(["video"], "clip.mp4", { type: "video/mp4" })
  fireEvent.change(screen.getByLabelText("Source video"), { target: { files: [file] } })
  return save
}

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
afterEach(cleanup)

describe("Choosing a source video", () => {
  it("saves the uploaded, measured source without pressing save", async () => {
    const save = mount(fresh)
    await waitFor(() =>
      expect(save).toHaveBeenCalledWith(
        expect.objectContaining({
          source_asset_id: "uploaded-source",
          duration_sec: 28,
          segment_starts: [0, 15],
          aspect_ratio: "9:16",
        }),
      ),
    )
    expect(save).toHaveBeenCalledTimes(1)
  })

  it("asks first when the new source would clear an existing whitebox", async () => {
    const save = mount({
      ...fresh,
      source_asset_id: "old-source",
      whitebox: { asset_id: "whitebox", status: "completed" },
    })
    const dialog = within(await screen.findByRole("dialog"))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(dialog.getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ source_asset_id: "uploaded-source" }))
  })
})
