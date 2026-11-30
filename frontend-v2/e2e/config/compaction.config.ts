import { isolated } from "./isolated"

export default isolated("compaction.spec.ts", 4338, {
  timeout: 20_000,
  use: {
    channel: process.env.PLAYWRIGHT_CHANNEL ?? "chromium",
  },
})
