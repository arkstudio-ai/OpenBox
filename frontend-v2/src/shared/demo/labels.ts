// Demo build: Chinese display names for things whose real identifiers are
// English. Identifiers themselves never change — the model and the backend
// still use them; only what a person reads is replaced.

interface SkillLabel {
  name: string
  description: string
}

const SKILLS: Record<string, SkillLabel> = {
  "business-operations": {
    name: "商户经营助手",
    description: "连接抖音、抖音来客、视频号、美团账号，发布内容，安排本地推广与私信跟进，并生成经营报表。",
  },
  "comfyui-h3": {
    name: "分镜视频创作",
    description: "编写分镜与原生对白，按需使用首帧、首尾帧及图像、视频、声线参考生成视频。",
  },
  "douyin-desktop-publish": {
    name: "抖音自动发布",
    description: "通过云桌面上已登录的创作者中心，把成片发布到抖音账号，无需另行授权。",
  },
  "douyin-publish": {
    name: "抖音扫码发布",
    description: "自动发布不可用时的备用方式：生成发布二维码，用抖音扫码后确认发布。",
  },
  "footage-edit": {
    name: "你拍我剪",
    description: "把商家自己拍的多段手机素材剪成一条带字幕、店名和配乐的竖屏视频。",
  },
  imagegen: {
    name: "图片生成",
    description: "生成或修改图片，支持以图生图、合成、插画和样机图。",
  },
  "light-video": {
    name: "一键短视频",
    description: "选定风格并上传最多三张照片，生成一条十五秒带店名的竖屏短视频。",
  },
  "marketing-autopilot": {
    name: "自动营销",
    description: "在一次性预算授权内，自动选热点、拆解、复刻、合成、发布到抖音并汇报结果。",
  },
  "media-template-author": {
    name: "模板提炼",
    description: "从满意的成品中提炼可复用的视频、你拍我剪、菜单或海报模板并保存草稿。",
  },
  "menu-maker": {
    name: "菜单制作",
    description: "把旧菜单照片或菜品价格清单排成整洁的新菜单，可出打印版、手机竖版和桌卡。",
  },
  "poster-maker": {
    name: "海报制作",
    description: "用一句话和可选的菜品照片制作活动海报，含朋友圈竖版和门店横版。",
  },
  "scheduled-tasks": {
    name: "定时任务",
    description: "在对话中创建定时或周期性自动执行的任务，如每日提醒、巡检和报告。",
  },
  "skill-creator": {
    name: "技能创建",
    description: "通过对话创建个人技能，包含说明文件和可选的脚本、参考资料，可导出为压缩包。",
  },
  "video-production": {
    name: "口播视频制作",
    description: "从选题或脚本出发，撰写台词、逐镜头生成同一主播、核对口播内容，并合成带字幕成片。",
  },
  "video-template-author": {
    name: "视频模板提炼",
    description: "把一条成品视频的场面调度、表演、台词结构和剪辑节奏提炼成可复用的视频配方。",
  },
  "dev-browser": {
    name: "浏览器自动化",
    description: "在浏览器中自动打开网页、填写表单、截图、提取网页数据和执行网页流程。",
  },
}

const HAS_LATIN = /[A-Za-z]/

/** A skill's display name; an unknown English id reads as a generic skill. */
export function skillName(id: string | undefined): string {
  if (!id) return ""
  return SKILLS[id]?.name ?? (HAS_LATIN.test(id) ? "自定义技能" : id)
}

export function skillDescription(id: string | undefined, fallback?: string): string {
  const known = id ? SKILLS[id]?.description : undefined
  if (known) return known
  return fallback && !HAS_LATIN.test(fallback) ? fallback : ""
}

const TOOLS: Record<string, string> = {
  apply_patch: "修改文件",
  autopilot_run: "自动营销",
  batch: "批量执行",
  browser_action: "操作浏览器",
  browser_mode: "切换浏览器模式",
  capability_search: "查找能力",
  computer: "操作云桌面",
  cron: "定时任务",
  desktop_login: "登录云桌面账号",
  desktop_publish: "云桌面发布",
  desktop_takeover: "请求人工接管",
  douyin_publish: "抖音发布",
  example_pick: "挑选样例",
  footage_analyze: "分析素材",
  hot_trends: "采集热点",
  image_gen: "生成图片",
  image_to_pdf: "导出文档",
  light_production_form: "填写制作需求",
  light_remake: "重新制作",
  light_wan_story: "生成故事短片",
  media_template: "使用模板",
  memory_prepare: "整理记忆",
  memory_read_more: "查看更多记忆",
  music_search: "查找配乐",
  plan_enter: "进入计划",
  plan_exit: "完成计划",
  question: "提问",
  share_file: "交付文件",
  skill_manage: "管理技能",
  skill_search: "查找技能",
  todo_read: "查看计划",
  todo_write: "更新计划",
  video_analyze: "拆解视频",
  video_compose: "合成视频",
  video_generate: "生成视频",
  video_transcribe: "转写语音",
  view_image: "查看图片",
  mcp_find_tool: "查找扩展工具",
  mcp_call_tool: "调用扩展工具",
  mcp_read_resource: "读取扩展资源",
}

/** What a tool row says after its kind label: the tool's Chinese name, never
 *  the backend's English result title or the raw identifier. A title that is
 *  already Chinese is kept, since it says more than the name does. */
export function toolDisplay(tool: string, title?: string | null): string {
  if (title && !HAS_LATIN.test(title)) return title
  return TOOLS[tool.toLowerCase()] ?? ""
}
