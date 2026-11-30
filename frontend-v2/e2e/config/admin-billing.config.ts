import { isolated } from "./isolated"

export default isolated("admin-billing.spec.ts", 4322, {
  use: {
    channel: process.env.PLAYWRIGHT_CHANNEL ?? "chromium",
  },
})
