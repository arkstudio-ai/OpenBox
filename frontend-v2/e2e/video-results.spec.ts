import { expect, test } from "@playwright/test"

for (const width of [320, 1280]) {
  test(`two video covers fill one row at ${width}px while each stays playable`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    await page.route((url) => url.pathname.startsWith("/api/assets/"), (route) => route.fulfill({
      json: { url: "/fixture-video.mp4" },
    }))
    await page.route("**/fixture-video.mp4", (route) => route.fulfill({
      status: 200, contentType: "video/mp4", body: "",
    }))
    await page.goto("/e2e/fixtures/video-results.html?standalone")
    const collection = page.getByRole("region", { name: "制作结果", exact: true })
    await expect(collection.getByText("2 个作品")).toBeVisible()
    const beach = collection.getByRole("button", { name: "打开 beach.mp4", exact: true })
    const park = collection.getByRole("button", { name: "打开 park.mp4", exact: true })
    const a = (await beach.boundingBox())!
    const b = (await park.boundingBox())!
    const card = (await collection.boundingBox())!
    expect(a.y).toBeCloseTo(b.y, 0)
    expect(a.width).toBeCloseTo(b.width, 0)
    expect(a.x - card.x).toBeCloseTo(13, 0)
    expect(card.x + card.width - b.x - b.width).toBeCloseTo(13, 0)
    for (const [tile, file] of [[beach, "beach.mp4"], [park, "park.mp4"]] as const) {
      await tile.click()
      await expect(page.getByRole("dialog", { name: file })).toBeVisible()
      await page.keyboard.press("Escape")
      await expect(tile).toBeFocused()
    }
    await collection.getByRole("button", { name: "查看全部" }).click()
    const all = page.getByRole("dialog", { name: "制作结果" })
    await expect(all.getByRole("article")).toHaveCount(2)
    await all.getByRole("article", { name: "Park dog" }).getByRole("button", { name: "交付详情" }).click()
    const details = page.getByRole("dialog", { name: "交付详情" })
    await expect(details.getByRole("button", { name: "打开 park.mp4" })).toBeVisible()
    await expect(details.getByRole("button", { name: "打开 beach.mp4" })).toHaveCount(0)
  })
}

for (const width of [320, 390, 1280]) {
  test(`production results keep positions and scoped browsing at ${width}px`, async ({ page }, info) => {
    await page.setViewportSize({ width, height: 844 })
    const errors: string[] = []
    const assetReads: string[] = []
    page.on("pageerror", (error) => errors.push(error.message))
    await page.route((url) => url.pathname.startsWith("/api/"), async (route) => {
      const id = new URL(route.request().url()).pathname.match(/^\/api\/assets\/([^/]+)\/url$/)?.[1]
      if (!id) return route.fulfill({ status: 404, json: {} })
      assetReads.push(id)
      return route.fulfill({ json: { url: `/fixture-media/${id}` } })
    })
    await page.route("**/fixture-media/*", (route) => {
      const id = route.request().url().split("/").pop()
      if (id === "cover" || id?.startsWith("shot-")) {
        if (process.env.UI_QA_IMAGE) return route.fulfill({ path: process.env.UI_QA_IMAGE, contentType: "image/png" })
        return route.fulfill({
          contentType: "image/png",
          body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
        })
      }
      return process.env.UI_QA_VIDEO
        ? route.fulfill({ path: process.env.UI_QA_VIDEO, contentType: "video/mp4" })
        : route.fulfill({ status: 200, contentType: "video/mp4", body: "" })
    })
    await page.goto("/e2e/fixtures/video-results.html")
    const portrait = page.getByRole("article", { name: "竖版短片" })
    const landscape = page.getByRole("article", { name: "横版宣传片" })
    await expect(portrait.getByRole("status")).toHaveText("制作中")
    expect(assetReads).toEqual([])
    const before = (await portrait.boundingBox())!.y
    await portrait.getByRole("button", { name: /本轮素材/ }).click()
    const sheet = page.getByRole("dialog", { name: "本轮素材" })
    await expect(sheet.getByText("1–8 / 60")).toBeVisible()
    await expect(sheet.getByTitle("landscape-1.mp4")).toHaveCount(0)
    await sheet.getByRole("button", { name: "下一页" }).click()
    await expect(sheet.getByText("9–16 / 60")).toBeVisible()

    await page.evaluate(() => window.dispatchEvent(new CustomEvent("video-fixture:status", { detail: "final" })))
    await expect(sheet.getByText("9–16 / 60")).toBeVisible()
    await expect(landscape.getByRole("status")).toHaveText("最终成片 · 已交付")
    expect((await portrait.boundingBox())!.y).toBeCloseTo(before, 0)
    await sheet.getByRole("searchbox").fill("第 27 段")
    await expect(sheet.getByRole("heading", { name: "第 27 段", exact: true })).toBeVisible()
    await page.evaluate(() => window.dispatchEvent(new CustomEvent("video-fixture:status", { detail: "failed" })))
    await expect(portrait.getByRole("status")).toHaveText("制作失败")
    await expect(sheet.getByRole("searchbox")).toHaveValue("第 27 段")
    await page.screenshot({ path: info.outputPath("materials.png") })
    await sheet.getByTitle("portrait-27.mp4").click()
    await expect(page.getByRole("dialog", { name: "portrait-27.mp4" })).toBeVisible()
    await page.keyboard.press("Escape")
    await expect(sheet).toBeVisible()
    await page.keyboard.press("Escape")
    await expect(sheet).toHaveCount(0)
    await expect(portrait.getByRole("button", { name: /本轮素材/ })).toBeFocused()
    await page.screenshot({ path: info.outputPath("results.png") })

    await page.getByRole("button", { name: /过程截图.*2/ }).click()
    const captures = page.getByRole("dialog", { name: "过程截图" })
    await expect(captures.getByTitle("check-ice.png")).toBeVisible()
    await expect(captures.getByTitle("check-pour.png")).toBeVisible()
    await expect(captures.getByTitle("check-ice-copy.png")).toHaveCount(0)
    await expect(captures.getByTitle("cover-check.png")).toHaveCount(0)
    await page.keyboard.press("Escape")
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(errors).toEqual([])
  })
}

for (const { count, width, rows } of [
  { count: 2, width: 1280, rows: [2] },
  { count: 5, width: 1280, rows: [5] },
  { count: 5, width: 320, rows: [3, 2] },
  { count: 9, width: 1280, rows: [5] },
]) {
  test(`fills the available width with ${count} image results at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    await page.route((url) => url.pathname.startsWith("/api/assets/"), (route) => route.fulfill({
      json: { url: "/fixture-image.png" },
    }))
    await page.route("**/fixture-image.png", (route) => route.fulfill({
      contentType: "image/png",
      body: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
    }))
    await page.goto(`/e2e/fixtures/video-results.html?images=${count}`)
    const card = page.getByRole("region", { name: "本轮产出", exact: true })
    await expect(card.locator("img")).toHaveCount(Math.min(count, 5))
    const geometry = await card.evaluate((element) => {
      const edges = element.getBoundingClientRect()
      const style = getComputedStyle(element)
      const left = edges.left + element.clientLeft + parseFloat(style.paddingLeft)
      const right = edges.left + element.clientLeft + element.clientWidth - parseFloat(style.paddingRight)
      const rows = new Map<number, { left: number; right: number; width: number }[]>()
      for (const image of element.querySelectorAll("img")) {
        const tile = image.closest("button")!.getBoundingClientRect()
        const row = rows.get(tile.y) ?? []
        row.push({ left: tile.left, right: tile.right, width: tile.width })
        rows.set(tile.y, row)
      }
      return { left, right, rows: [...rows.values()] }
    })
    expect(geometry.rows.map((row) => row.length)).toEqual(rows)
    for (const row of geometry.rows) {
      expect(Math.abs(row[0].left - geometry.left)).toBeLessThan(2)
      expect(Math.abs(row.at(-1)!.right - geometry.right)).toBeLessThan(2)
      expect(row.every((tile) => Math.abs(tile.width - row[0].width) < 2)).toBe(true)
    }
  })
}
