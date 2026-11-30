import { isolated } from "./isolated"

export default isolated("media-templates.spec.ts", 4347, {
  timeout: 25_000,
  use: {
    channel: process.env.OPENBOX_BROWSER_CHANNEL || "chromium",
  },
})
