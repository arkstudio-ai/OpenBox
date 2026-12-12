import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react"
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
  type SampleImageTask,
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
const sampleWithImages = {
  id: "sample-with-images",
  idea: "Market greeting",
  prompt: "Quiet market.",
  mapping: { street: "Shopfront" },
  spoken_lines: [],
  no_speech: true,
}
const imageRoles = ["hero_image", "product_image"] as const
const sampleDraft = {
  whitebox: { ...playableWhitebox, approved: true },
  rules: suppliedRules,
  sample_plans: [sampleWithImages],
}

type SavedAction = Action & { revision: number; request_id: string }

function fixture(
  overrides: Partial<Draft> = {},
  options: {
    queueSamples?: boolean
    holdStart?: Promise<void>
    holdRefresh?: Promise<void>
    patchError?: Response
    deleteError?: Response
    unknownStart?: boolean
    pendingRefreshes?: number
    imageScenario?: "success" | "failProduct" | "stalled"
  } = {},
) {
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
  const deletions: string[] = []
  let removed = false
  const imageDispatches: string[] = []
  const videoDispatches: string[] = []
  let loseRefresh = false
  let pendingRefreshes = options.pendingRefreshes ?? 0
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
  const completeSample = (sample_id: string) => {
    const sample = {
      sample_id,
      status: "completed",
      job_id: `job-${sample_id}`,
      media_url: "https://media.invalid/sample.mp4",
      ...(draft.active?.image_tasks && {
        image_sources: Object.fromEntries(draft.active.image_tasks.map(({ role, source }) => [role, source])),
      }),
    }
    return store({
      active: null,
      samples: [...draft.samples.filter((row) => row.sample_id !== sample_id), sample],
    })
  }
  const dispatchVideo = (active: NonNullable<Draft["active"]>) => {
    videoDispatches.push(active.request_id)
    return store({ active: { ...active, status: "in_progress", job_id: `job-${active.sample_id}` } })
  }
  const advanceImages = (active: NonNullable<Draft["active"]>) => {
    const pending = active.image_tasks!.find(({ status }) => status === "in_progress")!
    if (options.imageScenario === "stalled") {
      return active.can_abandon ? Response.json(draft) : store({ active: { ...active, can_abandon: true } })
    }
    const sampleId = active.sample_id!
    if (options.imageScenario === "failProduct" && pending.role === "product_image") {
      const sample = {
        sample_id: sampleId,
        status: "failed",
        image_error: { role: pending.role, reason: "image_provider_rejected" },
      }
      return store({
        active: null,
        samples: [sample],
        step_image_error: { ...sample.image_error, sample_id: sampleId },
      })
    }
    const ready = { ...pending, status: "ready" as const, asset_id: `generated-${pending.role}` }
    const image_tasks = active.image_tasks!.map((image) => (image.role === ready.role ? ready : image))
    const sample_images = {
      ...draft.sample_images,
      [sampleId]: image_tasks.filter((image) => image.source === "generated" && image.status === "ready"),
    }
    if (image_tasks.every((image) => image.status === "ready")) {
      draft = { ...draft, sample_images }
      return dispatchVideo({ ...active, image_tasks })
    }
    return store({ sample_images, active: { ...active, image_tasks } })
  }
  const command = async (action: SavedAction) => {
    if (options.imageScenario && action.revision !== draft.revision) {
      return Response.json(
        { detail: { code: "MOTION_WORKSHOP_CHANGED", message: "The draft changed." } },
        { status: 409 },
      )
    }
    expect(action.revision).toBe(draft.revision)
    actions.push(action)
    switch (action.action) {
      case "start_whitebox":
        if (options.unknownStart) {
          return store({
            active: { action: action.action, request_id: action.request_id, status: "outcome_unknown" },
          })
        }
        return store({ active: { action: action.action, request_id: action.request_id, job_id: "wan-job" } })
      case "refresh":
        if (loseRefresh) {
          loseRefresh = false
          throw new TypeError("Lost connection")
        }
        if (options.holdRefresh) await options.holdRefresh
        if (options.imageScenario && !draft.active) return Response.json(draft)
        if (draft.active?.status === "preparing_images") return advanceImages(draft.active)
        if (draft.active?.status === "outcome_unknown") return Response.json(draft)
        if (pendingRefreshes > 0) {
          pendingRefreshes--
          return Response.json(draft)
        }
        if (draft.active?.sample_id) return completeSample(draft.active.sample_id)
        return store({ active: null, whitebox: playableWhitebox })
      case "cancel":
        return store({ active: null })
      case "abandon_unknown":
        if (draft.active?.can_abandon && action.resolution_reason?.trim()) {
          return store({ active: null })
        }
        if (!action.resolution_reason?.includes("support confirmed")) {
          return Response.json(
            {
              detail: {
                code: "MOTION_WORKSHOP_RESOLUTION_UNAVAILABLE",
                message: "原任务记录已变化，请先检查进度。",
              },
            },
            { status: 409 },
          )
        }
        return store({ active: null })
      case "review_whitebox":
        return store({ whitebox: { ...playableWhitebox, approved: action.approved } })
      case "draft_rules":
        return store({ rules: suppliedRules })
      case "start_sample": {
        const sample_id = action.sample_id!
        if (options.imageScenario) {
          const plan = draft.sample_plans.find(({ id }) => id === sample_id)!
          const image_tasks = imageRoles.map((role): SampleImageTask => {
            const uploaded = plan[`${role}_id`]
            if (uploaded) return { role, status: "ready", source: "uploaded", asset_id: uploaded }
            const cached = draft.sample_images?.[sample_id]?.find((image) => image.role === role)
            if (cached) return cached
            imageDispatches.push(role)
            return { role, status: "in_progress", source: "generated" }
          })
          const active = { action: action.action, request_id: action.request_id, sample_id, image_tasks }
          const response = image_tasks.every(({ status }) => status === "ready")
            ? dispatchVideo(active)
            : store({ active: { ...active, status: "preparing_images" }, step_image_error: null })
          if (options.holdStart) await options.holdStart
          return response
        }
        if (options.queueSamples) {
          return store({
            active: {
              action: action.action,
              request_id: action.request_id,
              sample_id,
              job_id: `job-${sample_id}`,
            },
          })
        }
        return completeSample(sample_id)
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
      if (path === WORKSHOP) return Response.json({ items: removed ? [] : [draft] })
      if (path === `${WORKSHOP}/${draftId}`) {
        if (init.method === "DELETE") {
          deletions.push(path)
          if (options.deleteError) return options.deleteError
          removed = true
          return new Response(null, { status: 204 })
        }
        if (removed) return new Response(null, { status: 404 })
        if (init.method === "PATCH") {
          const { revision, ...patch } = JSON.parse(String(init.body)) as DraftPatch & { revision: number }
          expect(revision).toBe(draft.revision)
          patches.push(patch)
          if (options.patchError) return options.patchError
          const { voice_reference: voice, ...fields } = patch
          return store({
            ...fields,
            ...(voice === null && { voice_reference: null }),
            ...(voice?.kind === "upload" && { voice_reference: { ...voice, duration_sec: 4 } }),
            ...(voice?.kind === "source" && {
              voice_reference: {
                kind: "source",
                asset_id: "asset-cut",
                start_sec: voice.start_sec,
                window_sec: voice.duration_sec,
                duration_sec: voice.duration_sec,
              },
            }),
          })
        }
        return Response.json(draft)
      }
      if (path === `${WORKSHOP}/${draftId}/actions`) {
        const result = command(JSON.parse(String(init.body)) as SavedAction)
        const signal = init.signal
        if (!options.imageScenario || !signal) return result
        return new Promise<Response>((resolve, reject) => {
          if (signal.aborted) reject(signal.reason)
          const abort = () => reject(signal.reason)
          signal.addEventListener("abort", abort, { once: true })
          void result.then(resolve, reject).finally(() => signal.removeEventListener("abort", abort))
        })
      }
      if (path === "/api/media-templates/categories") {
        return Response.json({
          entries: [
            {
              id: "video",
              label: "Video",
              scenes: [
                { id: "visit", label: "Visit" },
                { id: "story", label: "Story" },
              ],
            },
          ],
          industries: [
            { id: "food", label: "Food" },
            { id: "beauty", label: "Beauty" },
          ],
        })
      }
      if (options.imageScenario && /^\/api\/assets\/[^/]+\/url$/.test(path)) {
        return Response.json({ url: "/fixture-image.png", mime: "image/png", name: "Fixture", size: 64 })
      }
      return new Response(null, { status: 404 })
    }),
  )
  return {
    actions,
    patches,
    deletions,
    imageDispatches,
    videoDispatches,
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
  // jsdom does not implement element scrolling when the workshop changes steps.
  HTMLElement.prototype.scrollTo = () => {}
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
beforeEach(() => useWorkspaceStore.setState({ currentId: "creative-workspace" }))
afterEach(async () => {
  cleanup()
  vi.useRealTimers()
  useWorkspaceStore.getState().clear()
  sessionStorage.clear()
  vi.unstubAllGlobals()
  await i18n.changeLanguage("en-US")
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
  const advanceTime = async (ms: number) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms)
    })
  }

  it("deletes a draft only after the confirmation and refreshes the draft list", async () => {
    const api = fixture()
    mount()
    await press("Delete template")
    const confirmation = () => within(screen.getByRole("dialog", { name: "Delete template" }))
    expect(confirmation().getByText(/Market Lantern.*can’t restore/)).toBeInTheDocument()
    expect(api.deletions).toEqual([])
    await press("Cancel", confirmation)
    expect(api.deletions).toEqual([])
    await press("Delete template")
    await press("Confirm deletion", confirmation)
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: /Market Lantern/ })).not.toBeInTheDocument(),
    )
    expect(api.deletions).toEqual([`${WORKSHOP}/${draftId}`])
  })

  it("prompts to unlist a listed template without sending a deletion", async () => {
    const api = fixture({ status: "listed" })
    mount()
    await press("Delete template")
    const confirmation = within(screen.getByRole("dialog", { name: "Delete template" }))
    expect(confirmation.getByText(/Unlist it before deleting it/)).toBeInTheDocument()
    expect(confirmation.queryByRole("button", { name: "Confirm deletion" })).not.toBeInTheDocument()
    expect(api.deletions).toEqual([])
  })

  it("shows the unlist instruction when the server rejects a stale confirmation", async () => {
    const api = fixture(
      {},
      {
        deleteError: Response.json(
          { detail: { code: "MEDIA_TEMPLATE_DELETE_LISTED", message: "请先下架模板，再删除。" } },
          { status: 409 },
        ),
      },
    )
    mount()
    await press("Delete template")
    const confirmation = () => within(screen.getByRole("dialog", { name: "Delete template" }))
    await press("Confirm deletion", confirmation)
    expect(await confirmation().findByRole("alert")).toHaveTextContent(
      "Unlist the template before deleting it.",
    )
    expect(api.deletions).toEqual([`${WORKSHOP}/${draftId}`])
    expect(screen.getByRole("link", { name: /Market Lantern/ })).toBeInTheDocument()
  })

  it.each([
    ["whitebox", false],
    ["whitebox", true],
    ["sample", false],
    ["sample", true],
  ] as const)("tracks %s from submission to completion automatically (reload=%s)", async (kind, reload) => {
    vi.useFakeTimers()
    const sample = kind === "sample"
    const { actions } = fixture(
      {
        source_asset_id: "source-asset",
        whitebox_prompt: "Use a gray mannequin.",
        ...(sample && {
          whitebox: { ...playableWhitebox, approved: true },
          rules: suppliedRules,
          sample_plans: [
            {
              id: "sample-one",
              idea: "Greeting",
              prompt: "Quiet market.",
              mapping: { street: "Shop" },
              spoken_lines: [],
              no_speech: true,
            },
          ],
        }),
      },
      { queueSamples: true, pendingRefreshes: 1 },
    )
    const start = sample ? "start_sample" : "start_whitebox"
    const ongoing = sample ? "Generating sample" : "Generating motion reference"
    const finished = sample ? "Transcribe and check dialogue" : "Approve"
    const mounted = mount()
    await advanceTime(10)
    fireEvent.click(
      screen.getByRole("button", {
        name: sample ? "Generate sample with Metaso H3" : "Generate reference with Wan 3.0",
      }),
    )
    await advanceTime(10)
    expect(screen.getByText(ongoing)).toBeVisible()
    expect(actions.map((action) => action.action)).toEqual([start])
    if (reload) {
      mounted.unmount()
      mount()
      await advanceTime(10)
      expect(screen.getByText(ongoing)).toBeVisible()
    }
    await advanceTime(5_010)
    expect(screen.getByText(ongoing)).toBeVisible()
    expect(actions.map((action) => action.action)).toEqual([start, "refresh"])
    await advanceTime(5_010)
    expect(screen.queryByText(ongoing)).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: finished })).toBeVisible()
    expect(actions.map((action) => action.action)).toEqual([start, "refresh", "refresh"])
    expect(new Set(actions.map((action) => action.request_id)).size).toBe(3)
    await advanceTime(10_000)
    expect(actions).toHaveLength(3)
  })

  it("continues the two original image jobs and submits the sample once after a reload and a second tab", async () => {
    vi.useFakeTimers()
    const { actions, imageDispatches, videoDispatches } = fixture(sampleDraft, { imageScenario: "success" })
    const original = mount()
    await advanceTime(10)
    fireEvent.click(screen.getByRole("button", { name: "Generate sample with Metaso H3" }))
    await advanceTime(10)
    expect(screen.getByText("Preparing sample images")).toBeVisible()
    const progress = within(screen.getByRole("list", { name: "Sample image progress" }))
    expect(progress.getByText("Main character image")).toBeVisible()
    expect(progress.getByText("Product image")).toBeVisible()
    expect(progress.getAllByText("Generating")).toHaveLength(2)
    await advanceTime(5_010)
    expect(progress.getByText("Ready")).toBeVisible()
    expect(videoDispatches).toHaveLength(0)

    original.unmount()
    const reloaded = mount()
    const secondTab = mount()
    await advanceTime(10)
    for (let tick = 0; tick < 4; tick++) await advanceTime(5_010)
    expect(reloaded.container).not.toBe(secondTab.container)
    const dialogs = screen.getAllByRole("dialog")
    expect(dialogs).toHaveLength(2)
    for (const dialog of dialogs) {
      const page = within(dialog)
      expect(page.getByRole("button", { name: "Transcribe and check dialogue" })).toBeVisible()
      const sources = within(page.getByLabelText("Sample image sources"))
      expect(sources.getAllByText("Generated automatically")).toHaveLength(2)
    }
    const starts = actions.filter(({ action }) => action === "start_sample")
    expect(starts).toHaveLength(1)
    expect(imageDispatches).toEqual(["hero_image", "product_image"])
    expect(videoDispatches).toEqual([starts[0].request_id])
  })

  it("keeps the ready image when the other role fails and uses it when the author uploads a replacement", async () => {
    vi.useFakeTimers()
    const { actions, patches, imageDispatches, videoDispatches } = fixture(sampleDraft, {
      imageScenario: "failProduct",
    })
    const { upload } = mount()
    await advanceTime(10)
    fireEvent.click(screen.getByRole("button", { name: "Generate sample with Metaso H3" }))
    await advanceTime(10)
    await advanceTime(5_010)
    await advanceTime(5_010)
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Product image failed: The provider rejected the image request.",
    )
    expect(screen.getByText(/picture generated last time/)).toBeVisible()
    const sample = within(screen.getByRole("article"))
    expect(sample.getAllByRole("button", { name: "Generate one" })[0]).toHaveAttribute("aria-pressed", "true")
    expect(videoDispatches).toHaveLength(0)

    const replacement = new File(["fixture"], "real-product.png", { type: "image/png" })
    fireEvent.click(sample.getAllByRole("button", { name: "Upload my own" })[1])
    fireEvent.change(sample.getByLabelText("Product image"), { target: { files: [replacement] } })
    await advanceTime(10)
    expect(upload).toHaveBeenCalledWith(workshopSession, replacement, expect.any(Function))
    fireEvent.click(screen.getByRole("button", { name: "Save sample plans" }))
    await advanceTime(10)
    expect(patches.at(-1)?.sample_plans?.[0]).toMatchObject({ product_image_id: "source-asset" })
    expect(patches.at(-1)?.sample_plans?.[0].hero_image_id).toBeUndefined()
    fireEvent.click(screen.getByRole("button", { name: "Regenerate sample" }))
    await advanceTime(10)
    await advanceTime(5_010)
    expect(imageDispatches).toEqual(["hero_image", "product_image"])
    expect(videoDispatches).toEqual([actions.filter(({ action }) => action === "start_sample")[1].request_id])
    const sources = within(screen.getByLabelText("Sample image sources"))
    expect(sources.getByText("Generated automatically")).toBeVisible()
    expect(sources.getByText("Uploaded by author")).toBeVisible()
  })

  it.each(["cancel", "abandon_unknown"] as const)(
    "unlocks the draft after %s during image preparation",
    async (action) => {
      vi.useFakeTimers()
      const { actions, videoDispatches } = fixture(sampleDraft, { imageScenario: "stalled" })
      mount()
      await advanceTime(10)
      fireEvent.click(screen.getByRole("button", { name: "Generate sample with Metaso H3" }))
      await advanceTime(10)
      expect(screen.getByLabelText("Sample idea")).toBeDisabled()
      if (action === "cancel") {
        fireEvent.click(screen.getByRole("button", { name: "Cancel current job" }))
      } else {
        expect(screen.queryByLabelText(/Reason for abandoning image generation/)).not.toBeInTheDocument()
        await advanceTime(5_010)
        expect(screen.getByText("Image generation is taking longer than expected")).toBeVisible()
        const abandon = screen.getByRole("button", { name: "Abandon this request and unlock the draft" })
        expect(abandon).toBeDisabled()
        fireEvent.change(screen.getByLabelText(/Reason for abandoning image generation/), {
          target: { value: "Use an uploaded image instead" },
        })
        fireEvent.click(abandon)
      }
      await advanceTime(10)
      expect(screen.getByLabelText("Sample idea")).toBeEnabled()
      expect(actions.at(-1)).toMatchObject({
        action,
        ...(action === "abandon_unknown" && { resolution_reason: "Use an uploaded image instead" }),
      })
      const actionCount = actions.length
      await advanceTime(20_000)
      expect(actions).toHaveLength(actionCount)
      expect(videoDispatches).toHaveLength(0)
    },
  )

  it.each(["start", "refresh"] as const)(
    "allows cancelling an image attempt while its %s response is still pending",
    async (stage) => {
      vi.useFakeTimers()
      let release!: () => void
      const hold = new Promise<void>((resolve) => {
        release = resolve
      })
      const { actions, videoDispatches } = fixture(sampleDraft, {
        imageScenario: "success",
        ...(stage === "start" ? { holdStart: hold } : { holdRefresh: hold }),
      })
      mount()
      await advanceTime(10)
      fireEvent.click(screen.getByRole("button", { name: "Generate sample with Metaso H3" }))
      await advanceTime(stage === "start" ? 1_010 : 5_020)
      expect(screen.getByText("Preparing sample images")).toBeVisible()
      expect(screen.getByRole("button", { name: "Check progress" })).toBeDisabled()
      const cancel = screen.getByRole("button", { name: "Cancel current job" })
      expect(cancel).toBeEnabled()
      fireEvent.click(cancel)
      await advanceTime(10)
      expect(screen.getByLabelText("Sample idea")).toBeEnabled()
      expect(actions.at(-1)?.action).toBe("cancel")
      release()
      await advanceTime(10_000)
      expect(screen.queryByText("Preparing sample images")).not.toBeInTheDocument()
      expect(videoDispatches).toHaveLength(0)
    },
  )

  it("only prepares the missing role when the other image was uploaded", async () => {
    vi.useFakeTimers()
    const { imageDispatches, videoDispatches } = fixture(
      { ...sampleDraft, sample_plans: [{ ...sampleWithImages, hero_image_id: "original-hero" }] },
      { imageScenario: "success" },
    )
    mount()
    await advanceTime(10)
    fireEvent.click(screen.getByRole("button", { name: "Generate sample with Metaso H3" }))
    await advanceTime(10)
    const progress = within(screen.getByRole("list", { name: "Sample image progress" }))
    expect(progress.getByText("Main character image").closest("li")).toHaveTextContent("Uploaded by author")
    expect(progress.getByText("Product image").closest("li")).toHaveTextContent("Generating")
    await advanceTime(5_010)
    await advanceTime(5_010)
    expect(imageDispatches).toEqual(["product_image"])
    expect(videoDispatches).toHaveLength(1)
    const sources = within(screen.getByLabelText("Sample image sources"))
    expect(sources.getByText("Main character image").parentElement).toHaveTextContent("Uploaded by author")
    expect(sources.getByText("Product image").parentElement).toHaveTextContent("Generated automatically")
  })

  it("does not overlap a manual refresh and recovers from a failed refresh without resubmitting", async () => {
    vi.useFakeTimers()
    let releaseRefresh!: () => void
    const holdRefresh = new Promise<void>((resolve) => {
      releaseRefresh = resolve
    })
    const { actions, loseRefresh } = fixture(
      { active: { action: "start_whitebox", request_id: "wan-request", job_id: "same-job" } },
      { holdRefresh },
    )
    loseRefresh()
    mount()
    await advanceTime(10)
    await advanceTime(5_010)
    expect(screen.getByRole("alert")).toBeVisible()
    await advanceTime(5_010)
    const checkProgress = screen.getByRole("button", { name: "Check progress" })
    expect(checkProgress).toBeDisabled()
    fireEvent.click(checkProgress)
    await advanceTime(10_000)
    expect(actions.map((action) => action.action)).toEqual(["refresh", "refresh"])
    expect(actions[1].request_id).toBe(actions[0].request_id)
    releaseRefresh()
    await advanceTime(10)
    expect(screen.queryByText("Generating motion reference")).not.toBeInTheDocument()
  })

  it.each([
    ["en-US", "Line 2 differs. The prompt says “Hello.” and the script says “Hi.”."],
    ["zh-CN", "第 2 句台词不一致。提示词中写的是「Hello.」，台词框中写的是「Hi.」。"],
    ["vi-VN", "Câu 2 không khớp. Câu lệnh ghi “Hello.”, còn kịch bản ghi “Hi.”."],
  ])("shows the specific dialogue validation error in %s", async (language, expected) => {
    await i18n.changeLanguage(language)
    fixture(
      {
        whitebox: { ...playableWhitebox, approved: true },
        rules: suppliedRules,
        sample_plans: [
          {
            id: "sample-one",
            idea: "Greeting",
            prompt: "<d>[English]Hi.</d>",
            mapping: { street: "Shop" },
            spoken_lines: [{ speaker: "hero", text: "Hi." }],
          },
        ],
      },
      {
        patchError: Response.json(
          {
            detail: {
              code: "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH",
              message: "提示词的对白标签须与逐句台词相同。",
              line_number: 2,
              prompt_line: "Hello.",
              script_line: "Hi.",
            },
          },
          { status: 422 },
        ),
      },
    )
    mount()
    const prompt = await screen.findByLabelText(
      i18n.t("mediaTemplates.workshop.samplePrompt", { ns: "skills" }),
    )
    fireEvent.change(prompt, { target: { value: "<d>[English]Hello.</d>" } })
    const save = await screen.findByRole("button", {
      name: i18n.t("mediaTemplates.workshop.saveSamples", { ns: "skills" }),
    })
    expect(save).toBeEnabled()
    fireEvent.click(save)
    expect(await screen.findByRole("alert")).toHaveTextContent(expected)
  })

  it("keeps unknown acceptance locked until the recorded confirmation is accepted", async () => {
    const { actions, patches } = fixture(
      { source_asset_id: "source-asset", whitebox_prompt: "Use a gray mannequin." },
      { unknownStart: true },
    )
    mount()
    await press("Generate reference with Wan 3.0")
    expect(await screen.findByText("Provider acceptance unknown")).toBeVisible()
    expect(screen.getByText(/only after the provider confirms/)).toBeVisible()
    expect(screen.getByLabelText("Motion reference prompt")).toBeDisabled()
    const abandon = () => screen.getByRole("button", { name: "Abandon this request and unlock the draft" })
    expect(abandon()).toBeDisabled()
    await press("Check progress")
    await waitFor(() => expect(actions.map((action) => action.action)).toEqual(["start_whitebox", "refresh"]))

    const reason = /Provider confirmation that the request was not accepted/
    fireEvent.change(screen.getByLabelText(reason), { target: { value: "The request timed out" } })
    await press("Abandon this request and unlock the draft")
    expect(await screen.findByRole("alert")).toHaveTextContent("The original job record has changed")
    expect(screen.getByLabelText("Motion reference prompt")).toBeDisabled()
    expect(patches).toHaveLength(0)

    fireEvent.change(screen.getByLabelText(reason), {
      target: { value: "Provider support confirmed there was no accepted job" },
    })
    await press("Abandon this request and unlock the draft")
    await waitFor(() => expect(screen.getByLabelText("Motion reference prompt")).toBeEnabled())
    fireEvent.change(screen.getByLabelText("Motion reference prompt"), {
      target: { value: "Revised reference prompt" },
    })
    await press("Save source settings")
    await waitFor(() => expect(patches.at(-1)).toMatchObject({ whitebox_prompt: "Revised reference prompt" }))
    expect(actions.map((action) => action.action)).toEqual([
      "start_whitebox",
      "refresh",
      "abandon_unknown",
      "abandon_unknown",
    ])
  })

  it("saves an unsaved model choice before generating with it", async () => {
    const { actions, patches } = fixture({
      source_asset_id: "source-asset",
      whitebox_prompt: "Use a gray mannequin.",
    })
    mount()
    const model = await screen.findByLabelText(/Whitebox model/)
    await waitFor(() => expect(model).toBeEnabled())
    fireEvent.change(model, { target: { value: "Metaso-MiniMax-H3" } })
    await press("Generate reference with H3")
    await waitFor(() => expect(actions.map((action) => action.action)).toEqual(["start_whitebox"]))
    expect(patches).toEqual([expect.objectContaining({ whitebox_model: "Metaso-MiniMax-H3" })])
    expect(actions[0].revision).toBe(2)
  })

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
    // One sample is on screen at a time; its tab opens it.
    const sampleCard = (number: number) => {
      fireEvent.click(screen.getByRole("tab", { name: new RegExp(`Sample ${number}`) }))
      return within(screen.getByRole("heading", { name: `Sample ${number}` }).closest("article")!)
    }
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
    fireEvent.click(screen.getByRole("button", { name: "Story" }))
    fireEvent.click(screen.getByRole("button", { name: "Visit" }))
    fireEvent.click(screen.getByRole("button", { name: "Food" }))
    fireEvent.change(screen.getByLabelText(/Topic tags/), { target: { value: "night market, chase" } })
    await press("Save category and tags")
    await press("Submit for review")
    await waitFor(() => expect(actions.at(-1)?.action).toBe("submit"))
    expect(patches.at(-1)).toMatchObject({
      scenes: ["visit", "story"],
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
    await press("Reference check")
    expect(await screen.findByText("Approved")).toBeVisible()
    await press("Choose source")
    const replacement = new File(["new"], "different.mp4", { type: "video/mp4" })
    fireEvent.change(screen.getByLabelText("Source video"), { target: { files: [replacement] } })
    await waitFor(() =>
      expect(upload).toHaveBeenCalledWith(workshopSession, replacement, expect.any(Function)),
    )
    // Generating now saves the replacement first, which asks before clearing the old reference.
    await press("Regenerate reference with Wan 3.0")
    expect(await screen.findByText(/will clear this draft’s whitebox/)).toBeVisible()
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
