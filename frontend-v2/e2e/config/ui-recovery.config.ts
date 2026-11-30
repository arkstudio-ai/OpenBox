import { isolated } from "./isolated"

export default isolated(["video-results.spec.ts", "direct-video.spec.ts", "chunk-recovery.spec.ts"], 4327, {
  timeout: 20_000,
})
