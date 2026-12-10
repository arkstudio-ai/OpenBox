import { expect, test, type Page } from "@playwright/test"

const poster = {
  id: "mt_sample",
  title: "春日新品海报",
  entry_id: "poster",
  source: "creator",
  status: "draft",
  version: 1,
  source_session_id: "source",
  recipe: "安排主视觉、标题和品牌区。",
  trials: [] as object[],
}
const form = {
  entry_id: "poster",
  session_id: "trial",
  revision: 1,
  title: poster.title,
  status: "draft",
  shop: "",
  script: "",
  reference_copy: "",
  dishes: [],
  materials: [],
  template: "",
  keep_original: true,
  reference_example_id: poster.id,
  media_template_trial: true,
}
const proof = { mime: "image/jpeg", name: "试做海报", media_url: "/sample-result.jpg" }
const original = { ...proof, name: "原作样片", media_url: "/sample-original.jpg" }

async function setup(
  page: Page,
  { reviewer = false, direct = false, restoredVideo = false, returned = false } = {},
) {
  const writes: { path: string; data: Record<string, unknown> }[] = []
  const row = { ...poster, status: reviewer ? "pending" : "draft" }
  const rows: object[] = [row]
  if (returned) Object.assign(row, { status: "rejected", reason: "请核对试做价格", can_reopen: true })
  const trialForm = {
    ...form,
    ...(restoredVideo
      ? {
          entry_id: "video",
          script: "保留我的结尾",
          template_duration: 25,
          template_aspect_ratio: "4:3",
          template_script_review: true,
        }
      : {}),
  }
  let task: typeof trialForm & { output?: { id: string; mime: string; name: string } } = { ...trialForm }
  let registered = false
  let checked = false
  let failFirstTrial = reviewer && direct
  const errors: string[] = []
  page.on("pageerror", (error) => errors.push(error.message))
  await page.route("**/sample-*.jpg", (route) => {
    const name = route.request().url().endsWith("sample-original.jpg")
      ? "gallery-open.jpg"
      : "gallery-genie.jpg"
    const asset = new URL(
      `../../backend/assets/video_templates/gallery-wishes/frames/${name}`,
      import.meta.url,
    )
    return route.fulfill({ contentType: "image/jpeg", path: decodeURIComponent(asset.pathname) })
  })
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url())
    if (!url.pathname.startsWith("/api/")) return route.continue()
    const method = route.request().method()
    const name = url.pathname
    const data = method === "GET" ? {} : (route.request().postDataJSON() ?? {})
    if (method !== "GET") writes.push({ path: name, data })
    const ok = (json: unknown) => route.fulfill({ json })
    if (name.endsWith("/categories")) {
      return ok({
        entries: [
          { id: "video", label: "做一条视频", scenes: [{ id: "story", label: "剧情广告" }] },
          { id: "footage_edit", label: "你拍我剪", scenes: [{ id: "daily", label: "生活纪实" }] },
          { id: "menu", label: "做菜单", scenes: [{ id: "menu_red", label: "烟火红" }] },
          { id: "poster", label: "做海报", scenes: [{ id: "opening", label: "开业宣传" }] },
        ],
      })
    }
    if (name === "/api/media-templates")
      return ok({
        items:
          url.searchParams.get("entry_id") === "poster"
            ? [{ ...poster, id: "mt_public", title: "公开海报模板", status: "listed", ...proof }]
            : [],
      })
    if (name.endsWith("/mine")) return ok({ items: rows })
    if (name.endsWith("/reopen")) {
      const draft = { ...poster, id: "mt_again", version: 2, can_trial: true }
      Object.assign(row, { can_reopen: false })
      rows.unshift(draft)
      return route.fulfill({ status: 201, json: draft })
    }
    if (name.endsWith("/trial") && name.startsWith("/api/media-templates/") && method === "POST") {
      if (!reviewer) row.trials = [{ session_id: "trial", confirmed: false }]
      task = { ...trialForm }
      registered = true
      return ok(task)
    }
    if (name.endsWith("/confirm")) {
      if (reviewer) checked = true
      else row.trials = [{ session_id: "trial", confirmed: true, output_asset_id: "produced" }]
      return ok({ confirmed: true })
    }
    if (name.endsWith("/submit")) {
      row.status = "pending"
      return ok(row)
    }
    if (name === "/api/light/productions/trial" && method === "PATCH") {
      task = { ...task, ...data, revision: 2 }
      return ok(task)
    }
    if (name === "/api/light/productions/trial/actions") {
      if (failFirstTrial) {
        failFirstTrial = false
        task = { ...task, status: "failed" }
      } else {
        task = {
          ...task,
          status: "completed",
          output: { id: "produced", mime: "image/png", name: "试做海报" },
        }
      }
      return ok(task)
    }
    if (name === "/api/light/productions/trial") return ok(task)
    if (name === "/api/assets/produced/url") return ok({ url: proof.media_url, mime: proof.mime })
    if (name === "/api/media-templates/admin")
      return ok({
        items: !url.searchParams.get("status") || row.status === url.searchParams.get("status") ? [row] : [],
        has_more: false,
      })
    if (name === "/api/media-templates/admin/mt_sample")
      return ok({
        ...row,
        original,
        input: direct
          ? null
          : { shop: "新的店名", poster_title: "春日限定", dishes: [], keep_original: true, notes: "" },
        materials: direct ? [] : [original],
        trial_result: direct ? null : proof,
        trial_session_id: direct ? null : "author-trial",
        admin_trial: registered ? { session_id: "trial", status: task.status, confirmed: checked } : null,
        decisions: [],
      })
    if (name.endsWith("/decision")) {
      row.status = data.decision
      return ok(row)
    }
    return ok({ items: [] })
  })
  await page.goto(`/e2e/fixtures/media-templates.html${reviewer ? "?admin" : ""}`)
  return { writes, errors }
}

test("restored video trial shows its timing and waits for the script decision", async ({ page }) => {
  const { writes } = await setup(page, { restoredVideo: true })
  await page.getByRole("button", { name: "我的模板", exact: true }).click()
  await page.getByRole("button", { name: "到精简版试做" }).click()
  await expect(page.getByText("模板成片 · 25 秒 4:3")).toBeVisible()
  await expect(page.getByRole("textbox", { name: "本次创意和文案" })).toHaveValue("保留我的结尾")
  const render = page.getByRole("button", { name: "开始制作" })
  await expect(render).toBeDisabled()
  await page.getByRole("checkbox", { name: "保留现有剧本，按模板规格制作" }).check()
  await render.click()
  await expect
    .poll(() => writes.find((item) => item.path.endsWith("/actions"))?.data.keep_template_script)
    .toBe(true)
})

test("template catalogue and private guided publication", async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  const { writes, errors } = await setup(page)
  await expect(page.getByRole("button", { name: "应用技能", exact: true })).toBeVisible()
  await expect(page.getByRole("button", { name: "媒体制作技能", exact: true })).toBeVisible()
  await expect(page.getByRole("button", { name: "你拍我剪", exact: true })).toBeVisible()
  await page.getByRole("button", { name: "做海报", exact: true }).click()
  await page.getByRole("combobox", { name: "类型", exact: true }).selectOption("opening")
  await expect(page.getByText("公开海报模板", { exact: false })).toBeVisible()
  await page.getByRole("button", { name: "预览样片 公开海报模板" }).click()
  await expect(page.getByRole("dialog")).toBeVisible()
  await page.keyboard.press("Escape")
  await page.getByRole("button", { name: "我的模板", exact: true }).click()
  await expect(page.getByRole("button", { name: "提交审核" })).toBeVisible()
  await page.getByRole("button", { name: "到精简版试做" }).click()
  await page.getByLabel("店名或品牌").fill("新的店名")
  await page.getByLabel("海报标题").fill("春日限定")
  await page.getByRole("button", { name: "开始制作" }).click()
  await expect(page.getByRole("img", { name: "试做海报" })).toBeVisible()
  await page.getByRole("button", { name: "确认试做成品" }).click()
  await page.getByRole("button", { name: "提交审核" }).click()
  const submit = page.getByRole("dialog", { name: "提交审核" })
  await expect(submit.getByRole("button", { name: "提交审核" })).toBeDisabled()
  await submit.getByRole("button", { name: "开业宣传", exact: true }).click()
  await submit.getByRole("checkbox").check()
  await submit.getByRole("button", { name: "提交审核" }).click()
  await expect(page.getByText("待审核", { exact: true })).toBeVisible()
  expect(writes.find((item) => item.path.endsWith("/submit"))?.data).toEqual({
    session_id: "trial",
    scene: "opening",
    scenes: ["opening"],
    industries: [],
    share_finished_preview: true,
  })
  expect(errors).toEqual([])
  await page.screenshot({ path: info.outputPath("author.png"), fullPage: true })
})

test("author submits an untested draft through the existing review dialog", async ({ page }) => {
  const { writes, errors } = await setup(page)
  await page.getByRole("button", { name: "我的模板", exact: true }).click()
  await page.getByRole("button", { name: "提交审核" }).click()
  const dialog = page.getByRole("dialog", { name: "提交审核" })
  const submit = dialog.getByRole("button", { name: "提交审核" })
  await expect(dialog.getByText(/可以直接提交/)).toBeVisible()
  await dialog.getByRole("button", { name: "开业宣传", exact: true }).click()
  await expect(submit).toBeDisabled()
  await dialog.getByRole("checkbox").check()
  await submit.click()
  await expect(page.getByText("待审核", { exact: true })).toBeVisible()
  expect(writes).toEqual([
    {
      path: "/api/media-templates/mt_sample/submit",
      data: { scene: "opening", scenes: ["opening"], industries: [], share_finished_preview: true },
    },
  ])
  expect(errors).toEqual([])
})

test("author reopens a rejected version as a new draft", async ({ page }) => {
  const { writes, errors } = await setup(page, { returned: true })
  await page.getByRole("button", { name: "我的模板", exact: true }).click()
  await expect(page.getByText("已驳回", { exact: true })).toBeVisible()
  await expect(page.getByText("请核对试做价格")).toBeVisible()
  await expect(page.getByRole("button", { name: "提交审核" })).toHaveCount(0)
  await expect(page.getByRole("link", { name: "在对话中修订模板" })).toBeVisible()
  await page.getByRole("button", { name: "重新制作", exact: true }).click()
  await expect(page.getByText("草稿", { exact: true })).toBeVisible()
  await expect(page.getByRole("button", { name: "重新制作", exact: true })).toHaveCount(0)
  await expect(page.getByRole("button", { name: "到精简版试做" })).toBeVisible()
  await expect(page.getByRole("button", { name: "提交审核" })).toBeVisible()
  expect(writes).toEqual([{ path: "/api/media-templates/mt_sample/reopen", data: {} }])
  expect(errors).toEqual([])
})

test("admin compares the original, inputs and result before a recorded decision", async ({ page }, info) => {
  await page.setViewportSize({ width: 1280, height: 880 })
  const { writes, errors } = await setup(page, { reviewer: true })
  await page.getByRole("combobox", { name: "状态", exact: true }).selectOption("pending")
  await page.getByRole("button", { name: "审核", exact: true }).click()
  const dialog = page.getByRole("dialog", { name: "审核" })
  for (const name of ["原作样片", "试做输入", "试做成品"]) {
    await expect(dialog.getByRole("heading", { name })).toBeVisible()
  }
  await expect(dialog.getByText("新的店名")).toBeVisible()
  await expect(dialog.getByText("春日限定")).toBeVisible()
  await expect(dialog.getByText("保留实拍原声", { exact: true })).toHaveCount(0)
  await expect(dialog.getByText("菜品与价格", { exact: true })).toHaveCount(0)
  await expect(dialog.getByRole("button", { name: "通过审核" })).toBeDisabled()
  await page.screenshot({ path: info.outputPath("review.png"), fullPage: true })
  await dialog.getByRole("button", { name: "驳回", exact: true }).click()
  await expect(dialog.getByRole("button", { name: "确认驳回" })).toBeDisabled()
  await dialog.getByLabel("审核说明").fill("请核对试做价格")
  await dialog.getByRole("button", { name: "确认驳回" }).click()
  expect(writes.find((item) => item.path.endsWith("/decision"))?.data).toEqual({
    decision: "rejected",
    reason: "请核对试做价格",
  })
  expect(errors).toEqual([])
})

test("admin retries a failed trial and explicitly lists a directly submitted version", async ({ page }) => {
  const { writes, errors } = await setup(page, { reviewer: true, direct: true })
  const reviewButton = page.getByRole("button", { name: "审核", exact: true })
  const dialog = page.getByRole("dialog", { name: "审核" })
  const guided = page.getByRole("dialog", { name: "管理员试做", exact: true })
  const approve = dialog.getByRole("button", { name: "通过审核" })
  await reviewButton.click()
  await expect(dialog.getByText("作者未试做。", { exact: true })).toHaveCount(2)
  await expect(approve).toBeDisabled()
  await dialog.getByRole("button", { name: "试做本版本", exact: true }).click()
  await guided.getByLabel("海报标题").fill("管理员试做海报")
  await guided.getByRole("button", { name: "开始制作" }).click()
  await expect(guided.getByRole("button", { name: "重试制作" })).toBeVisible()
  await page.keyboard.press("Escape")
  await expect(dialog.getByText("试做失败，可以重新试做。")).toBeVisible()
  await expect(approve).toBeDisabled()
  await dialog.getByRole("button", { name: "重新试做本版本" }).click()
  await guided.getByLabel("海报标题").fill("管理员新试做海报")
  await guided.getByRole("button", { name: "开始制作" }).click()
  await expect(guided.getByRole("img", { name: "试做海报" })).toBeVisible()
  await guided.getByRole("button", { name: "确认试做成品" }).click()
  await expect(approve).toBeEnabled()
  await dialog.getByRole("button", { name: "关闭" }).click()
  expect(writes.some(({ path }) => path.endsWith("/decision"))).toBe(false)
  await reviewButton.click()
  await dialog.getByRole("button", { name: "查看管理员试做成品" }).click()
  await expect(guided.getByRole("img", { name: "试做海报" })).toBeVisible()
  await page.keyboard.press("Escape")
  await approve.click()
  await dialog.getByRole("button", { name: "确认上架" }).click()
  await expect(dialog.getByRole("button", { name: "下架", exact: true })).toBeVisible()
  await dialog.getByRole("button", { name: "关闭", exact: true }).click()
  await expect(page.getByRole("cell", { name: "已上架", exact: true })).toBeVisible()
  expect(writes.filter(({ path }) => path.endsWith("/decision")).map(({ data }) => data)).toEqual([
    { decision: "listed", reason: "", admin_trial_session_id: "trial" },
  ])
  expect(errors).toEqual([])
})

test("admin filters and category management align and wrap with the content pane", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 })
  await setup(page, { reviewer: true })
  const fields = [
    page.getByRole("combobox", { name: "功能", exact: true }),
    page.getByRole("combobox", { name: "类型", exact: true }),
    page.getByRole("combobox", { name: "行业", exact: true }),
    page.getByRole("combobox", { name: "状态", exact: true }),
    page.getByRole("searchbox", { name: "搜索模板", exact: true }),
    page.getByRole("button", { name: "管理分类", exact: true }),
  ]
  await expect(fields[5]).toBeVisible()
  const boxes = () =>
    Promise.all(
      fields.map(async (field) => {
        const box = await field.boundingBox()
        if (!box) throw new Error("The filter control is missing.")
        return box
      }),
    )
  const desktop = await boxes()
  for (const box of desktop) {
    expect(box.y).toBeCloseTo(desktop[0].y)
    expect(box.height).toBeCloseTo(desktop[0].height)
  }
  expect(desktop[4].width).toBeGreaterThan(desktop[0].width)

  await page.setViewportSize({ width: 660, height: 768 })
  const compact = await boxes()
  expect(compact[0].y).toBeCloseTo(compact[1].y)
  expect(compact[2].y).toBeCloseTo(compact[3].y)
  expect(compact[4].y).toBeCloseTo(compact[5].y)
  expect(compact[2].y).toBeGreaterThan(compact[0].y)
  expect(compact[4].y).toBeGreaterThan(compact[3].y)

  await page.setViewportSize({ width: 390, height: 768 })
  const narrow = await boxes()
  expect(narrow[1].y).toBeGreaterThan(narrow[0].y)
  for (const box of narrow) {
    expect(box.x + box.width).toBeLessThanOrEqual(390)
  }
})
