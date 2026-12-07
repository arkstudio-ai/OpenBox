import { afterEach, describe, expect, it, vi } from "vitest"
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react"
import type { FilePart } from "@/shared/types/api"
import type { ArtifactGroup } from "../lib/content-view"
import { buildAssistantContentView } from "../lib/content-view"
import { MediaTemplateComposer } from "../lib/media-template-composer"
import type { MessageWithParts } from "@/shared/types/api"
import directTranscript from "../lib/__fixtures__/direct-video-messages.json"
import standaloneTranscript from "../lib/__fixtures__/standalone-video-messages.json"
import { ProductionResults, ResultArtifacts } from "./ResultArtifacts"

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string, vars?: { count?: number; number?: number }) =>
      key === "artifacts.segmentCollection"
        ? `Segments · ${vars?.count}`
        : key === "artifacts.productionCount"
          ? `${vars?.count} works`
        : key === "artifacts.segment"
          ? `Segment ${vars?.number}`
          : key,
  }),
}))
vi.mock("./AttachmentGallery", () => ({
  AttachmentGallery: ({ parts }: { parts: FilePart[] }) => (
    <div>
      {parts.map((p) => (
        <span key={p.id}>{p.path}</span>
      ))}
    </div>
  ),
}))

function group(
  id: string,
  artifactKind = "video_segment",
  overrides: Partial<ArtifactGroup> = {},
): ArtifactGroup {
  return {
    kind: "artifact",
    id,
    order: 0,
    artifactKind,
    role: artifactKind === "video_final" ? "final" : "intermediate",
    label: null,
    caption: null,
    ordinal: null,
    revision: null,
    metadata: {},
    sourceTool: null,
    parts: [{ type: "file", id, path: `${id}.mp4`, asset_id: id, mime_type: "video/mp4" }],
    ...overrides,
  }
}
const final = group("final", "video_final")

afterEach(cleanup)

describe("video result layout", () => {
  it("shows a forwarded image and video without source tools and links each project conversation", () => {
    const image = group("poster", "generated_image", {
      role: "result",
      parts: [{ type: "file", id: "poster", path: "poster.png", asset_id: "poster", mime_type: "image/png" }],
      metadata: {
        assistant_source: {
          project_name: "Poster project",
          title: "Make a poster",
          session_id: "poster-session",
        },
      },
    })
    const video = {
      ...final,
      metadata: {
        assistant_source: {
          project_name: "Video project",
          title: "Make a video",
          session_id: "video-session",
        },
      },
    }
    render(<ResultArtifacts groups={[image, video]} verification={null} />)
    expect(screen.getByText("poster.png")).toBeTruthy()
    expect(screen.getByText("final.mp4")).toBeTruthy()
    expect(screen.getByRole("link", { name: /Poster project · Make a poster/ }).getAttribute("href")).toBe(
      "/app/s/poster-session",
    )
    expect(screen.getByRole("link", { name: /Video project · Make a video/ }).getAttribute("href")).toBe(
      "/app/s/video-session",
    )
  })

  function resultFor(phase: "working" | "partial" | "failed") {
    const renderTool = (id: string, title: string, failed = false) => ({
      type: "tool", id: "render-" + id, tool: "video_render",
      status: failed ? "error" : "running",
      input: { production_id: id, title },
    })
    const file = (id: string, production: string, ordinal?: number) => ({
      type: "file", id, path: id + ".mp4", asset_id: id, mime_type: "video/mp4",
      relation: {
        kind: ordinal == null ? "video_final" : "video_segment",
        role: ordinal == null ? "final" : "intermediate",
        ordinal, metadata: { production_id: production },
      },
    })
    const message = {
      id: "m", role: "assistant", session_id: "s", created_at: "",
      parts: [
        renderTool("wide", "Landscape"),
        renderTool("tall", "Portrait", phase === "failed"),
        file("landscape-cut", "wide", 1),
        ...Array.from({ length: 60 }, (_, index) => file("portrait-" + (index + 1), "tall", index + 1)),
        ...(phase === "working" ? [] : [file("landscape-final", "wide")]),
      ],
    } as MessageWithParts
    return buildAssistantContentView([message], true).productionResults.productions
  }

  it("keeps the portrait sheet, page and search stable while landscape is delivered and portrait fails", () => {
    const { rerender } = render(<ProductionResults productions={resultFor("working")} />)
    const portrait = screen.getByRole("article", { name: "Portrait" })
    const landscape = screen.getByRole("article", { name: "Landscape" })
    expect(screen.queryByText("portrait-1.mp4")).toBeNull()
    fireEvent.click(within(portrait).getByRole("button", { name: /turnMaterials/ }))
    const sheet = screen.getByRole("dialog")
    expect(within(sheet).getByText("portrait-1.mp4")).toBeTruthy()
    expect(within(sheet).queryByText("portrait-9.mp4")).toBeNull()
    fireEvent.click(within(sheet).getByRole("button", { name: "artifacts.nextPage" }))
    expect(within(sheet).getByText("portrait-9.mp4")).toBeTruthy()
    expect(within(sheet).queryByText("landscape-cut.mp4")).toBeNull()

    rerender(<ProductionResults productions={resultFor("partial")} />)
    expect(screen.getByRole("article", { name: "Portrait" })).toBe(portrait)
    expect(screen.getByRole("article", { name: "Landscape" })).toBe(landscape)
    expect(within(landscape).getByText("landscape-final.mp4")).toBeTruthy()
    expect(within(sheet).getByText("9–16 / 60")).toBeTruthy()

    const search = within(sheet).getByRole("searchbox")
    fireEvent.change(search, { target: { value: "第 27 段" } })
    rerender(<ProductionResults productions={resultFor("failed")} />)
    expect(within(portrait).getByRole("status").textContent).toBe("artifacts.productionStatus.failed")
    expect(within(sheet).getByText("portrait-27.mp4")).toBeTruthy()
    expect(within(sheet).queryByText("portrait-28.mp4")).toBeNull()
    expect((search as HTMLInputElement).value).toBe("第 27 段")
  })

  it("keeps old unattached segments bounded and makes a proven shared video playable once delivered", () => {
    const messages = structuredClone(directTranscript) as MessageWithParts[]
    const project = (streaming: boolean) => buildAssistantContentView(messages, streaming).productionResults.productions
    const { rerender } = render(<ProductionResults productions={project(true)} />)
    const article = screen.getByRole("article")
    expect(within(article).queryByText(/\.mp4/)).toBeNull()
    rerender(<ProductionResults productions={project(false)} />)
    expect(screen.getByRole("article")).toBe(article)
    expect(within(article).getByText("/workspace/uploads/segment-video_fixture.mp4")).toBeTruthy()
    expect(within(article).getByRole("button", { name: /turnMaterials/ })).toHaveProperty("disabled", true)
  })

  it("shows independent delivered videos together and keeps their delivery details separate", () => {
    const messages = standaloneTranscript as MessageWithParts[]
    const delivered = buildAssistantContentView(messages.slice(0, 2), true).productionResults.productions
    const { rerender } = render(<ProductionResults productions={delivered} />)
    expect(screen.getByRole("article", { name: "Beach dog" })).toBeTruthy()

    const { productions } = buildAssistantContentView(messages, false).productionResults
    rerender(<ProductionResults productions={productions} />)
    const collection = screen.getByRole("region", { name: "artifacts.productionResults" })
    expect(within(collection).getByText("2 works")).toBeTruthy()
    expect(within(collection).getByText("beach.mp4")).toBeTruthy()
    expect(within(collection).getByText("park.mp4")).toBeTruthy()
    expect(within(collection).queryByRole("article")).toBeNull()
    expect(productions.map((result) => result.finals.flatMap((group) => group.parts.map((part) => part.id))))
      .toEqual([["beach-delivery"], ["park-delivery"]])
    expect(productions.every((result) => result.status === "delivered" && !result.materials.length)).toBe(true)

    fireEvent.click(within(collection).getByRole("button", { name: "artifacts.viewResults" }))
    const browser = screen.getByRole("dialog", { name: "artifacts.productionResults" })
    const beach = within(browser).getByRole("article", { name: "Beach dog" })
    expect(within(browser).getByRole("article", { name: "Park dog" })).toBeTruthy()
    fireEvent.click(within(beach).getByRole("button", { name: "artifacts.deliveryDetails" }))
    const details = screen.getByRole("dialog", { name: "artifacts.deliveryDetails" })
    expect(within(details).getByText("beach.mp4")).toBeTruthy()
    expect(within(details).queryByText("park.mp4")).toBeNull()
  })

  const toggle = () => screen.queryByRole("button", { name: /Segments/ })

  it("shows a legacy standalone asset only once while preserving numbered source shots", () => {
    const legacy = group("legacy", "video_segment", { parts: final.parts })
    const { rerender } = render(<ResultArtifacts groups={[legacy, final]} verification={null} />)
    expect(toggle()).toBeNull()
    expect(screen.getAllByText("final.mp4")).toHaveLength(1)
    rerender(<ResultArtifacts groups={[{ ...legacy, ordinal: 1 }, final]} verification={null} />)
    expect(toggle()).toBeTruthy()
  })

  it("has no empty collection for a final-only response", () => {
    render(<ResultArtifacts groups={[final]} verification={null} />)
    expect(screen.queryByText(/Segments/)).toBeNull()
    expect(screen.getByText("final.mp4")).toBeTruthy()
  })
})

describe("ordinary result collection", () => {
  function resultForImages(count: number) {
    const message: MessageWithParts = {
      id: "assistant-images", created_at: "", session_id: "example", role: "assistant",
      parts: Array.from({ length: count }, (_, index) => {
        const id = `dog-${index + 1}`
        return {
          type: "file", id, path: `${id}.png`, asset_id: id, mime_type: "image/png",
          relation: { group_id: id, kind: "generated_image", role: "result", caption: `Image prompt ${index + 1}` },
        }
      }),
    }
    return buildAssistantContentView([message], false).productionResults.other
  }

  it("collects five independently generated images while retaining each prompt and template action", () => {
    const makeTemplate = vi.fn()
    render(
      <MediaTemplateComposer.Provider value={makeTemplate}>
        <ResultArtifacts groups={resultForImages(5)} verification={null} />
      </MediaTemplateComposer.Provider>,
    )
    const collection = screen.getByRole("region", { name: "artifacts.turnResults" })
    expect(within(collection).getAllByText(/dog-\d\.png/)).toHaveLength(5)
    expect(screen.queryByText(/Image prompt/)).toBeNull()
    fireEvent.click(within(collection).getByRole("button", { name: "artifacts.viewResults" }))
    const sheet = screen.getByRole("dialog", { name: "artifacts.turnResults" })
    expect(within(sheet).getAllByText(/dog-\d\.png/)).toHaveLength(5)
    fireEvent.change(within(sheet).getByRole("searchbox"), { target: { value: "dog-5" } })
    expect(within(sheet).getByText("dog-5.png")).toBeTruthy()
    expect(within(sheet).queryByText("dog-1.png")).toBeNull()
    expect(within(sheet).getByText(/Image prompt 5/)).toBeTruthy()
    fireEvent.click(within(sheet).getByRole("button", { name: "mediaTemplates.make" }))
    expect(makeTemplate).toHaveBeenCalledWith("dog-5")
  })

  it.each([[2, 2], [9, 5]])("previews %i results with a maximum of %i inline", (count, visible) => {
    render(<ResultArtifacts groups={resultForImages(count)} verification={null} />)
    const collection = screen.getByRole("region", { name: "artifacts.turnResults" })
    expect(within(collection).getAllByText(/dog-\d+\.png/)).toHaveLength(visible)
    expect(within(collection).getByRole("button", { name: "artifacts.viewResults" })).toBeTruthy()
  })

  it("keeps a single image and its prompt inline", () => {
    render(<ResultArtifacts groups={resultForImages(1)} verification={null} />)
    expect(screen.queryByRole("button", { name: "artifacts.viewResults" })).toBeNull()
    expect(screen.getByText("dog-1.png")).toBeTruthy()
    expect(screen.getByText(/Image prompt 1/)).toBeTruthy()
  })
})
