import "@testing-library/jest-dom/vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { I18nextProvider } from "react-i18next"
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest"
import i18n from "@/shared/i18n"
import { AssistPanel } from "./AssistPanel"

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
          <AssistPanel draftId="mw_1" target="sample" disabled={false} fill={fill} />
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
})
