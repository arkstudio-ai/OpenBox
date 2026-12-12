import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import type { Draft, Rules } from "./api"
import { ChatPanel, useChatTarget } from "./ChatPanel"
import { RulesStage } from "./RulesStage"
import { SamplesStage } from "./SamplesStage"

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
})

const draft = { id: "mw_chat" } as Draft
const rules = { core: "Two models show the bags." } as Rules

function Form({ fill }: { fill: (rules: Rules) => void }) {
  useChatTarget("rules", { read: () => ({ core: "On screen" }), fill })
  return null
}

function mount(step: string, fill = vi.fn()) {
  render(
    <I18nextProvider i18n={i18n}>
      <QueryClientProvider client={new QueryClient()}>
        {step === "rules" && <Form fill={fill} />}
        <ChatPanel draft={draft} step={step} />
      </QueryClientProvider>
    </I18nextProvider>,
  )
  return fill
}

function say(text: string) {
  fireEvent.change(screen.getByRole("textbox", { name: "Message the AI assistant" }), {
    target: { value: text },
  })
  fireEvent.click(screen.getByRole("button", { name: "Send" }))
}

describe("Workshop chat", () => {
  it("keeps the whole conversation across turns and puts a suggestion into the form on request", async () => {
    const sent: { messages: unknown[]; on_screen: unknown; step: string; seen: string[] }[] = []
    const answers = [
      { reply: "Clothes or bags?", seen: ["whitebox"], heard: ["source", "demo.mp4"] },
      { reply: "Written for the bags.", rules },
    ]
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        expect(url).toMatch(/\/media-templates\/workshop\/mw_chat\/chat$|\/mw_chat\/chat$/)
        expect(url).not.toContain("function")
        sent.push(JSON.parse(String(init.body)))
        return Response.json(answers.shift())
      }),
    )
    const fill = mount("rules")
    say("Two models, no story")
    expect(await screen.findByText("Clothes or bags?")).toBeVisible()
    say("Bags. Fill it in")
    expect(await screen.findByText("Written for the bags.")).toBeVisible()
    expect(sent[1].messages).toEqual([
      { role: "user", content: "Two models, no story" },
      { role: "assistant", content: "Clothes or bags?" },
      { role: "user", content: "Bags. Fill it in" },
    ])
    expect(sent[1]).toMatchObject({
      step: "rules",
      on_screen: { core: "On screen" },
      seen: ["whitebox"],
      heard: ["source", "demo.mp4"],
    })
    expect(screen.getByText("Watched: whitebox")).toBeVisible()
    expect(screen.getByText("Listened to: original, demo.mp4".replace(", ", "、"))).toBeVisible()
    expect(fill).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Put into adaptation rules" }))
    expect(fill).toHaveBeenCalledWith(rules)
    expect(screen.getByText("Put in. Check it, then save.")).toBeVisible()
  })

  it("remembers the conversation after reopening and only fills the step it was written for", () => {
    localStorage.setItem(
      "workshop-chat:mw_chat",
      JSON.stringify([
        { role: "user", content: "Earlier request" },
        { role: "assistant", content: "Earlier answer", rules },
      ]),
    )
    mount("samples")
    expect(screen.getByText("Earlier request")).toBeVisible()
    expect(screen.getByRole("button", { name: "Put into adaptation rules" })).toBeDisabled()
    expect(screen.getByText("Go to the adaptation rules step to put this in.")).toBeVisible()
    fireEvent.click(screen.getByRole("button", { name: "Clear conversation" }))
    expect(screen.queryByText("Earlier request")).toBeNull()
  })

  it("does not claim a fill when the form on screen cannot take it", () => {
    localStorage.setItem(
      "workshop-chat:mw_chat",
      JSON.stringify([{ role: "assistant", content: "Written", rules }]),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <ChatPanel draft={draft} step="rules" />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    const put = screen.getByRole("button", { name: "Put into adaptation rules" })
    expect(put).toBeDisabled()
    fireEvent.click(put)
    expect(screen.getByText(/can't be edited right now/)).toBeVisible()
    expect(screen.queryByText("Put in. Check it, then save.")).toBeNull()
  })

  it("fills the rules of a template split into segments", () => {
    const box = { asset_id: "box", status: "completed", approved: true } as const
    const segmented = {
      id: "mw_chat",
      session_id: "s",
      revision: 2,
      status: "draft",
      title: "Two parts",
      source_asset_id: "source",
      start_sec: 0,
      duration_sec: 28,
      segment_starts: [0, 15],
      aspect_ratio: "9:16",
      whitebox_prompt: "Gray mannequins",
      whiteboxes: [box, box],
      sample_plans: [],
      samples: [],
      industries: [],
      tags: [],
    } as unknown as Draft
    localStorage.setItem(
      "workshop-chat:mw_chat",
      JSON.stringify([
        {
          role: "assistant",
          content: "Written",
          rules: {
            core: "Swap every dish for the merchant's own.",
            skeleton: [{ key: "k1", fact: "Each dish keeps its plate" }],
            segments: [
              { action: "", speech: [] },
              { action: "", speech: [] },
            ],
            action: "",
            speech: [],
            directions: [],
            industry_hints: {},
            needs: { hero_image: "optional", product_image: "optional" },
            scope: "general",
          },
        },
      ]),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <RulesStage draft={segmented} busy={false} save={vi.fn()} run={vi.fn()} commit={vi.fn()} current />
          <ChatPanel draft={segmented} step="rules" />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Put into adaptation rules" }))
    expect(screen.getByLabelText("Core story structure")).toHaveValue(
      "Swap every dish for the merchant's own.",
    )
    expect(screen.getByDisplayValue("Each dish keeps its plate")).toBeVisible()
    // Only the block the assistant changed is marked; directions and examples stayed empty.
    expect(screen.getAllByText("Just filled by the model. Check it.")).toHaveLength(1)
  })

  it("puts every part the assistant decided into the form and marks each block it changed", () => {
    const box = { asset_id: "box", status: "completed", approved: true } as const
    const single = {
      id: "mw_chat",
      session_id: "s",
      revision: 2,
      status: "draft",
      title: "One part",
      source_asset_id: "source",
      start_sec: 0,
      duration_sec: 15,
      aspect_ratio: "9:16",
      whitebox_prompt: "Gray mannequins",
      whitebox: box,
      sample_plans: [],
      samples: [],
      industries: [],
      tags: [],
    } as unknown as Draft
    localStorage.setItem(
      "workshop-chat:mw_chat",
      JSON.stringify([
        {
          role: "assistant",
          content: "Written",
          rules: {
            core: "Keep the last dish.",
            skeleton: [{ key: "k1", fact: "The dish stays on the shoulder" }],
            action: "",
            speech: [{ from_sec: 1, to_sec: 4, speaker: "Waiter" }],
            directions: [{ name: "Reversal", example: "It was a gift all along" }],
            industry_hints: {},
            needs: { hero_image: "required", picture_1: "optional" },
            need_names: { hero_image: "Waiter", picture_1: "Signature dish" },
            scope: "general",
          },
        },
      ]),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <RulesStage draft={single} busy={false} save={vi.fn()} run={vi.fn()} commit={vi.fn()} current />
          <ChatPanel draft={single} step="rules" />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Put into adaptation rules" }))
    expect(screen.getByDisplayValue("Reversal")).toBeVisible()
    expect(screen.getByDisplayValue("Signature dish")).toBeVisible()
    expect(screen.getAllByDisplayValue("Waiter")).toHaveLength(2) // the picture name and the speaker
    expect(screen.getAllByText("Just filled by the model. Check it.")).toHaveLength(3)
  })

  it("sends attached files with the message and shows them in the conversation", async () => {
    const sent: { messages: { attachments?: string[] }[] }[] = []
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        sent.push(JSON.parse(String(init.body)))
        return Response.json({ reply: "Saw the photo." })
      }),
    )
    const upload = vi.fn().mockResolvedValue("asset-photo")
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <ChatPanel draft={draft} step="samples" upload={upload} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    const photo = new File(["png"], "dish.png", { type: "image/png" })
    fireEvent.change(screen.getByLabelText(/Attach files for the assistant/), { target: { files: [photo] } })
    expect(await screen.findByText("dish.png")).toBeVisible()
    say("Use this dish")
    expect(await screen.findByText("Saw the photo.")).toBeVisible()
    expect(sent[0].messages).toEqual([
      { role: "user", content: "Use this dish", attachments: ["asset-photo"] },
    ])
    expect(screen.getByText("Files: dish.png")).toBeVisible()
    await waitFor(() => expect(screen.queryByRole("list", { name: "Files to send" })).toBeNull())
  })

  it("fills a segmented sample part by part", () => {
    const box = { asset_id: "box", status: "completed", approved: true } as const
    const segmented = {
      id: "mw_chat",
      session_id: "s",
      revision: 2,
      status: "draft",
      title: "Two parts",
      source_asset_id: "source",
      start_sec: 0,
      duration_sec: 28,
      segment_starts: [0, 15],
      aspect_ratio: "9:16",
      whitebox_prompt: "Gray mannequins",
      whiteboxes: [box, box],
      rules: {
        core: "Carry it",
        skeleton: [{ key: "k1", fact: "Carries a tray" }],
        segments: [
          { action: "", speech: [] },
          { action: "", speech: [] },
        ],
        action: "",
        speech: [],
        directions: [],
        industry_hints: {},
        needs: {},
        scope: "general",
      },
      sample_plans: [],
      samples: [],
      industries: [],
      tags: [],
    } as unknown as Draft
    const part = (prompt: string) => ({ prompt, mapping: { k1: "tray" }, spoken_lines: [], no_speech: true })
    localStorage.setItem(
      "workshop-chat:mw_chat",
      JSON.stringify([
        {
          role: "assistant",
          content: "Written",
          sample: {
            idea: "Tray relay",
            continuity: "A waiter in a white shirt, in a noodle shop.",
            prompt: "",
            mapping: {},
            spoken_lines: [],
            no_speech: false,
            segments: [part("First part follows Video 1."), part("Second part follows Video 1.")],
          },
        },
      ]),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <SamplesStage
            draft={segmented}
            busy={false}
            save={vi.fn()}
            run={vi.fn()}
            commit={vi.fn()}
            current
            upload={vi.fn()}
            select={vi.fn()}
          />
          <ChatPanel draft={segmented} step="samples" />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Put into this sample" }))
    expect(screen.getByDisplayValue("A waiter in a white shirt, in a noodle shop.")).toBeVisible()
    expect(screen.getByDisplayValue("First part follows Video 1.")).toBeVisible()
    expect(screen.getByDisplayValue("Second part follows Video 1.")).toBeVisible()
  })

  it("takes a picture pasted into the message box", async () => {
    const sent: { messages: { attachments?: string[] }[] }[] = []
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init: RequestInit) => {
        sent.push(JSON.parse(String(init.body)))
        return Response.json({ reply: "Got the screenshot." })
      }),
    )
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:shot", revokeObjectURL: vi.fn() }))
    const upload = vi.fn().mockResolvedValue("asset-shot")
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <ChatPanel draft={draft} step="samples" upload={upload} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    const shot = new File(["png"], "image.png", { type: "image/png" })
    const box = screen.getByRole("textbox", { name: "Message the AI assistant" })
    fireEvent.paste(box, { clipboardData: { files: [shot], getData: () => "" } })
    expect(await screen.findByText(/^pasted-\d{6}\.png$/)).toBeVisible()
    expect(upload.mock.calls[0][0].name).toMatch(/^pasted-\d{6}\.png$/)
    expect(document.querySelector('img[src="blob:shot"]')).not.toBeNull()
    say("What is in it")
    expect(await screen.findByText("Got the screenshot.")).toBeVisible()
    expect(sent[0].messages[0].attachments).toEqual(["asset-shot"])
  })

  it("shows the lines it fills into a sample already on screen", () => {
    const box = { asset_id: "box", status: "completed", approved: true } as const
    const segment = { action: "", speech: [] }
    const said = (text: string) => [{ speaker: "hero", text }]
    const part = (prompt: string, line: string) => ({
      prompt,
      mapping: { k1: "tray" },
      spoken_lines: said(line),
      no_speech: false,
    })
    const segmented = {
      id: "mw_lines",
      session_id: "s",
      revision: 2,
      status: "draft",
      title: "Two parts",
      source_asset_id: "source",
      start_sec: 0,
      duration_sec: 28,
      segment_starts: [0, 15],
      aspect_ratio: "9:16",
      whitebox_prompt: "Gray mannequins",
      whiteboxes: [box, box],
      rules: {
        core: "Carry it",
        skeleton: [{ key: "k1", fact: "Carries a tray" }],
        segments: [segment, segment],
        action: "",
        speech: [],
        directions: [],
        industry_hints: {},
        needs: { product_image: "optional" },
        scope: "general",
      },
      sample_plans: [
        {
          id: "take",
          idea: "Old idea",
          continuity: "A waiter.",
          prompt: "",
          mapping: {},
          spoken_lines: [],
          no_speech: false,
          segments: [
            part("First part follows Video 1.", "Old one"),
            part("Second part follows Video 1.", "Old two"),
          ],
        },
      ],
      samples: [],
      industries: [],
      tags: [],
    } as unknown as Draft
    localStorage.setItem(
      "workshop-chat:mw_lines",
      JSON.stringify([
        {
          role: "assistant",
          content: "Now it talks",
          sample: {
            idea: "Talking relay",
            continuity: "A waiter.",
            prompt: "",
            mapping: {},
            spoken_lines: [],
            no_speech: false,
            segments: [
              part("First part follows Video 1.", "Welcome in"),
              part("Second part follows Video 1.", "Enjoy"),
            ],
            product_image_mode: "model",
            product_image_id: null,
          },
        },
      ]),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <SamplesStage
            draft={segmented}
            busy={false}
            save={vi.fn()}
            run={vi.fn()}
            commit={vi.fn()}
            current
            upload={vi.fn()}
            selected="take"
            select={vi.fn()}
          />
          <ChatPanel draft={segmented} step="samples" />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    expect(screen.getByDisplayValue("Old one")).toBeVisible()
    expect(screen.getByRole("button", { name: "Generate one" })).toHaveAttribute("aria-pressed", "true")
    fireEvent.click(screen.getByRole("button", { name: "Put into this sample" }))
    expect(screen.getByDisplayValue("Welcome in")).toBeVisible()
    expect(screen.getByDisplayValue("Enjoy")).toBeVisible()
    expect(screen.queryByDisplayValue("Old one")).toBeNull()
    // The picture the assistant chose is the one the form now shows.
    expect(screen.getByRole("button", { name: "Leave to video model" })).toHaveAttribute(
      "aria-pressed",
      "true",
    )
  })
})
