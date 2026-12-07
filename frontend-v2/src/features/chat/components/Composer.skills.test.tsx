import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { toast } from "@/shared/ui/Toast"
import { Composer, type ComposerDraft } from "./Composer"

vi.mock("react-i18next", async (load) => ({
  ...await load<typeof import("react-i18next")>(),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }),
}))
vi.mock("../api/mention", () => ({
  useSkills: () => ({ data: [{ name: "poster-maker" }, ...Array.from({ length: 33 }, (_, i) => ({ name: `skill-${i}` }))] }),
  useCommands: () => ({ data: [] }),
  useFileSearch: () => ({}),
}))
vi.mock("@/shared/api/http", async (load) => ({
  ...await load<typeof import("@/shared/api/http")>(),
  http: { get: async () => ({}) },
}))
vi.mock("@/shared/ui/Toast", () => ({ toast: vi.fn() }))

afterEach(cleanup)

it("sends only retained menu selections and restores the selection after a rejected send", async () => {
  const send = vi.fn().mockResolvedValue(undefined)
  render(<QueryClientProvider client={new QueryClient()}>
    <Composer assistant busy={false} onSubmit={send} />
  </QueryClientProvider>)
  const field = screen.getByRole("textbox")
  const type = (text: string) => fireEvent.change(field, { target: { value: text } })
  const press = (key: string) => fireEvent.keyDown(field, { key })
  const pick = () => { type("@poster"); press("Tab") }
  const chip = () => screen.getByRole("button", { name: /delete @skill:poster-maker/ })

  pick()
  pick()
  fireEvent.click(chip())
  type("Explain @skill:poster-maker ")
  press("Enter")
  expect(send.mock.calls[0][1].selectedSkills).toBeUndefined()

  send.mockRejectedValueOnce(new Error("offline"))
  pick()
  press("Enter")
  await waitFor(() => expect(chip()).toBeTruthy())
  press("Enter")
  expect(send.mock.calls.slice(1)).toEqual([
    ["@skill:poster-maker", expect.objectContaining({ selectedSkills: ["poster-maker"] })],
    ["@skill:poster-maker", expect.objectContaining({ selectedSkills: ["poster-maker"] })],
  ])
})

it("keeps a refused 33rd pick in the draft until a selection is removed", () => {
  const send = vi.fn().mockResolvedValue(undefined)
  render(<QueryClientProvider client={new QueryClient()}>
    <Composer assistant busy={false} onSubmit={send} />
  </QueryClientProvider>)
  const field = screen.getByRole("textbox") as HTMLTextAreaElement
  const type = (text: string) => fireEvent.change(field, { target: { value: text } })
  const press = (key: string) => fireEvent.keyDown(field, { key })
  const skills = Array.from({ length: 32 }, (_, i) => `skill-${i}`)
  for (const name of [...skills, skills[0]]) {
    type(`Keep this @${name}`)
    press("Tab")
  }
  expect(toast).not.toHaveBeenCalled()
  type("Keep this @skill-32")
  press("Tab")
  expect(toast).toHaveBeenCalledWith("info", "composer.skillSelectionLimit")
  expect(field.value).toBe("Keep this @skill-32")
  expect(screen.getAllByRole("button", { name: /delete @skill:/ })).toHaveLength(32)
  expect(screen.queryByRole("button", { name: /delete @skill:skill-32$/ })).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: /delete @skill:skill-0$/ }))
  press("Tab")
  expect(field.value).toBe("Keep this ")
  press("Enter")
  const kept = [...skills.slice(1), "skill-32"]
  expect(send).toHaveBeenCalledWith(
    [...kept.map((name) => `@skill:${name}`), "Keep this"].join(" "),
    expect.objectContaining({ selectedSkills: kept }),
  )
})

it("puts messages a Stop handed back in front of the typed text, with their skills and files", () => {
  const send = vi.fn().mockResolvedValue(undefined)
  const client = new QueryClient()
  const file = { id: "asset-1", name: "brief.png", mime: "image/png", size: 3, kind: "image",
    sandboxPath: "/workspace/uploads/brief.png", url: "https://oss.test/brief.png" }
  const view = (draft?: ComposerDraft) => <QueryClientProvider client={client}>
    <Composer assistant busy={false} onSubmit={send} draft={draft} />
  </QueryClientProvider>
  const { rerender } = render(view())
  const field = screen.getByRole("textbox") as HTMLTextAreaElement
  fireEvent.change(field, { target: { value: "Then check the weather" } })
  const text = "Make a poster\nUse red"
  rerender(view({ text, nonce: 1, restored: { text, selectedSkills: ["poster-maker"], attachments: [file] } }))
  expect(field.value).toBe("Make a poster\nUse red\nThen check the weather")
  expect(screen.getByRole("button", { name: /delete @skill:poster-maker/ })).toBeTruthy()
  fireEvent.keyDown(field, { key: "Enter" })
  expect(send).toHaveBeenCalledWith("@skill:poster-maker Make a poster\nUse red\nThen check the weather",
    expect.objectContaining({ attachments: ["asset-1"], selectedSkills: ["poster-maker"] }))
})
