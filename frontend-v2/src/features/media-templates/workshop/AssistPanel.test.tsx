import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { AssistPanel, RewriteButton, SuggestPublish } from "./AssistPanel"

beforeAll(async () => {
  await i18n.changeLanguage("en-US")
  await i18n.loadNamespaces(["skills", "errors"])
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe("Workshop assist", () => {
  it("lists options for a description and fills the form with the picked one", async () => {
    const sent: unknown[] = []
    const option = { title: "Last one", summary: "The hero guards the last item." }
    const sample = {
      idea: "Tray chase",
      prompt: "p",
      mapping: { k1: "tray" },
      spoken_lines: [],
      no_speech: true,
    }
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        const body = JSON.parse(String(init?.body))
        sent.push(body)
        if (sent.length === 3) {
          return Response.json(
            {
              detail: { code: "MOTION_WORKSHOP_ASSIST", message: "模型暂时没有返回结果，请重试或手动填写。" },
            },
            { status: 502 },
          )
        }
        return Response.json(
          body.choice ? { sample } : { options: [option, { title: "Seat", summary: "…" }] },
        )
      }),
    )
    const fill = vi.fn()
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <AssistPanel draftId="mw_1" target="sample" fills={["Sample"]} disabled={false} fill={fill} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.change(screen.getByRole("textbox"), { target: { value: " a funny chase " } })
    fireEvent.click(screen.getByRole("button", { name: "Suggest 3 options" }))
    expect(await screen.findByText("The hero guards the last item.")).toBeVisible()
    expect(sent[0]).toEqual({ target: "sample", brief: "a funny chase" })
    fireEvent.click(screen.getAllByRole("button", { name: "Use this" })[0])
    await waitFor(() => expect(fill).toHaveBeenCalledWith(sample))
    expect(sent[1]).toEqual({ target: "sample", brief: "a funny chase", choice: option })
    expect(screen.queryByText("The hero guards the last item.")).toBeNull()

    fireEvent.click(screen.getByRole("button", { name: "Suggest 3 options" }))
    expect(await screen.findByRole("alert")).toHaveTextContent(/did not return a result/)
  })

  it("fills several picked samples at once, rewrites one part and suggests the classification", async () => {
    const sent: Record<string, unknown>[] = []
    const options = ["A", "B", "C"].map((title) => ({ title, summary: `${title} summary` }))
    const publish = {
      title: "Run",
      scenes: ["story"],
      industries: [],
      handheld_shape: "long",
      tags: ["chase"],
    }
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: string, init?: RequestInit) => {
        const body = JSON.parse(String(init?.body))
        sent.push(body)
        if (body.target === "publish") return Response.json({ publish })
        if (body.target === "rewrite") return Response.json({ text: "shorter" })
        if (!body.choice) return Response.json({ options })
        const sample = {
          idea: body.choice.title,
          prompt: "p",
          mapping: {},
          spoken_lines: [],
          no_speech: true,
        }
        return Response.json({ sample })
      }),
    )
    const fill = vi.fn()
    const apply = vi.fn()
    const classify = vi.fn()
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <AssistPanel
            draftId="mw_1"
            target="sample"
            fills={["Sample"]}
            disabled={false}
            fill={fill}
            many={2}
          />
          <RewriteButton draftId="mw_1" part="core" current="old core" disabled={false} apply={apply} />
          <SuggestPublish draftId="mw_1" disabled={false} apply={classify} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Suggest 3 options" }))
    await screen.findByText("A summary")
    const fillPicked = () => screen.getByRole("button", { name: /Fill in the \d picked/ })
    expect(fillPicked()).toBeDisabled()
    for (const button of screen.getAllByRole("button", { name: "Pick this" })) fireEvent.click(button)
    // Only as many as there is room for: the earliest pick gives way.
    expect(screen.getAllByRole("button", { name: "Picked" })).toHaveLength(2)
    fireEvent.click(fillPicked())
    await waitFor(() => expect(fill).toHaveBeenCalledTimes(2))
    expect(fill.mock.calls.map(([sample]) => sample.idea)).toEqual(["B", "C"])

    fireEvent.click(screen.getByRole("button", { name: "Rewrite with the model" }))
    fireEvent.change(screen.getByLabelText("What to change (optional)"), { target: { value: "shorter" } })
    fireEvent.click(screen.getByRole("button", { name: "Rewrite" }))
    await waitFor(() => expect(apply).toHaveBeenCalledWith("shorter"))
    expect(sent.at(-1)).toEqual({ target: "rewrite", part: "core", brief: "shorter", text: "old core" })

    fireEvent.click(screen.getByRole("button", { name: "Suggest a name and classification" }))
    await waitFor(() => expect(classify).toHaveBeenCalledWith(publish))
  })

  it("says what it is waiting for while the model works", async () => {
    let answer: (value: Response) => void = () => {}
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>((resolve) => (answer = resolve))),
    )
    render(
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={new QueryClient()}>
          <AssistPanel draftId="mw_1" target="rules" fills={["Must keep"]} disabled={false} fill={vi.fn()} />
        </QueryClientProvider>
      </I18nextProvider>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Suggest 3 options" }))
    expect(await screen.findByText(/working out 3 options.*10–20 seconds/)).toBeVisible()
    expect(screen.getByText(/s so far/)).toBeVisible()
    expect(screen.getByRole("button", { name: /Thinking/ })).toBeDisabled()
    answer(Response.json({ options: [{ title: "A", summary: "A summary" }] }))
    await screen.findByText("A summary")
    expect(screen.queryByText(/working out 3 options/)).toBeNull()
  })
})
