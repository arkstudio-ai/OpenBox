import { describe, expect, it } from "vitest"
import type { MessageWithParts } from "@/shared/types/api"
import { buildAssistantContentView } from "./content-view"

function message(finish: string, status: "waiting_input" | "completed" = "completed"): MessageWithParts {
  return {
    id: "m",
    session_id: "s",
    role: "assistant",
    created_at: "",
    finish,
    parts: [{ type: "tool", id: "p", tool: "question", status }],
  }
}

describe("durable ask is not a failed final answer", () => {
  it("suspends activity before the busy status catches up, then resumes with the next step", () => {
    const waiting = message("tool_calls", "waiting_input")
    expect(buildAssistantContentView([waiting], true).awaitingInput).toBe(true)
    const answered = message("waiting_input", "completed")
    const resumed = { ...message("tool_calls"), id: "resumed", finish: null, parts: [] }
    expect(buildAssistantContentView([answered, resumed], true).awaitingInput).toBe(false)
  })
  it("does not show an ended-without-answer warning while waiting", () => {
    expect(buildAssistantContentView([message("waiting_input", "waiting_input")], false).incomplete).toBe(
      false,
    )
  })
  it("does not show that warning while an accepted answer is queued", () => {
    expect(buildAssistantContentView([message("tool_calls")], false, true).incomplete).toBe(false)
  })
  it("keeps cancelled or superseded suspended history free of the generic warning", () => {
    expect(buildAssistantContentView([message("waiting_input")], false).incomplete).toBe(false)
  })
  it("handles a waiting tool before message-finish metadata arrives", () => {
    expect(buildAssistantContentView([message("tool_calls", "waiting_input")], false).incomplete).toBe(false)
  })
  it("still warns about a genuinely finished turn without final prose", () => {
    expect(buildAssistantContentView([message("stop")], false).incomplete).toBe(true)
  })
  it("shows the final answer once the resumed turn finishes", () => {
    const result = message("stop")
    result.parts.push({ type: "text", id: "answer", text: "Confirmed", channel: "final" })
    const view = buildAssistantContentView([result], false)
    expect(view.finalText).toBe("Confirmed")
    expect(view.incomplete).toBe(false)
  })
})

describe("video artifact reading order", () => {
  it("orders materials by segment number before the final, preserving ties and unknown ordinals", () => {
    const result = message("stop")
    result.parts = [
      { type: "file", id: "final", path: "final.mp4", relation: { kind: "video_final", role: "final" } },
      { type: "file", id: "second", path: "second.mp4", relation: { kind: "video_segment", ordinal: 2 } },
      { type: "file", id: "first", path: "first.mp4", relation: { kind: "video_segment", ordinal: 1 } },
      { type: "file", id: "revision", path: "revision.mp4", relation: { kind: "video_segment", ordinal: 1 } },
      { type: "file", id: "unknown", path: "unknown.mp4", relation: { kind: "video_segment" } },
    ]
    expect(buildAssistantContentView([result], false).resultGroups.map((group) => group.parts[0].id)).toEqual(
      ["first", "revision", "second", "unknown", "final"],
    )
  })

  it("keeps anonymous generations in one bounded materials entry even with many job IDs", () => {
    const result = message("stop")
    result.parts = Array.from({ length: 60 }, (_, index) => ({
      type: "file", id: `clip-${index}`, path: `clip-${index}.mp4`,
      asset_id: `clip-${index}`, mime_type: "video/mp4",
      relation: { kind: "video_segment", metadata: { job_id: `job-${index}` } },
    }))
    const { productions, other } = buildAssistantContentView([result], false).productionResults
    expect(other).toHaveLength(0)
    expect(productions).toHaveLength(1)
    expect(productions[0].materials).toHaveLength(60)
  })

  it("keeps a nearby unrelated image separate and puts a redelivered video in its original production", () => {
    const result = message("stop")
    result.parts = [
      { type: "tool", id: "render", tool: "video_render", status: "completed", input: { production_id: "wide" } },
      { type: "file", id: "photo", path: "photo.png", asset_id: "photo", mime_type: "image/png",
        relation: { kind: "shared_file", role: "result", group_id: "photo" } },
      { type: "file", id: "final", path: "final.mp4", asset_id: "video", mime_type: "video/mp4",
        relation: { kind: "video_final", role: "final", metadata: { production_id: "wide" } } },
      { type: "tool", id: "share", tool: "share_file", status: "completed" },
      { type: "file", id: "repeated", path: "final.mp4", asset_id: "video", mime_type: "video/mp4",
        relation: { kind: "video_final", role: "final", group_id: "redelivery", source_part_id: "share" } },
    ]
    const { productions, other } = buildAssistantContentView([result], false).productionResults
    expect(other.map((group) => group.id)).toEqual(["photo"])
    expect(productions).toHaveLength(1)
    expect(productions[0].finals.flatMap((group) => group.parts.map((part) => part.id))).toEqual(["final"])
  })
})

describe("turn evidence", () => {
  it("deduplicates checkpoints by asset and trusted fingerprint, preferring a delivered image", () => {
    const result = message("stop")
    result.parts = [
      ...[
        ["a", "shot-a", "aaa"],
        ["a-repeat", "shot-a", "aaa"],
        ["a-copy", "copy-a", "aaa"],
        ["b", "shot-b", "bbb"],
        ["cover-check", "cover-copy", "ccc"],
      ].map(([id, asset_id, fingerprint]) => ({
        type: "file" as const, id, path: id + ".png", asset_id, mime_type: "image/png",
        relation: { role: "evidence" as const, kind: "computer_screenshot", metadata: { content_fingerprint: fingerprint } },
      })),
      {
        type: "file", id: "cover-delivery", path: "cover.png", asset_id: "cover-delivery", mime_type: "image/png",
        relation: { role: "result", kind: "shared_file", metadata: { content_fingerprint: "ccc" } },
      },
    ]
    const view = buildAssistantContentView([result], false)
    expect(view.workEvents).toHaveLength(2)
    expect(view.resultGroups[0].parts[0].id).toBe("cover-delivery")
  })

  it("shows the last screenshot once as a verification when it is the only result", () => {
    const result = message("stop")
    result.parts = [
      ...["first", "last"].map((id) => ({
        type: "file" as const, id, path: id + ".png", asset_id: "same-asset", mime_type: "image/png",
        relation: { role: "evidence" as const, kind: "computer_screenshot" },
      })),
      { type: "text", id: "reply", channel: "final", text: "Done" },
    ]
    const view = buildAssistantContentView([result], false)
    expect(view.verification?.parts.map((part) => part.id)).toEqual(["last"])
    expect(view.workEvents).toHaveLength(0)
  })
})
