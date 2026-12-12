import { fireEvent, render, screen } from "@testing-library/react"
import { expect, it, vi } from "vitest"
import type { AppConfig } from "@/shared/types/api"
import { useComposerModels } from "../../hooks/useComposerModels"
import { ModelControls } from "./ModelControls"

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string, values?: { price?: string; defaultValue?: string }) => {
    if (values?.price) return `${values.price} 积分/秒`
    if (key === "tier.video.quality.standard") return "标准"
    if (key === "tier.video.quality.hd") return "高清"
    return values?.defaultValue ?? key
  } }),
}))

vi.mock("@/shared/api/auth-store", () => ({
  useAuthStore: (select: (state: { user: { role: string } }) => unknown) =>
    select({ user: { role: "admin" } }),
}))

it("does not render model or reasoning selections even with a legacy chat catalogue", () => {
  const config: AppConfig = {
    default_model: "openai/gpt-6.3-astra",
    models: [{ id: "openai/gpt-6.3-astra", name: "GPT-6.3 Astra", variants: ["xhigh"] }],
    model_tiers: {
      product_chat: true,
      chat: [
        { tier: "standard", model: "openai/gpt-6.3-astra", variant: "xhigh", prices: { input: "2", output: "10" } },
        { tier: "creative", model: "openai/gemini-4-neon-xhigh", variant: "xhigh" },
      ],
      video: [],
    },
  }
  function AssistantModelPicker() {
    const choices = useComposerModels({ config, sessionKey: "assistant" })
    return <ModelControls choices={choices} chatOnly />
  }

  const { container } = render(<AssistantModelPicker />)
  expect(container.childElementCount).toBe(0)
})

it("selects a public video quality in the personal assistant and sends its exact pair", () => {
  const config: AppConfig = {
    models: [],
    default_video_model: "JusuanHub-MiniMax-H3",
    default_video_resolution: "768p",
    video_models: [
      { id: "ComfyUI-MiniMax-H3", name: "ComfyUI H3", channel: "comfyui", resolutions: ["720p"] },
      { id: "JusuanHub-MiniMax-H3", name: "星海云 H3", channel: "jusuanhub", resolutions: ["768p", "1080p"] },
    ],
    model_tiers: {
      product_video: true,
      chat: [],
      video: [
        { tier: "low", model: "ComfyUI-MiniMax-H3", label: "省钱档", description: "", resolution: "720p",
          resolutions: ["720p", "1080p"], qualities: { "720p": "standard", "1080p": "hd" },
          models_by_resolution: { "1080p": "JusuanHub-MiniMax-H3" },
          prices: { "720p": "135", "1080p": "360" }, currency: "CNY" },
        { tier: "fast", model: "JusuanHub-MiniMax-H3", label: "快速档", description: "", resolution: "768p",
          resolutions: ["768p"], qualities: { "768p": "standard" },
          prices: { "768p": "240" }, currency: "CNY" },
      ],
    },
  }
  const send = vi.fn()
  function AssistantVideoPicker() {
    const choices = useComposerModels({ config, sessionKey: "assistant-video" })
    return <><ModelControls choices={choices} chatOnly />
      <button onClick={() => send(choices.video.pending, choices.video.pendingResolution)}>Send</button></>
  }

  render(<AssistantVideoPicker />)
  expect(screen.getByTitle("tier.video.pick").textContent).toContain("快速档")
  fireEvent.click(screen.getByTitle("tier.video.pick"))
  expect(screen.getByRole("button", { name: /标准\s*135 积分\/秒/ })).toBeTruthy()
  expect(screen.queryByText(/ComfyUI|星海云|720p|768p|1080p|tier.more/)).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: /高清\s*360 积分\/秒/ }))
  expect(screen.getByTitle("tier.video.pick").textContent).toContain("省钱档")
  fireEvent.click(screen.getByText("Send"))
  expect(send).toHaveBeenCalledWith("JusuanHub-MiniMax-H3", "1080p")
})
