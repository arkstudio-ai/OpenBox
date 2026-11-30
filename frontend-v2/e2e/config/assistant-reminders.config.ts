import { isolated } from "./isolated"

export default isolated("assistant-reminders.spec.ts", 4342, {
  use: {
    channel: process.env.PLAYWRIGHT_CHANNEL ?? "chromium",
  },
})
