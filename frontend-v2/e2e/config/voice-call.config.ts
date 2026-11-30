import { isolated } from "./isolated"

export default isolated("voice-call.spec.ts", 4341, {
  timeout: 45_000,
  use: {
    channel: process.env.PLAYWRIGHT_CHANNEL ?? "chromium",
    viewport: { width: 1280, height: 820 },
    permissions: ["microphone"],
    launchOptions: {
      args: [
        "--use-fake-ui-for-media-stream",
        "--use-fake-device-for-media-stream",
        "--autoplay-policy=no-user-gesture-required",
      ],
    },
  },
})
