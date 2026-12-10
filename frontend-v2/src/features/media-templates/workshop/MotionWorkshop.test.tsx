import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { MemoryRouter } from "react-router"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { useWorkspaceStore } from "@/shared/api/workspace-store"
import i18n from "@/shared/i18n"
import { MotionWorkshop, WorkshopEntry } from "./MotionWorkshop"
import {
  WORKSHOP,
  type Action,
  type Draft,
  type DraftPatch,
  type Rules,
  type UploadWorkshopAsset,
} from "./api"

const draftId = "draft-one"
const workshopSession = "workshop-session"
const suppliedRules: Rules = {
  action: "The hero runs down a market street.",
  core: "Someone brings a treat to customers.",
  speech: [],
  skeleton: [{ key: "street", fact: "Market street" }],
  scope: "general",
  industry_hints: {},
  directions: [],
  needs: { hero_image: "optional", product_image: "optional" },
}
const playableWhitebox = {
  status: "completed",
  approved: false,
  job_id: "wan-job",
  asset_id: "whitebox-asset",
  media_url: "https://media.invalid/whitebox.mp4",
  facts: {
    duration_sec: 15,
    duration_matches: true,
    ratio_matches: true,
    has_audio: false,
    has_subtitles: false,
  },
}

type SavedAction = Action & { revision: number; request_id: string }

function fixture(overrides: Partial<Draft> = {}) {
  let draft: Draft = {
    id: draftId,
    session_id: workshopSession,
    title: "Market Lantern",
    revision: 1,
    status: "draft",
    start_sec: 0,
    duration_sec: 15,
    aspect_ratio: "16:9",
    sample_plans: [],
    tags: [],
    industries: [],
    samples: [],
    ...overrides,
  }
  const actions: SavedAction[] = []
  const patches: DraftPatch[] = []
  let loseRefresh = false
  const store = (values: Partial<Draft>) => {
    draft = { ...draft, revision: draft.revision + 1, ...values }
    return Response.json(draft)
  }
  const changeSample = (action: SavedAction, mode: "transcribe" | "review") =>
    draft.samples.map((sample) => {
      if (sample.sample_id !== action.sample_id) return sample
      return mode === "transcribe"
        ? { ...sample, dialogue_matches: true, transcript: "" }
        : { ...sample, approved: action.approved }
    })
  const command = (action: SavedAction) => {
    expect(action.revision).toBe(draft.revision)
    actions.push(action)
    switch (action.action) {
      case "start_whitebox":
        return store({ active: { action: action.action, request_id: action.request_id, job_id: "wan-job" } })
      case "refresh":
        if (loseRefresh) {
          loseRefresh = false
          throw new TypeError("Lost connection")
        }
        return store({ active: null, whitebox: playableWhitebox })
      case "cancel":
        return store({ active: null })
      case "review_whitebox":
        return store({ whitebox: { ...playableWhitebox, approved: action.approved } })
      case "draft_rules":
        return store({ rules: suppliedRules })
      case "start_sample": {
        const sample_id = action.sample_id!
        const sample = {
          sample_id,
          status: "completed",
          job_id: `job-${sample_id}`,
          media_url: "https://media.invalid/sample.mp4",
        }
        return store({ samples: [...draft.samples.filter((row) => row.sample_id !== sample_id), sample] })
      }
      case "transcribe_sample":
        return store({ samples: changeSample(action, "transcribe") })
      case "review_sample":
        return store({ samples: changeSample(action, "review") })
      case "submit":
        return store({ status: "pending", edition_id: "edition-1" })
      case "withdraw":
      case "reopen":
        return store({ status: "draft" })
    }
  }

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init: RequestInit) => {
      const path = new URL(input, "https://web.invalid").pathname
      if (path === WORKSHOP) return Response.json({ items: [draft] })
      if (path === `${WORKSHOP}/${draftId}`) {
        if (init.method === "PATCH") {
          const { revision, ...patch } = JSON.parse(String(init.body)) as DraftPatch & { revision: number }
          expect(revision).toBe(draft.revision)
          patches.push(patch)
          return store(patch)
        }
        return Response.json(draft)
      }
      if (path === `${WORKSHOP}/${draftId}/actions`)
        return command(JSON.parse(String(init.body)) as SavedAction)
      if (path === "/api/media-templates/categories") {
        return Response.json({
          entries: [{ id: "video", label: "Video", scenes: [{ id: "story", label: "Story" }] }],
          industries: [{ id: "food", label: "Food" }],
        })
      }
      return new Response(null, { status: 404 })
    }),
  )
  return {
    actions,
    patches,
    loseRefresh: () => {
      loseRefresh = true
    },
  }
}

const mount = (id: string | undefined = draftId) => {
  const query = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const upload = vi.fn<UploadWorkshopAsset>().mockResolvedValue("source-asset")
  return {
    upload,
    ...render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={query}>
          <MemoryRouter>
            <WorkshopEntry />
            <MotionWorkshop id={id} select={vi.fn()} upload={upload} />
          </MemoryRouter>
        </QueryClientProvider>
      </I18nextProvider>,
    ),
  }
}

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
beforeEach(() => useWorkspaceStore.setState({ currentId: "creative-workspace" }))
afterEach(() => {
  cleanup()
  useWorkspaceStore.getState().clear()
  sessionStorage.clear()
  vi.unstubAllGlobals()
})

const press = async (name: string, area: () => Pick<typeof screen, "getByRole"> = () => screen) => {
  let result: HTMLElement | undefined
  await waitFor(() => {
    result = area().getByRole("button", { name })
    expect(result, name).toBeEnabled()
  })
  fireEvent.click(result!)
}

describe("Motion workshop", () => {
  it.each([
    ["listed", "Open a revision draft", "reopen", "Withdraw from review"],
    ["pending", "Withdraw from review", "withdraw", "Open a revision draft"],
  ] as const)(
    "opens an editable draft from %s without re-entering the title",
    async (status, label, action, other) => {
      const { actions } = fixture({ status, edition_id: "edition-1" })
      mount()
      await screen.findByRole("button", { name: label })
      expect(screen.queryByRole("button", { name: other })).not.toBeInTheDocument()
      await press(label)
      await press("Classify and submit")
      const title = screen.getByDisplayValue("Market Lantern")
      await waitFor(() => expect(title).toBeEnabled())
      expect(title).toBeVisible()
      expect(actions).toEqual([{ action, revision: 1, request_id: expect.any(String) }])
    },
  )

  it("uses the workshop session for source upload and submits only after reviewing two sample runs", async () => {
    const { actions, patches } = fixture()
    const { upload } = mount()
    const source = await screen.findByLabelText("Source video")
    const video = new File(["video fixture"], "market.mp4", { type: "video/mp4" })
    fireEvent.change(source, { target: { files: [video] } })
    await waitFor(() => expect(upload).toHaveBeenCalledWith(workshopSession, video, expect.any(Function)))
    fireEvent.change(screen.getByLabelText("Motion reference prompt"), {
      target: { value: "Silent white mannequins." },
    })
    await press("Save source settings")
    await waitFor(() =>
      expect(patches.at(-1)).toMatchObject({
        source_asset_id: "source-asset",
        start_sec: 0,
        duration_sec: 15,
        aspect_ratio: "16:9",
      }),
    )

    await press("Generate reference with Wan 3.0")
    await screen.findByText("Generating motion reference")
    await press("Check progress")
    const checked = await screen.findByRole("checkbox", { name: /I reviewed the reference/ })
    expect(screen.getByText(/Measured duration 15 sec/)).toBeVisible()
    fireEvent.click(checked)
    await press("Approve")
    await screen.findByText("Approved")

    await press("Adaptation rules")
    await press("Draft rules")
    await waitFor(() => expect(screen.getByLabelText("Core story structure")).toHaveValue(suppliedRules.core))
    fireEvent.change(screen.getByLabelText("Core story structure"), {
      target: { value: "Save the last treat for a familiar customer." },
    })
    await press("Save rules")

    await press("Samples")
    await press("Add sample")
    await screen.findByRole("heading", { name: "Sample 1" })
    await press("Add sample")
    await screen.findByRole("heading", { name: "Sample 2" })
    const sampleCard = (number: number) =>
      within(screen.getByRole("heading", { name: `Sample ${number}` }).closest("article")!)
    for (const number of [1, 2]) {
      const card = sampleCard(number)
      fireEvent.change(card.getByLabelText("Sample idea"), { target: { value: `Story ${number}` } })
      fireEvent.change(card.getByLabelText("H3 sample prompt"), {
        target: { value: `No dialogue. Scene ${number}.` },
      })
      fireEvent.change(card.getByLabelText("Market street"), { target: { value: `Shopfront ${number}` } })
      fireEvent.click(card.getByRole("checkbox", { name: "No dialogue" }))
    }
    await press("Save sample plans")
    await waitFor(() =>
      expect(patches.at(-1)).toEqual({
        sample_plans: [
          expect.objectContaining({
            idea: "Story 1",
            mapping: { street: "Shopfront 1" },
            no_speech: true,
            spoken_lines: [],
          }),
          expect.objectContaining({
            idea: "Story 2",
            mapping: { street: "Shopfront 2" },
            no_speech: true,
            spoken_lines: [],
          }),
        ],
      }),
    )
    for (const number of [1, 2]) {
      await press("Generate sample with Metaso H3", () => sampleCard(number))
      await waitFor(() =>
        expect(
          sampleCard(number).getByRole("button", { name: "Transcribe and check dialogue" }),
        ).toBeEnabled(),
      )
      expect(sampleCard(number).getByRole("button", { name: "Approve" })).toBeDisabled()
      await press("Transcribe and check dialogue", () => sampleCard(number))
      await waitFor(() => expect(sampleCard(number).getByText("Transcript matches the script")).toBeVisible())
      fireEvent.click(sampleCard(number).getByRole("checkbox", { name: /I watched the sample/ }))
      await press("Approve", () => sampleCard(number))
      await waitFor(() => expect(sampleCard(number).getByText("Approved")).toBeVisible())
    }

    await press("Classify and submit")
    fireEvent.change(screen.getByLabelText("Second-level category"), { target: { value: "story" } })
    fireEvent.click(screen.getByRole("checkbox", { name: "Food" }))
    fireEvent.change(screen.getByLabelText(/Topic tags/), { target: { value: "night market, chase" } })
    await press("Save category and tags")
    await press("Submit for review")
    await waitFor(() => expect(actions.at(-1)?.action).toBe("submit"))
    expect(patches.at(-1)).toMatchObject({
      scene: "story",
      industries: ["food"],
      tags: ["night market", "chase"],
    })
  })

  it("reuses the same progress request after reconnect", async () => {
    const { actions, loseRefresh } = fixture({
      active: { action: "start_whitebox", request_id: "wan-request", job_id: "same-job" },
      whitebox: { ...playableWhitebox, approved: true },
    })
    loseRefresh()
    mount()
    await screen.findByText("Generating motion reference")
    await press("Check progress")
    await screen.findByRole("alert")
    const first = actions[0]
    expect(first?.action).toBe("refresh")
    cleanup()
    mount()
    await screen.findByText("Generating motion reference")
    await press("Check progress")
    await waitFor(() => expect(actions[1]?.request_id).toBe(first.request_id))
  })

  it("recovers an active rerun, keeps the previously approved reference after cancellation and permits reselection", async () => {
    const { actions } = fixture({
      source_asset_id: "old-source",
      whitebox_prompt: "Saved prompt",
      active: { action: "start_whitebox", request_id: "wan-request", job_id: "same-job" },
      whitebox: { ...playableWhitebox, approved: true },
    })
    const { upload } = mount()
    await screen.findByText("Generating motion reference")
    await press("Cancel current job")
    await waitFor(() => expect(actions[0]?.action).toBe("cancel"))
    await press("Source and motion reference")
    expect(await screen.findByText("Approved")).toBeVisible()
    const replacement = new File(["new"], "different.mp4", { type: "video/mp4" })
    fireEvent.change(screen.getByLabelText("Source video"), { target: { files: [replacement] } })
    await waitFor(() =>
      expect(upload).toHaveBeenCalledWith(workshopSession, replacement, expect.any(Function)),
    )
    expect(screen.getByRole("button", { name: "Regenerate reference" })).toBeDisabled()
  })

  it("hides the entry and launch forms when the workspace is ineligible", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ detail: { code: "MOTION_WORKSHOP_FORBIDDEN" } }, { status: 403 })),
    )
    mount(undefined)
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Switch to a workspace with creative-team workshop access.",
    )
    expect(screen.queryByRole("link", { name: "Motion template workshop" })).toBeNull()
    expect(screen.queryByRole("button", { name: "Create draft" })).toBeNull()
  })
})
