import { act, renderHook } from "@testing-library/react"
import { beforeEach, describe, expect, it } from "vitest"
import type { AppConfig } from "@/shared/types/api"
import { useComposerModels } from "./useComposerModels"
import { useVideoModelChoiceStore } from "../stores/video-model-choice"

const CONFIG: AppConfig = {
  models: [],
  video_models: [
    { id: "video-sd-1080p-pro", name: "SD 1080p Pro", channel: "sd2", resolutions: ["1080p"] },
    { id: "wan3.0-video", name: "Wan 3.0", channel: "sd2", resolutions: ["480p", "720p", "1080p"] },
    { id: "MiniMax-H3", name: "MiniMax H3", channel: "sd2", resolutions: ["480p", "512p", "768p", "2k"] },
  ],
  default_video_model: "wan3.0-video",
  default_video_resolution: "720p",
  model_tiers: {
    chat: [],
    video: [
      {
        tier: "high",
        model: "video-sd-1080p-pro",
        label: "高清",
        description: "",
        resolutions: ["1080p"],
        resolution: "1080p",
        prices: { "1080p": "0.50" },
        currency: "CNY",
      },
      {
        tier: "medium",
        model: "wan3.0-video",
        label: "",
        description: "",
        resolutions: ["720p", "1080p"],
        resolution: "720p",
        prices: { "720p": "0.60", "1080p": "1.20" },
        currency: "CNY",
      },
      {
        tier: "low",
        model: "MiniMax-H3",
        label: "省钱",
        description: "先看效果",
        resolutions: ["512p", "768p"],
        resolution: "768p",
        prices: { "512p": "0.33", "768p": "0.50" },
        currency: "CNY",
      },
    ],
  },
}

beforeEach(() => {
  useVideoModelChoiceStore.setState({ picked: new Map() })
})

describe("useComposerModels tiers", () => {
  it("moves a retired fast pick onto the deployment's replacement on the next send", () => {
    const fast = { ...CONFIG.model_tiers!.video[0], tier: "fast" as const, model: "ComfyUI-MiniMax-H3",
      resolutions: ["480p", "720p", "768p"], resolution: "720p", replaces_models: ["MiniMax-H3-Max-Turbo"] }
    const config = { ...CONFIG, model_tiers: { ...CONFIG.model_tiers!, video: [fast] },
      video_models: [{ id: fast.model, name: "MiniMax H3", channel: "comfyui", resolutions: fast.resolutions }] }
    const { result } = renderHook(() => useComposerModels({ config, sessionKey: "legacy",
      sessionVideoModel: "MiniMax-H3-Max-Turbo", sessionVideoResolution: "2k" }))
    expect(result.current.tiers.activeVideo).toBe("fast")
    expect(result.current.video.pending).toBe(fast.model)
    expect(result.current.video.pendingResolution).toBe("720p")
    act(() => result.current.tiers.pickVideo("fast", "768p"))
    expect(result.current.video.pendingResolution).toBe("768p")
  })

  it("reads the deployment default for the video tier", () => {
    const { result } = renderHook(() => useComposerModels({ config: CONFIG, sessionKey: "s1" }))
    expect(result.current.tiers.activeVideo).toBe("medium")
  })

  it("a video tier picks its model at the tier default, or at a chosen resolution", () => {
    const { result } = renderHook(() => useComposerModels({ config: CONFIG, sessionKey: "s1" }))

    act(() => result.current.tiers.pickVideo("low"))
    expect(result.current.video.pending).toBe("MiniMax-H3")
    expect(result.current.video.pendingResolution).toBe("768p")
    expect(result.current.tiers.activeVideo).toBe("low")

    // A resolution inside the tier stays in the tier.
    act(() => result.current.tiers.pickVideo("medium", "1080p"))
    expect(result.current.video.pendingResolution).toBe("1080p")
    expect(result.current.tiers.activeVideo).toBe("medium")

    // One the tier does not offer falls back to the tier default.
    act(() => result.current.tiers.pickVideo("medium", "480p"))
    expect(result.current.video.pendingResolution).toBe("720p")

    // The same model outside the tier's resolutions is not the tier.
    act(() => result.current.video.pick("wan3.0-video", "480p"))
    expect(result.current.tiers.activeVideo).toBeUndefined()
  })

  it("keeps the current video choice when a tier is unavailable", () => {
    const config = { ...CONFIG, model_tiers: { chat: [], video: CONFIG.model_tiers!.video.slice(0, 2) } }
    const { result } = renderHook(() => useComposerModels({ config, sessionKey: "s1" }))
    act(() => result.current.tiers.pickVideo("low"))
    expect(result.current.video.activeId).toBe("wan3.0-video")
    expect(result.current.video.pending).toBeUndefined()
  })

  it("no declared tiers leaves the hook on the plain pickers", () => {
    const { result } = renderHook(() =>
      useComposerModels({ config: { ...CONFIG, model_tiers: undefined }, sessionKey: "s1" }),
    )
    expect(result.current.tiers.video).toEqual([])
  })
})

it("uses fast 768p for a new conversation and keeps an existing session's choice", () => {
  const config: AppConfig = {
    ...CONFIG,
    default_video_model: "MiniMax-H3-Max-Turbo",
    default_video_resolution: "768p",
    video_models: [
      ...(CONFIG.video_models ?? []),
      {
        id: "MiniMax-H3-Max-Turbo",
        name: "MiniMax-H3-Max-Turbo",
        channel: "runninghub",
        resolutions: ["480p", "768p"],
      },
    ],
    model_tiers: {
      chat: CONFIG.model_tiers!.chat,
      video: [
        ...CONFIG.model_tiers!.video,
        {
          tier: "fast",
          model: "MiniMax-H3-Max-Turbo",
          label: "快速",
          description: "快速生成",
          resolutions: ["480p", "768p"],
          resolution: "768p",
          prices: { "480p": "0.22", "768p": "0.34" },
          currency: "CNY",
        },
      ],
    },
  }
  const fresh = renderHook(() => useComposerModels({ config, sessionKey: "new" }))
  expect(fresh.result.current.tiers.activeVideo).toBe("fast")
  expect(fresh.result.current.video.activeResolution).toBe("768p")
  act(() => fresh.result.current.tiers.pickVideo("fast", "480p"))
  expect(fresh.result.current.video.activeResolution).toBe("480p")
  const existing = renderHook(() =>
    useComposerModels({
      config,
      sessionKey: "old",
      sessionVideoModel: "wan3.0-video",
      sessionVideoResolution: "720p",
    }),
  )
  expect(existing.result.current.tiers.activeVideo).toBe("medium")
  act(() => existing.result.current.tiers.pickVideo("fast"))
  expect(existing.result.current.video.activeId).toBe("MiniMax-H3-Max-Turbo")
  expect(existing.result.current.video.activeResolution).toBe("768p")
})
