import { isolated } from "./isolated"

export default isolated("desktop-activation.spec.ts", 4317, {
  timeout: 30_000,
  use: {
    viewport: { width: 1280, height: 800 },
  },
})
