import { expect, test } from "@playwright/test"

const motion = {
  id: "mt_motion_fixture",
  title: "茶点追逐",
  entry_id: "video",
  source: "creator",
  status: "listed",
  mode: "motion",
  aspect_ratio: "9:16",
  duration_sec: 15,
  has_dialogue: false,
  handheld_shape: "compact",
  needs: { hero_image: "optional", product_image: "required" },
  tags: ["餐饮", "探店"],
}

test("motion filters use the catalog API, show matched facts, and can be cleared", async ({ page }, info) => {
  const filters: URLSearchParams[] = []
  const errors: string[] = []
  page.on("pageerror", (error) => errors.push(error.message))
  await page.setViewportSize({ width: 1150, height: 900 })
  await page.route((url) => url.pathname.startsWith("/api/"), (route) => {
    const url = new URL(route.request().url())
    if (url.pathname === "/api/media-templates/categories") {
      return route.fulfill({
        json: {
          entries: [{ id: "video", label: "做一条视频", scenes: [{ id: "story", label: "剧情广告" }] }],
          industries: [{ id: "food", label: "餐饮" }],
        },
      })
    }
    if (url.pathname === "/api/media-templates") {
      filters.push(url.searchParams)
      const items =
        url.searchParams.get("mode") === "motion"
          ? url.searchParams.get("handheld_shape") === "wide"
            ? []
            : [motion]
          : [
              motion,
              {
                id: "mt_general_video",
                title: "普通广告模板",
                entry_id: "video",
                status: "listed",
                source: "creator",
              },
            ]
      return route.fulfill({ json: { items } })
    }
    return route.fulfill({ json: { items: [] } })
  })

  await page.goto("/e2e/fixtures/media-templates.html")
  await expect(page.getByRole("heading", { name: "普通广告模板" })).toBeVisible()
  await page.getByRole("combobox", { name: "模板模式" }).selectOption("motion")
  const panel = page.getByRole("form", { name: "动作模板筛选" })
  await expect(panel).toBeVisible()
  await expect(page.getByRole("heading", { name: "普通广告模板" })).toHaveCount(0)
  await page.getByRole("combobox", { name: "类型" }).selectOption("story")
  await page.getByRole("combobox", { name: "行业" }).selectOption("food")
  await panel.getByRole("combobox", { name: "画幅" }).selectOption("9:16")
  await panel.getByRole("spinbutton", { name: "时长（秒）" }).fill("15")
  await panel.getByRole("combobox", { name: "对白" }).selectOption("false")
  await panel.getByRole("combobox", { name: "主角图要求" }).selectOption("optional")
  await panel.getByRole("combobox", { name: "商品图要求" }).selectOption("required")
  await panel.getByRole("combobox", { name: "手持物形态" }).selectOption("compact")
  await panel.getByRole("textbox", { name: /题材标签/ }).fill("餐饮，探店，餐饮")
  await panel.getByRole("button", { name: "应用筛选" }).click()
  await expect.poll(() => filters.at(-1)?.get("handheld_shape")).toBe("compact")
  expect(Object.fromEntries(filters.at(-1)!)).toMatchObject({
    entry_id: "video",
    mode: "motion",
    scene: "story",
    industry: "food",
    aspect_ratio: "9:16",
    duration_sec: "15",
    has_dialogue: "false",
    hero_image: "optional",
    product_image: "required",
  })
  expect(filters.at(-1)?.getAll("tags")).toEqual(["餐饮", "探店"])
  await expect(panel.getByRole("textbox", { name: /题材标签/ })).toHaveValue("餐饮, 探店")
  await expect(page.getByText("动作参考模板 · 9:16 · 15 秒 · 无对白 · 小巧物件")).toBeVisible()
  await expect(page.getByText("主角图可选 · 需商品图")).toBeVisible()
  await page.screenshot({ path: info.outputPath("motion-filters.png"), fullPage: true })

  await panel.getByRole("combobox", { name: "手持物形态" }).selectOption("wide")
  await panel.getByRole("button", { name: "应用筛选" }).click()
  await expect(page.getByText("没有符合条件的动作模板。试试放宽筛选。")).toBeVisible()
  await panel.getByRole("button", { name: "清除筛选" }).click()
  await expect(page.getByRole("heading", { name: "茶点追逐" })).toBeVisible()
  expect(filters.at(-1)?.get("mode")).toBe("motion")
  await expect.poll(() => filters.at(-1)?.has("handheld_shape")).toBe(false)
  expect(filters.at(-1)?.has("tags")).toBe(false)

  await page.getByRole("combobox", { name: "模板模式" }).selectOption("")
  await expect(page.getByRole("heading", { name: "普通广告模板" })).toBeVisible()
  await expect(panel).toHaveCount(0)
  expect(errors).toEqual([])
})
