import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import type { Draft, Rules } from "./api"
import { ChatPanel, useChatTarget } from "./ChatPanel"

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
      { reply: "Clothes or bags?", seen: ["whitebox"] },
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
    expect(sent[1]).toMatchObject({ step: "rules", on_screen: { core: "On screen" }, seen: ["whitebox"] })
    expect(screen.getByText("Watched: whitebox")).toBeVisible()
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
})
