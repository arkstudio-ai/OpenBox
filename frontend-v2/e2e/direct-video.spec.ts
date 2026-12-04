import { expect, test } from "@playwright/test"

for (const width of [320, 390, 1280]) {
  test(`direct video delivery replaces the shared copy at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    const assetReads: string[] = []
    await page.route((url) => url.pathname.startsWith("/api/"), (route) => {
      const id = new URL(route.request().url()).pathname.match(/^\/api\/assets\/([^/]+)\/url$/)?.[1]
      if (!id) return route.fulfill({ status: 404, json: {} })
      assetReads.push(id)
      return route.fulfill({ json: { url: `/fixture-video/${id}.mp4` } })
    })
    await page.route("**/fixture-video/*", (route) =>
      process.env.UI_QA_VIDEO
        ? route.fulfill({ path: process.env.UI_QA_VIDEO, contentType: "video/mp4" })
        : route.fulfill({ contentType: "video/mp4", body: "" }),
    )
    await page.goto("/e2e/fixtures/video-results.html?direct=1")
    const result = page.getByRole("article")
    const materials = result.getByRole("button", { name: /本轮素材/ })
    await expect(materials).toHaveText(/1 项/)
    await page.getByRole("button", { name: "模拟附件预览" }).click()
    await expect(materials).toHaveText(/2 项/)
    await page.getByRole("button", { name: "模拟成片" }).click()
    await expect(result.getByRole("status")).toHaveText("最终成片 · 已交付")
    await expect(materials).toBeDisabled()
    const name = "segment-video_fixture.mp4"
    await result.getByTitle(name, { exact: true }).click()
    await expect(page.getByRole("dialog", { name })).toBeVisible()
    await page.keyboard.press("Escape")
    await expect(page.getByRole("dialog")).toHaveCount(0)
    await expect.poll(() => assetReads).toEqual(["asset-shared"])
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}
