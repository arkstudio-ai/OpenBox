import { useEffect, useState } from "react"
import { createRoot } from "react-dom/client"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { ProductionResults, ResultArtifacts } from "../../src/features/chat/components/ResultArtifacts"
import { WorkLogTrace } from "../../src/features/chat/components/WorkLogTrace"
import { buildAssistantContentView } from "../../src/features/chat/lib/content-view"
import type { FilePart, MessageWithParts, ToolPart } from "../../src/shared/types/api"
import directTranscript from "../../src/features/chat/lib/__fixtures__/direct-video-messages.json"
import standaloneTranscript from "../../src/features/chat/lib/__fixtures__/standalone-video-messages.json"
import "../../src/styles/index.css"
import "../../src/shared/i18n"
import "../../src/shared/appearance/store"

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
const segment = (production: string, ordinal: number): FilePart => ({
  type: "file",
  id: `${production}-${ordinal}`,
  path: `${production}-${ordinal}.mp4`,
  asset_id: `${production}-${ordinal}`,
  mime_type: "video/mp4",
  relation: {
    kind: "video_segment", role: "intermediate", ordinal,
    metadata: { production_id: production },
  },
})
const shot = (id: string, asset: string, fingerprint: string, role: "evidence" | "result" = "evidence"): FilePart => ({
  type: "file", id, path: `${id}.png`, asset_id: asset, mime_type: "image/png",
  relation: {
    group_id: id, role, kind: role === "evidence" ? "computer_screenshot" : "shared_file",
    metadata: { content_fingerprint: fingerprint, ...(role === "result" ? { production_id: "landscape" } : {}) },
  },
})
const tool = (id: string, title: string, state: string): ToolPart => ({
  type: "tool", id: `render-${id}`, tool: "video_render",
  status: state === "failed" && id === "portrait" ? "error" : "running",
  input: { production_id: id, title },
})

function productionMessages(state: string): MessageWithParts[] {
  const parts: MessageWithParts["parts"] = [
    tool("landscape", "横版宣传片", state),
    tool("portrait", "竖版短片", state),
    { type: "text", id: "progress", channel: "commentary", text: "已准备分镜和参考素材。" },
    segment("landscape", 1),
    ...Array.from({ length: 60 }, (_, index) => segment("portrait", 60 - index)),
    shot("check-ice", "shot-ice", "ice"),
    shot("check-ice-copy", "shot-ice-copy", "ice"),
    shot("check-pour", "shot-pour", "pour"),
    shot("cover-check", "cover-copy", "cover"),
    shot("cover", "cover", "cover", "result"),
  ]
  if (state === "final" || state === "failed") {
    parts.push({
      type: "file", id: "final", path: "final.mp4", asset_id: "final", mime_type: "video/mp4",
      relation: { kind: "video_final", role: "final", label: "横版宣传片", metadata: { production_id: "landscape" } },
    })
  }
  return [{ id: "m", session_id: "s", role: "assistant", created_at: "", parts }]
}

function directMessages(state: string): MessageWithParts[] {
  const messages = structuredClone(directTranscript) as MessageWithParts[]
  if (state === "generating") return messages.slice(0, 1)
  if (state === "preview" || state === "failed") return messages.slice(0, 2)
  return messages
}

function imageMessages(count: number): MessageWithParts[] {
  return [{
    id: "image-reply", session_id: "s", role: "assistant", created_at: "", finish: "stop",
    parts: Array.from({ length: count }, (_, index) => {
      const id = `image-${index + 1}`
      return {
        type: "file", id, path: `${id}.png`, asset_id: id, mime_type: "image/png",
        relation: { kind: "generated_image", role: "result", group_id: id },
      }
    }),
  }]
}

export function Fixture() {
  const [state, setState] = useState(new URLSearchParams(location.search).get("final") ? "final" : "generating")
  useEffect(() => {
    const change = (event: Event) => setState((event as CustomEvent<string>).detail)
    window.addEventListener("video-fixture:status", change)
    return () => window.removeEventListener("video-fixture:status", change)
  }, [])
  const direct = new URLSearchParams(location.search).has("direct")
  const standalone = new URLSearchParams(location.search).has("standalone")
  const images = Number(new URLSearchParams(location.search).get("images"))
  const view = buildAssistantContentView(
    standalone ? standaloneTranscript as MessageWithParts[]
      : images > 0 ? imageMessages(images) : direct ? directMessages(state) : productionMessages(state),
    !standalone && !images && (state === "generating" || state === "preview"),
  )
  return (
    <main className="bg-bg text-ink min-h-dvh p-4 sm:p-8">
      <header className="mb-4 flex flex-wrap gap-3">
        <button onClick={() => setState("final")}>模拟成片</button>
        {direct ? <button onClick={() => setState("preview")}>模拟附件预览</button> : null}
        <button onClick={() => setState("failed")}>模拟合成失败</button>
        <button onClick={() => setState("generating")}>返回制作中</button>
      </header>
      <div className="mx-auto max-w-3xl">
        <WorkLogTrace events={view.workEvents} streaming={state === "generating"} compact />
        <ProductionResults productions={view.productionResults.productions} />
        {view.hasFinal ? <p>{view.finalText}</p> : null}
        <ResultArtifacts groups={view.productionResults.other} verification={view.verification} />
      </div>
    </main>
  )
}

createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}><Fixture /></QueryClientProvider>,
)
