import { defineConfig, type PlaywrightTestConfig } from "@playwright/test"
import { fileURLToPath } from "node:url"

const webRoot = fileURLToPath(new URL("../../", import.meta.url))

/** Run a fixture suite against its own Vite server. */
export function isolated(
  testMatch: string | string[],
  port: number,
  options: Pick<PlaywrightTestConfig, "timeout" | "use"> = {},
) {
  const baseURL = `http://127.0.0.1:${port}`
  return defineConfig({
    testDir: "..",
    testMatch,
    workers: 1,
    retries: 0,
    timeout: options.timeout,
    use: { baseURL, channel: "chromium", locale: "zh-CN", ...options.use },
    webServer: {
      cwd: webRoot,
      command: `npm run dev -- --host 127.0.0.1 --port ${port}`,
      url: baseURL,
      reuseExistingServer: false,
    },
  })
}
