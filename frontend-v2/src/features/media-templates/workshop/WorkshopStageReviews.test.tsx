import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import { type ReactNode } from "react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { OriginalSoundtrackSetting } from "./OriginalSoundtrackSetting"
import { PublishStage } from "./PublishStage"
import { RulesStage } from "./RulesStage"
import { SamplesStage } from "./SamplesStage"
import { SourceStage } from "./SourceStage"
import { VoiceReferenceStage } from "./VoiceReferenceStage"
import type { Draft, DraftPatch, Sample, SamplePlan } from "./api"

const plans: SamplePlan[] = [
  {
    id: "a",
    idea: "First story",
    prompt: "A scene",
    mapping: {},
    spoken_lines: [{ speaker: "hero", text: "Meet me by the sea" }],
  },
  { id: "b", idea: "Second story", prompt: "Another scene", mapping: {}, spoken_lines: [], no_speech: true },
]
const samples: Sample[] = plans.map(({ id }) => ({
  sample_id: id,
  status: "completed",
  job_id: `job-${id}`,
  asset_id: `asset-${id}`,
  media_url: "https://media.invalid/sample.mp4",
  approved: true,
  dialogue_matches: true,
}))
const draft: Draft = {
  id: "draft",
  session_id: "session",
  revision: 3,
  status: "draft",
  title: "Market stories",
  source_asset_id: "source",
  start_sec: 0,
  duration_sec: 15,
  aspect_ratio: "16:9",
  whitebox_prompt: "A white model",
  whitebox: { asset_id: "whitebox", status: "completed", approved: true },
  rules: {
    action: "Walk through the market",
    core: "A short trip",
    scope: "general",
    skeleton: [{ key: "walk", fact: "Keep walking", physical: "" }],
    speech: [],
    directions: [],
    industry_hints: {},
    needs: { hero_image: "optional", product_image: "optional" },
  },
  sample_plans: plans,
  samples,
  scene: "story",
  industries: [],
  tags: [],
}

function mount(ui: ReactNode) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/categories")) {
        return Response.json({
          entries: [{ id: "video", label: "Video", scenes: [{ id: "story", label: "Story" }] }],
          industries: [
            { id: "food", label: "Food" },
            { id: "beauty", label: "Beauty" },
            { id: "retail", label: "Retail" },
          ],
        })
      }
      return new Response(null, { status: 404 })
    }),
  )
  return render(
    <I18nextProvider i18n={i18n}>
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        {ui}
      </QueryClientProvider>
    </I18nextProvider>,
  )
}

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe("Workshop voice reference", () => {
  it("checks the extract window and confirms before clearing reviewed samples", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    mount(<VoiceReferenceStage draft={draft} busy={false} save={save} upload={vi.fn()} />)
    expect(screen.getByText(/permission to use this voice/)).toBeVisible()
    fireEvent.change(screen.getByRole("combobox", { name: "Voice source" }), { target: { value: "source" } })
    const submit = screen.getByRole("button", { name: "Save voice reference" })
    const duration = screen.getByRole("spinbutton", { name: "Duration (seconds)" })
    fireEvent.change(duration, { target: { value: 16 } })
    expect(submit).toBeDisabled()
    fireEvent.change(duration, { target: { value: 5 } })
    fireEvent.click(submit)
    const dialog = within(screen.getByRole("dialog", { name: "Clear existing results?" }))
    expect(dialog.getByText(/will clear generated samples/)).toBeVisible()
    fireEvent.click(dialog.getByRole("button", { name: "Keep existing results" }))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(submit)
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith({ voice_reference: { kind: "source", start_sec: 0, duration_sec: 5 } })
  })
})

describe("Workshop review and existing results", () => {
  it("starts at 15-second cuts and saves a moved cut point whose segments stay 4 to 15 seconds", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const run = vi.fn()
    const clean = { ...draft, whitebox: null, rules: null, samples: [] }
    mount(
      <SourceStage
        draft={clean}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={run}
        upload={vi.fn()}
        part="source"
      />,
    )
    const lengths = screen.getByRole("spinbutton", { name: "Template length (sec)" })
    fireEvent.change(lengths, { target: { value: "17" } })
    expect(screen.getByRole("button", { name: /save source/i })).toBeDisabled()
    fireEvent.change(lengths, { target: { value: "28" } })
    expect(screen.getByRole("spinbutton", { name: "Segment 2 cut point (s)" })).toHaveValue(15)
    fireEvent.change(lengths, { target: { value: "30" } })
    expect(screen.getByRole("spinbutton", { name: "Segment 2 cut point (s)" })).toHaveValue(15)
    fireEvent.change(lengths, { target: { value: "28" } })
    const cut = screen.getByRole("spinbutton", { name: "Segment 2 cut point (s)" })
    fireEvent.change(cut, { target: { value: "18.25" } })
    expect(screen.getByRole("button", { name: /save source/i })).toBeDisabled()
    fireEvent.change(cut, { target: { value: "13" } })
    fireEvent.click(screen.getByRole("button", { name: /save source/i }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ duration_sec: 28, segment_starts: [0, 13] }))
  })

  it("opens rules only after all references are approved and saves per-segment details", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const long = {
      ...draft,
      duration_sec: 30,
      whiteboxes: [draft.whitebox ?? null, null],
      rules: null,
      samples: [],
      sample_plans: [],
    }
    const props = { busy: false, commit: vi.fn(), current: true, save, run: vi.fn() }
    const view = mount(<RulesStage draft={long} {...props} />)
    expect(screen.getByRole("button", { name: "Save rules" })).toBeDisabled()
    view.rerender(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <RulesStage
            draft={{ ...long, whiteboxes: [draft.whitebox ?? null, draft.whitebox ?? null] }}
            {...props}
          />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.change(screen.getByRole("textbox", { name: "Core story structure" }), {
      target: { value: "Run and stop" },
    })
    fireEvent.change(screen.getByRole("textbox", { name: /^Detail$/ }), {
      target: { value: "Stop suddenly" },
    })
    fireEvent.change(screen.getByRole("combobox", { name: "Applies to" }), { target: { value: "2" } })
    const first = within(screen.getByRole("group", { name: "Segment 1" }))
    const second = within(screen.getByRole("group", { name: "Segment 2" }))
    fireEvent.change(first.getByRole("textbox", { name: "Action and camera movement" }), {
      target: { value: "Run" },
    })
    fireEvent.change(second.getByRole("textbox", { name: "Action and camera movement" }), {
      target: { value: "Stop" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }))
    expect(save.mock.lastCall?.[0].rules).toMatchObject({
      segments: [
        { action: "Run", speech: [] },
        { action: "Stop", speech: [] },
      ],
      skeleton: [{ key: "k1", fact: "Stop suddenly", segment: 2 }],
    })
  })

  it("uses one shared continuity description and scopes sample mappings to their segments", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const long: Draft = {
      ...draft,
      duration_sec: 30,
      whiteboxes: [draft.whitebox ?? null, draft.whitebox ?? null],
      rules: { ...draft.rules!, skeleton: [{ ...draft.rules!.skeleton[0], segment: 2 }] },
      sample_plans: [
        {
          ...plans[1],
          continuity: "Same jacket, same courtyard",
          segments: [
            { prompt: "Enter", mapping: {}, spoken_lines: [], no_speech: true },
            { prompt: "Exit", mapping: { walk: "Leave" }, spoken_lines: [], no_speech: true },
          ],
          no_speech: false,
        },
      ],
      samples: [],
    }
    mount(
      <SamplesStage
        draft={long}
        busy={false}
        commit={vi.fn()}
        save={save}
        run={vi.fn()}
        current
        upload={vi.fn()}
        select={vi.fn()}
      />,
    )
    const first = within(screen.getByRole("group", { name: "Segment 1" }))
    const second = within(screen.getByRole("group", { name: "Segment 2" }))
    expect(first.queryByRole("textbox", { name: "Keep walking" })).toBeNull()
    expect(second.getByRole("textbox", { name: "Keep walking" })).toHaveValue("Leave")
    fireEvent.change(first.getByRole("textbox", { name: "H3 sample prompt" }), {
      target: { value: "Open the gate" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save sample plans" }))
    expect(save.mock.lastCall?.[0].sample_plans?.[0]).toMatchObject({
      continuity: "Same jacket, same courtyard",
      segments: [
        { prompt: "Open the gate", mapping: {} },
        { prompt: "Exit", mapping: { walk: "Leave" } },
      ],
    })
  })

  it("remakes one segment of a finished segmented sample on its own", () => {
    const run = vi.fn()
    const segmented: SamplePlan = {
      ...plans[1],
      continuity: "Same jacket, same courtyard",
      segments: [
        { prompt: "Enter", mapping: {}, spoken_lines: [], no_speech: true },
        { prompt: "Exit", mapping: { walk: "Leave" }, spoken_lines: [], no_speech: true },
      ],
      no_speech: false,
    }
    const long: Draft = {
      ...draft,
      duration_sec: 30,
      whiteboxes: [draft.whitebox ?? null, draft.whitebox ?? null],
      rules: { ...draft.rules!, skeleton: [{ ...draft.rules!.skeleton[0], segment: 2 }] },
      sample_plans: [segmented],
      samples: [
        {
          ...samples[1],
          status: "completed",
          approved: false,
          segments_kept: true,
          submitted: [
            {
              segment: 2,
              job_id: "video_2",
              model: "Metaso-MiniMax-H3",
              prompt: "<Picture 1> the courier\nLeave the yard",
              duration: 15,
              inputs: [
                {
                  role: "reference_video",
                  asset_id: "box-2",
                  mime: "video/mp4",
                  media_url: "https://media.invalid/box-2.mp4",
                },
              ],
            },
          ],
          parts: [
            { segment: 1, status: "completed" },
            { segment: 2, status: "completed" },
          ],
        },
      ],
    }
    mount(
      <SamplesStage
        draft={long}
        busy={false}
        commit={vi.fn()}
        save={vi.fn()}
        run={run}
        current
        upload={vi.fn()}
        selected={segmented.id}
        select={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByRole("button", { name: "Remake segment 2 only" }))
    expect(run).toHaveBeenCalledWith({ action: "start_sample", sample_id: segmented.id, segment: 2 })
    expect(screen.getByRole("button", { name: "Remake segment 1 only" })).toBeEnabled()
    const sent = within(screen.getByRole("region", { name: "Segment 2" }))
    expect(sent.getByText(/Leave the yard/)).toBeInTheDocument()
    expect(sent.getByText("Reference video (whitebox)")).toBeInTheDocument()
  })

  it("adds two details with distinct hidden keys and shows the same details after reloading", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const newDraft = { ...draft, rules: null, sample_plans: [], samples: [] }
    const props = { busy: false, save, run: vi.fn(), commit: vi.fn(), current: true }
    const view = mount(<RulesStage draft={newDraft} {...props} />)

    fireEvent.change(screen.getByRole("textbox", { name: "Action and camera movement" }), {
      target: { value: "Walk through the market" },
    })
    fireEvent.change(screen.getByRole("textbox", { name: "Core story structure" }), {
      target: { value: "A short trip" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Add a detail" }))
    const [first, second] = screen.getAllByRole("textbox", { name: /^Detail$/ })
    fireEvent.change(first, { target: { value: "Keep the camera at eye level" } })
    fireEvent.change(second, { target: { value: "Set the bag down at the end" } })
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }))

    const savedRules = save.mock.lastCall?.[0].rules
    expect(savedRules?.skeleton).toEqual([
      { key: "k1", fact: "Keep the camera at eye level" },
      { key: "k2", fact: "Set the bag down at the end" },
    ])
    view.unmount()
    mount(<RulesStage draft={{ ...newDraft, rules: savedRules }} {...props} />)
    expect(screen.getByDisplayValue("Keep the camera at eye level")).toBeVisible()
    expect(screen.getByDisplayValue("Set the bag down at the end")).toBeVisible()
    expect(screen.queryByRole("textbox", { name: "Beat key" })).toBeNull()
    expect(screen.queryByDisplayValue(/^k[12]$/)).toBeNull()
  })

  it("preserves existing point keys and reserves keys that are still used by sample mappings", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const olderDraft = {
      ...draft,
      sample_plans: [{ ...plans[0], mapping: { walk: "Cross the courtyard", k1: "Earlier detail" } }],
    }
    mount(<RulesStage draft={olderDraft} busy={false} commit={vi.fn()} current save={save} run={vi.fn()} />)
    fireEvent.change(screen.getByRole("textbox", { name: /^Detail$/ }), {
      target: { value: "Keep walking across the frame" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Add a detail" }))
    fireEvent.change(screen.getAllByRole("textbox", { name: /^Detail$/ })[1], {
      target: { value: "Pause at the end" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }))
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))

    expect(save.mock.lastCall?.[0].rules?.skeleton).toEqual([
      { key: "walk", fact: "Keep walking across the frame" },
      { key: "k2", fact: "Pause at the end" },
    ])
    expect(save.mock.lastCall?.[0]).not.toHaveProperty("sample_plans")
  })

  it("keeps two reviewed samples on an equivalent save and confirms before changing rules", () => {
    const save = vi.fn().mockResolvedValue(true)
    mount(<RulesStage draft={draft} busy={false} commit={vi.fn()} current save={save} run={vi.fn()} />)
    const saveRules = screen.getByRole("button", { name: "Save rules" })
    fireEvent.click(saveRules)
    const core = screen.getByRole("textbox", { name: "Core story structure" })
    fireEvent.change(core, { target: { value: " A short trip " } })
    fireEvent.click(saveRules)
    expect(save).not.toHaveBeenCalled()
    expect(screen.queryByRole("dialog")).toBeNull()

    fireEvent.change(core, { target: { value: "A new story" } })
    fireEvent.click(saveRules)
    let dialog = within(screen.getByRole("dialog", { name: "Clear existing results?" }))
    expect(dialog.getByText(/including approved samples/)).toBeVisible()
    fireEvent.click(dialog.getByRole("button", { name: "Keep existing results" }))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(saveRules)
    dialog = within(screen.getByRole("dialog"))
    fireEvent.click(dialog.getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith({ rules: expect.objectContaining({ core: "A new story" }) })
  })

  it("saves a step when the footer moves on, and stays put when the save needs a decision", async () => {
    const save = vi.fn().mockResolvedValue(true)
    let saveAndContinue: (() => Promise<boolean> | boolean) | null = null
    const commit = (next: (() => Promise<boolean> | boolean) | null) => {
      saveAndContinue = next ?? saveAndContinue
    }
    const view = mount(
      <RulesStage
        draft={{ ...draft, samples: [] }}
        busy={false}
        commit={commit}
        current
        save={save}
        run={vi.fn()}
      />,
    )
    expect(await saveAndContinue!()).toBe(true)
    expect(save).not.toHaveBeenCalled()
    fireEvent.change(screen.getByRole("textbox", { name: "Core story structure" }), {
      target: { value: "A new story" },
    })
    expect(await saveAndContinue!()).toBe(true)
    expect(save).toHaveBeenCalledWith({ rules: expect.objectContaining({ core: "A new story" }) })
    view.unmount()

    save.mockClear()
    mount(<RulesStage draft={draft} busy={false} commit={commit} current save={save} run={vi.fn()} />)
    fireEvent.change(screen.getByRole("textbox", { name: "Core story structure" }), {
      target: { value: "Another story" },
    })
    expect(await saveAndContinue!()).toBe(false)
    expect(save).not.toHaveBeenCalled()
    expect(await screen.findByRole("dialog", { name: "Clear existing results?" })).toBeVisible()
  })

  it("removes a sample from its tab, down to none, and still offers to save", () => {
    const save = vi.fn().mockResolvedValue(true)
    mount(
      <SamplesStage
        select={vi.fn()}
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={vi.fn()}
        upload={vi.fn()}
      />,
    )
    const count = draft.sample_plans.length
    expect(screen.getAllByRole("tab")).toHaveLength(count)
    for (let left = count; left > 0; left -= 1) {
      fireEvent.click(screen.getByRole("button", { name: "Remove sample 1" }))
      expect(screen.queryAllByRole("tab")).toHaveLength(left - 1)
    }
    fireEvent.click(screen.getByRole("button", { name: "Save sample plans" }))
    expect(save).toHaveBeenCalledWith({ sample_plans: [] })
  })

  it("confirms before redrafting or changing source settings with existing results", () => {
    const run = vi.fn()
    const save = vi.fn().mockResolvedValue(true)
    const view = mount(
      <RulesStage draft={draft} busy={false} commit={vi.fn()} current save={save} run={run} />,
    )
    fireEvent.click(
      screen.getByRole("button", { name: /^(Redraft|Redraft rules|Generate a new rules draft)/i }),
    )
    expect(run).not.toHaveBeenCalled()
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))
    expect(run).toHaveBeenCalledWith({ action: "draft_rules" })
    view.unmount()

    mount(
      <SourceStage
        part="source"
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={run}
        upload={vi.fn()}
      />,
    )
    const saveSource = screen.getByRole("button", { name: "Save source settings" })
    expect(saveSource).toBeDisabled()
    fireEvent.change(screen.getByDisplayValue("A white model"), { target: { value: "Use plain models" } })
    fireEvent.click(saveSource)
    expect(save).not.toHaveBeenCalled()
    const dialog = within(screen.getByRole("dialog"))
    expect(dialog.getByText(/whitebox, adaptation rules, and generated samples/)).toBeVisible()
    fireEvent.click(dialog.getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ whitebox_prompt: "Use plain models" }))
  })

  it("defaults to quiet motion references and confirms before changing the source audio setting", () => {
    const save = vi.fn().mockResolvedValue(true)
    mount(
      <SourceStage
        part="source"
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={vi.fn()}
        upload={vi.fn()}
      />,
    )
    const keepAudio = screen.getByRole("checkbox", { name: "Keep original audio" })
    expect(keepAudio).not.toBeChecked()
    expect(keepAudio).toHaveAccessibleDescription(/cause a bystander to say a line/)
    fireEvent.click(keepAudio)
    fireEvent.click(screen.getByRole("button", { name: "Save source settings" }))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ retain_source_audio: true }))
  })

  it("saves unsaved source settings, after confirming, before regenerating", () => {
    const save = vi.fn().mockResolvedValue(true)
    const run = vi.fn()
    mount(
      <SourceStage
        part="source"
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={run}
        upload={vi.fn()}
      />,
    )
    fireEvent.change(screen.getByLabelText(/Whitebox model/), { target: { value: "Metaso-MiniMax-H3" } })
    fireEvent.click(screen.getByRole("button", { name: "Regenerate reference with H3" }))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ whitebox_model: "Metaso-MiniMax-H3" }), {
      action: "start_whitebox",
    })
    expect(run).not.toHaveBeenCalled()
  })

  it.each([false, true])(
    "checks the expected audio track when reviewing a reference (audio=%s)",
    (hasAudio) => {
      const run = vi.fn()
      mount(
        <SourceStage
          part="whitebox"
          draft={{
            ...draft,
            retain_source_audio: true,
            whitebox: {
              asset_id: "whitebox",
              status: "completed",
              media_url: "https://media.invalid/whitebox.mp4",
              retain_source_audio: true,
              facts: {
                duration_sec: 15,
                duration_matches: true,
                ratio_matches: true,
                has_audio: hasAudio,
                has_subtitles: false,
                has_text: false,
              },
            },
          }}
          busy={false}
          commit={vi.fn()}
          current
          save={vi.fn()}
          run={run}
          upload={vi.fn()}
        />,
      )
      const reviewed = screen.getByRole("checkbox", { name: /I reviewed the reference/ })
      const approve = screen.getByRole("button", { name: "Approve" })
      expect(approve).toBeDisabled()
      if (hasAudio) {
        expect(screen.getByText(/audio track present/i)).toBeVisible()
        fireEvent.click(reviewed)
        fireEvent.click(approve)
        expect(run).toHaveBeenCalledWith({ action: "review_whitebox", approved: true })
      } else {
        expect(screen.getByRole("alert")).toHaveTextContent(/check duration/i)
        expect(reviewed).toBeDisabled()
        expect(run).not.toHaveBeenCalled()
      }
    },
  )

  it("shows how to proceed if retaining audio fails because the original has no track", () => {
    mount(
      <SourceStage
        part="whitebox"
        draft={{
          ...draft,
          retain_source_audio: true,
          whitebox: {
            status: "failed",
            error: "原片没有音轨，请关闭保留原片声音或上传有声原片。",
          },
        }}
        busy={false}
        commit={vi.fn()}
        current
        save={vi.fn()}
        run={vi.fn()}
        upload={vi.fn()}
      />,
    )
    expect(
      screen.getByText(
        "The source has no audio track. Turn off Keep original audio or upload a source with sound.",
      ),
    ).toBeVisible()
  })

  it.each([
    { index: 0, expected: "Meet me by the sea", actual: "Meet me by the see" },
    { index: 1, expected: "No dialogue", actual: "Background noise" },
  ])("requires an override reason for a mismatched result (sample $index)", ({ index, expected, actual }) => {
    const run = vi.fn()
    const reviewDraft = {
      ...draft,
      samples: samples.map((sample, offset) =>
        offset === index
          ? { ...sample, approved: false, dialogue_matches: false, transcript: actual }
          : sample,
      ),
    }
    mount(
      <SamplesStage
        select={vi.fn()}
        selected={reviewDraft.sample_plans[index].id}
        draft={reviewDraft}
        busy={false}
        commit={vi.fn()}
        current
        save={vi.fn()}
        run={run}
        upload={vi.fn()}
      />,
    )
    const area = within(screen.getByRole("article"))
    const comparison = within(area.getByText("Expected dialogue").parentElement!)
    expect(comparison.getByText(expected)).toBeVisible()
    expect(area.getByText(actual)).toBeVisible()
    fireEvent.click(area.getByRole("checkbox", { name: /watched/ }))
    const approve = area.getByRole("button", { name: "Approve manually" })
    expect(approve).toBeDisabled()
    fireEvent.change(area.getByRole("textbox", { name: /reason for manual approval/i }), {
      target: { value: "  " },
    })
    expect(approve).toBeDisabled()
    fireEvent.change(area.getByRole("textbox", { name: /reason for manual approval/i }), {
      target: { value: "Checked the audio" },
    })
    fireEvent.click(approve)
    expect(run).toHaveBeenCalledWith({
      action: "review_sample",
      sample_id: samples[index].sample_id,
      approved: true,
      override_reason: "Checked the audio",
    })
  })

  it("files the template under any number of industries, like the template library", async () => {
    const save = vi.fn()
    const view = mount(
      <PublishStage draft={draft} busy={false} commit={vi.fn()} current save={save} run={vi.fn()} />,
    )
    expect(await screen.findByRole("button", { name: "All industries" })).toHaveAttribute(
      "aria-pressed",
      "true",
    )
    fireEvent.click(await screen.findByRole("button", { name: "Food" }))
    fireEvent.click(screen.getByRole("button", { name: "Beauty" }))
    fireEvent.click(screen.getByRole("button", { name: "Save category and tags" }))
    expect(save).toHaveBeenCalledWith(expect.objectContaining({ industries: ["food", "beauty"] }))
    view.unmount()

    // A draft saved before this carried a single industry in the rules.
    const legacy = { ...draft, rules: { ...draft.rules!, scope: "food" } }
    const old = mount(
      <PublishStage draft={legacy} busy={false} commit={vi.fn()} current save={vi.fn()} run={vi.fn()} />,
    )
    expect(await screen.findByRole("button", { name: "Food" })).toHaveAttribute("aria-pressed", "true")
    old.unmount()

    mount(
      <PublishStage
        draft={{ ...draft, industries: ["obsolete"] }}
        busy={false}
        commit={vi.fn()}
        current
        save={vi.fn()}
        run={vi.fn()}
      />,
    )
    expect(await screen.findByRole("alert")).toHaveTextContent(/industry is no longer available/i)
  })

  it("lets each sample picture be uploaded, generated, or left to the video model", () => {
    const save = vi.fn().mockResolvedValue(true)
    mount(
      <SamplesStage
        select={vi.fn()}
        selected={draft.sample_plans[0].id}
        draft={draft}
        busy={false}
        commit={vi.fn()}
        current
        save={save}
        run={vi.fn()}
        upload={vi.fn()}
      />,
    )
    const [hero] = screen.getAllByRole("button", { name: "Leave to video model" })
    fireEvent.click(hero)
    expect(hero).toHaveAttribute("aria-pressed", "true")
    expect(screen.getByText(/No picture is sent/)).toBeVisible()
    fireEvent.click(screen.getByRole("button", { name: "Save sample plans" }))
    expect(save.mock.calls[0][0].sample_plans[0]).toMatchObject({
      hero_image_mode: "model",
      hero_image_id: null,
    })
  })

  it("lets a template list its own reference pictures: none, or several", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    const fresh = { ...draft, sample_plans: [], samples: [] }
    mount(<RulesStage draft={fresh} busy={false} commit={vi.fn()} current save={save} run={vi.fn()} />)
    fireEvent.click(screen.getByRole("button", { name: "Remove reference picture 1" }))
    fireEvent.click(screen.getByRole("button", { name: "Remove reference picture 1" }))
    expect(screen.getByText(/No reference pictures/)).toBeVisible()
    fireEvent.click(screen.getByRole("button", { name: "Add a reference picture" }))
    fireEvent.click(screen.getByRole("button", { name: "Add a reference picture" }))
    fireEvent.change(screen.getByRole("textbox", { name: "Name of reference picture 1" }), {
      target: { value: "Pursuer" },
    })
    fireEvent.change(screen.getByRole("textbox", { name: "Name of reference picture 2" }), {
      target: { value: "Second drink" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save rules" }))
    expect(save.mock.lastCall?.[0].rules).toMatchObject({
      needs: { image_1: "optional", image_2: "optional" },
      need_names: { image_1: "Pursuer", image_2: "Second drink" },
    })
  })
})

describe("Original soundtrack", () => {
  it.each([false, true])("uses manual review and blocks failed mixing, fallback %s", (fallback) => {
    const run = vi.fn()
    const sample = {
      ...samples[1],
      approved: false,
      transcript: "A song lyric",
      dialogue_matches: false,
      soundtrack_fallback: fallback,
    }
    mount(
      <SamplesStage
        draft={{ ...draft, use_original_soundtrack: true, sample_plans: [plans[1]], samples: [sample] }}
        busy={false}
        commit={vi.fn()}
        save={vi.fn()}
        run={run}
        current
        upload={vi.fn()}
        select={vi.fn()}
      />,
    )
    expect(screen.queryByRole("button", { name: /transcribe/i })).toBeNull()
    expect(screen.queryByText("A song lyric")).toBeNull()
    expect(
      screen.getByText(fallback ? /Sound replacement did not complete/ : /check that no one speaks/),
    ).toBeVisible()
    const approve = screen.getByRole("button", { name: /^Approve$/ })
    expect(approve).toBeDisabled()
    fireEvent.click(screen.getByRole("checkbox", { name: /watched/i }))
    if (fallback) {
      expect(approve).toBeDisabled()
    } else {
      fireEvent.click(approve)
      expect(run).toHaveBeenCalledWith({
        action: "review_sample",
        sample_id: sample.sample_id,
        approved: true,
      })
    }
  })

  it("defaults off, shows commercial-use guidance and confirms before clearing samples", () => {
    const save = vi.fn<(patch: DraftPatch) => Promise<boolean>>().mockResolvedValue(true)
    mount(<OriginalSoundtrackSetting draft={draft} busy={false} save={save} />)
    const toggle = screen.getByRole("checkbox", { name: "Use original sound in the finished video" })
    expect(toggle).not.toBeChecked()
    expect(toggle).toHaveAccessibleDescription(/commercial usage rights/)
    fireEvent.click(toggle)
    expect(save).not.toHaveBeenCalled()
    const dialog = screen.getByRole("dialog")
    expect(dialog).toHaveTextContent("Changing the original sound setting clears existing samples.")
    fireEvent.click(within(dialog).getByRole("button", { name: /keep/i }))
    expect(save).not.toHaveBeenCalled()
    fireEvent.click(toggle)
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Continue" }))
    expect(save).toHaveBeenCalledExactlyOnceWith({ use_original_soundtrack: true })
  })
})
