import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import { SubmissionPreview } from "./SubmissionPreview"
import type { Draft } from "./api"

const draft = {
  id: "motion-ws_1",
  session_id: "session_1",
  revision: 3,
  title: "Draft",
  status: "draft",
  sample_plans: [{ id: "one" }],
  samples: [],
  rules: { need_names: { product_image: "Signature dish" } },
} as unknown as Draft

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
beforeEach(() => useWorkspaceStore.setState({ currentId: "creative-workspace" }))
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe("Submission preview", () => {
  it("shows the final prompt and files before anything is sent, and can make the pictures alone", async () => {
    const fetch = vi.fn(async (url: string) =>
      url.endsWith("/samples/one/preview")
        ? Response.json({
            sample_id: "one",
            takes: [
              {
                segment: 2,
                model: "Metaso-MiniMax-H3",
                prompt: "<Picture 1> the signature dish\nPut down the dish.",
                duration: 13,
                ratio: "9:16",
                resolution: "768p",
                inputs: [
                  {
                    role: "reference_video",
                    slot: "whitebox",
                    asset_id: "box",
                    media_url: "https://media.invalid/b.mp4",
                  },
                  {
                    role: "reference_image",
                    slot: "product_image",
                    source: "generated",
                    pending: true,
                    generation_prompt: "Default dish prompt",
                    default_prompt: "Default dish prompt",
                  },
                ],
                left_to_model: ["hero_image"],
              },
            ],
          })
        : new Response(null, { status: 404 }),
    )
    vi.stubGlobal("fetch", fetch)
    const run = vi.fn()
    const save = vi.fn().mockResolvedValue(true)
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <SubmissionPreview draft={draft} sampleId="one" run={run} enabled unsaved={false} save={save} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    const take = within(await screen.findByRole("region", { name: "Segment 2" }))
    expect(take.getByText(/Put down the dish/)).toBeInTheDocument()
    expect(take.getByText("To be made")).toBeInTheDocument()
    expect(take.getByText("Signature dish")).toBeInTheDocument()
    expect(take.getByText(/Left to the video model/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Make the pictures only" }))
    expect(run).toHaveBeenCalledWith({ action: "start_sample", sample_id: "one", images_only: true })
    fireEvent.click(take.getByRole("button", { name: "Make Signature dish on its own" }))
    expect(run).toHaveBeenLastCalledWith({
      action: "start_sample",
      sample_id: "one",
      images_only: true,
      image_role: "product_image",
    })
    fireEvent.change(take.getByRole("textbox", { name: "Generation prompt for Signature dish" }), {
      target: { value: "A steaming wok of beef" },
    })
    fireEvent.click(take.getByRole("button", { name: "Save prompt" }))
    expect(save).toHaveBeenCalledWith({
      sample_plans: [{ id: "one", image_prompts: { product_image: "A steaming wok of beef" } }],
    })
  })
})
