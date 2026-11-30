# Light 模式（后端，M2）

> App 对接的后端契约。首条视频、素材剪辑与翻译术语见下文。

## 按钮、资产与视频回执

制作工作流按入口、模板及本次按钮动作限制可用工具。相册与万相故事按钮在权限过滤后仅剩其指定工具时，可直接调用。准备和渲染按钮使用本人云端资产引用，Inbox 负责归属校验、交付重试及租约。普通消息沿用原有附件投递流程。翻拍镜头只在校验回执的 `metadata["valid"]` 明确为 `True` 时提交，失败提示可独立本地化。[工作流](../backend/light/workflow.py) · [翻拍提交](../backend/light/remake.py) · [Inbox](../backend/agent/inbox.py)

## 接口

全部带现有鉴权头与 `X-Workspace-Id`（缺省默认工作空间）。

| 调用 | 作用 |
|---|---|
| `GET /api/light/entries` | 首页入口清单，`availability` 已按本工作空间算好 |
| `POST /api/light/start` | 从一个入口开一个对话专题页：真实会话 + 开场卡 |
| `GET /api/light/recent?limit=8` | 「最近做的」：图与视频产出按会话分组 |
| `GET /api/light/mode` / `PUT /api/light/mode {"ui_mode":"light"\|"pro"}` | 界面模式 |
| `GET /api/light/language` / `PUT /api/light/language {"ui_language":"zh-CN"\|"en-US"\|"vi-VN"}` | 界面语言的服务端副本（`extra.ui_language`，与 `ui_mode` 同一处）；`PUT /api/auth/me/preferences {"ui_language": …}` 也写同一个键 |

### 语言

- 语言值只有 `zh-CN` / `en-US` / `vi-VN`。回退表：zh-CN → 无，en-US → 无，vi-VN → en-US。
- **同步管道**：每个请求带 `Accept-Language: <lang>`。ASGI 中间件（`core/ui_language.py::UILanguageMiddleware`）按主标签归一化到 `request.state.ui_language`：`zh*` → zh-CN、`vi*` → vi-VN、其余与 `*` → en-US；带 q 值的列表取第一个；没有头或空头 = 没有。`get_current_user` 返回的 dict 多一个 `ui_language`：请求头 > 偏好 `extra.ui_language` > `zh-CN`（旧 App 不带头、没写过偏好，行为与现在一致）。
- **异步管道**：App 切换语言或启动时写 `PUT /api/light/language`（或 `/api/auth/me/preferences` 的 `ui_language`）。没有请求在手的地方（推送、省心托管产出、语音接通、助理提示词）用 `core.ui_language.ui_language_for(user_id)` 读，缺省 `zh-CN`。推送 `notifications/events.py::emit` 先取 `extra.ui_language`，没有再用设备注册的 `locale`。语音 `voice/phrases.py::user_language` 同样先取 `ui_language`（zh/en/vi），再取 web 的 `extra.locale`。
- `GET /api/light/entries` 与 `POST /api/light/start` 按请求语言渲染文案（响应多一个 `ui_language`）；`start` 的会话标题、合成用户气泡、开场卡也按该语言。助理目录（`light.entries` 工具、`assistant_section`）与专题页提示词按 `ui_language_for` 取，并各加一行「对用户的所有输出用 {语言}」。

```
GET /api/light/entries →
{ "version", "ui_language": "zh-CN"|"en-US"|"vi-VN", "ui_mode": "light"|"pro", "plan_id", "desktop": bool,
  "entries": [ { "id", "title", "subtitle", "kind": "primary"|"secondary"|"coming_soon",
                 "action": "voice_call"?,   // 应用内动作：从卡上直接拨通助理，没有 skill/steps/opening_card（I0，LIGHT_MODE_I18N_PLAN §3）
                 "skill", "default_tier", "price_hint", "requires": {plan, desktop, binding},
                 "steps": [{id,label}], "subtypes": [{id,label,samples:[{id,label,description,needs,media_url,poster_url}]}],
                 "opening_card": {text, text_with_sample, chips[]}, "sample_media": [],
                 "availability": "ok"|"needs_plan"|"needs_desktop"|"needs_binding"|"coming_soon" } ] }

POST /api/light/start {"entry_id", "project_id"?, "subtype"?, "sample"?} →
{ "session_id", "entry": {…同上…}, "opening_card": {"text","chips"}, "steps": [...],
  "video_model", "video_resolution" }
  400 LIGHT_ENTRY_UNKNOWN / LIGHT_SAMPLE_UNKNOWN；409 LIGHT_ENTRY_UNAVAILABLE（detail.availability 说明缺什么）；
  409 LIGHT_ENTRY_ACTION（action 入口没有专题对话，detail.action 说明是哪种）

GET /api/light/recent →
{ "groups": [ { "session_id", "title", "entry_id", "updated_at",
                "outputs": [ { "asset_id", "mime", "kind", "label", "created_at" } ] } ] }
```

- `start` 之后 App 走现有 `POST /api/agent/session/{id}/prompt_async`。开场卡的 `chips` 由 App 画在输入条上，点一下就是第一句话；转录里开场卡是一条真实助理消息，前面有一条合成的用户气泡「【做一条视频】选了「餐品展示 · 烟火气特写」」。
- 会话有 `light_entry`（新列），agent 的系统提示词据此拿到入口、技能与步骤表；每张 `question` 卡的 `detail.light.step_id` 告诉 App 点亮哪一步（`question.asked` 事件与问题快照里都有）。
- `recent` 只收 `relation.role` 为 `final` / `result` 且 `mime` 为图或视频的 FilePart；中间产物（分镜段、上传素材）不算。
- 样片：`media_url` 是样片本身（视频 `.mp4` 或图片），`poster_url` 是小图（视频的截帧、图片的缩略图）。两者在 `entries.zh-CN.json` 里写 `oss:<key>`（私有桶），接口返回时换成 12 小时有效的签名链接（`light/media.py`）；没有 OSS 时为 `null`，App 画色块。
- 新注册用户 `extra.ui_mode="light"`；老用户为空读作 `pro`。App 冷启动要自己取一次。

## 配置

- `backend/light/entries.zh-CN.json`（`LIGHT_ENTRIES_FILE` 可覆盖）：结构 + 中文文案，餐饮版入口。`entries.en-US.json` / `entries.vi-VN.json` 与它放在一起，**只写文案字段**（title / subtitle / price_hint / steps[].label / subtypes[].label / samples[].label|description|needs / opening_card.text|text_with_sample|chips），按 id 对齐；`skill`、`requires`、`media_url` 等非文案字段只允许在 zh-CN 里，翻译文件里出现会在加载时报错。`light_entries(lang)` 把文案盖到结构上：vi 缺的字符串取 en，en 缺的保持中文。`Entry.title`、`Step.label`、`Sample.label`、`Subtype.label` 上限 40 字（越南语更长）。`tests/unit/test_light_i18n.py` 守：三份 id/结构对齐、翻译文件只含文案、zh 无拉丁词（`bossip` 例外）、en 无中文。
- 通知模板 `notifications/templates.py` 每条 `{"zh-CN": (title, body), "en-US": …, "vi-VN": …}`，`render_template(kind, name, locale)` 的 `locale` 可以是设备 locale 或界面语言，归一化后走回退表；`PLATFORMS` 同样三列。语音兜底句 `voice/phrases.py` 的 `PHRASES` / `SPEECHES` / `NOTE_PREFIX` / `CARRIED_PREFIX` 三语，`LANGS = ("zh","en","vi")`；给模型看的指令块只有 zh/en，vi 通话读 en 块。`requires.desktop=true` 的入口在免费档显示为 `needs_desktop`；`requires.binding="douyin"` 需要授权中心已绑定。`kind=coming_soon` 不可 start。
- 档位名「省钱 / 标准 / 高清」是 `openbox.json` `model_tiers.video[].label`，改配置即可（Web 专业模式同步改名，已拍板接受）。
- 迁移 `pi95b6c7d8e9`：`sessions.light_entry String(64) NULL`。

## 技能层

| 入口 | 技能 | 要点 |
|---|---|---|
| 做一条视频 | `light-video`（2026-11-02 新） | 不用云桌面：样子 + 0–3 张照片 → 一张 review 卡（画面 / 15 秒 / 店名）→ `video_generate` → 有店名时 `video_compose` 叠字。免费档可用。生成或叠字超出一轮的等待预算时，结束本轮，完成后由补扫唤醒对话贴片（见下） |
| 做菜单 | `menu-maker`（新） | 识别旧菜单照片或打字 → 一张菜品表 review 卡 → 尺寸卡 → `image_gen`（quality high）→ 对着菜品表逐行核对，错一次重画一次 → `image_to_pdf` 把定稿图包成打印用 PDF（A4 档 A4 页，其余按图片比例；不计费、不占沙箱），挂在同一张成片卡上 |
| 做海报 | `poster-maker`（新） | 用途 → 一句话 → 三个标题 → `image_gen` 竖版；横版按需再出 |

- 三个技能都不以 `question` 卡收尾：结果卡自带「保存 / 发到抖音（视频）/ 再做一条」，悬而未答的卡会进「需要你处理」。
- 系统提示词：Light 会话带入口与步骤表；`extra.first_video` 里有店名 / 主打时加一句「这家店：店名「…」，主打「…」」，供叠字用。没有云桌面时的系统提示补了一句「不需要桌面的云端工具（video_generate / video_compose / image_gen / question）照常可用」。
- `video-production/SKILL.md` 的「Light mode」段仍在（专业用户的口播片），C5 §7 例外不变；它依赖桌面脚本，Light 的做视频入口已不再指向它。

## 合成完成后唤醒对话（F5，2026-11-02）

`video/compose_recovery.py`：补扫把一条 compose 作业推进到 completed / failed 时，如果它没有贴到任何消息（说明发起它的那一轮已经放弃等待），就用与生成相同的 inbox 续接机制唤醒对话：完成 → 「用 video_compose status 取回成片」（取回即贴片），失败 → 「看原因、先交付原片、用白话说明」。首条视频的叠字（`first_video_text:`）与省心托管（`light_autopilot:`）由各自流程交付，不唤醒。`credit_cap.IN_FLIGHT_JOB_KINDS` 加了 `compose`。

## 样片（2026-11-02）

16 条样片（做视频 9 条 15 秒 H3、菜单 4 张、海报 3 张）在 light-test 上用 `backend/scripts/light_samples.py` 走真实链路生成（账号 `light-full-samples`），拷到 `oss://bossip/light/samples/20261102/`：`<id>.mp4` / `<id>.jpg`（样片）、`<id>.jpg`（视频截帧）、`<id>_thumb.jpg`（图片缩略图）。花费：视频 9 × ¥1.35 + 图片约 ¥4，合计约 ¥16。重做样片：在测试机后端容器里跑该脚本（`--only` 选 id、`--prefix` 换目录），再改 `entries.zh-CN.json` 里的 key。

## 省心托管（M2.5，2026-11-02）

结果卡右下角「以后省心托管这个」→ 三问（什么时候 / 只出片还是直接发 / 每次最多花，默认 每天 10:00 · 只出片 · 10 积分）→ 一条普通 cron 任务，`template.kind="light_autopilot"`（`light/autopilot.py`）。

| 调用 | 作用 |
|---|---|
| `GET /api/light/autopilot` | 本工作空间的托管列表（`items[]`：id、task、mode、enabled、repeat、time、credits_cap_per_run、shop_name、next_run_at、last_status…） |
| `POST /api/light/autopilot {session_id, asset_id?, task?, repeat, time, mode, credits_cap}` | 从一个结果开托管；同一结果重复开返回同一条（`created=false`）。409 `LIGHT_AUTOPILOT_NEEDS_DESKTOP`（带 `availability`）= 免费档选了「直接发」或上下架 / 回评价 / 成绩复盘 |
| `PATCH /api/light/autopilot/{id} {enabled?, repeat?, time?, credits_cap?}` | 暂停 / 继续 / 改时间与上限 |
| `DELETE /api/light/autopilot/{id}` | 取消（软删） |

- **recipe**：开托管时从结果读出「怎么再做一条」：视频取生成作业的提示词（去掉上一次的镜头变化句）、参考图、时长、比例；名字叠字的合成作业再取店名和主打。图片取 `image_gen` 调用的提示词和尺寸。
- **只出片**（免费档唯一可选）：不需要云桌面、不跑 agent。执行器把这类任务交给 `light/autopilot.run`：先按会话档位报价，超出上限或余额不足就在对话里说一句并记 `skipped`；否则在原 Light 对话里落一条「【省心托管】每天 10:00，做一条视频」，用 `light/pipeline.py`（与首条视频共用）生成一条新片（每次换一个镜头变化句，避开跨用户内容复用）并叠店名，结果卡、`cron_completed` 通知都指向这个对话。
- **直接发 / 店务**（付费档）：走普通 cron agent 路径（需要桌面），执行时对临时会话 `set_cap(上限)`，付费工具超限即停。套餐过期时这类运行记 `skipped`（原来是 error，会退避直到自动停用）。
- 实测（light-test，11-02）：手动触发一次 79 秒出片，对话里多一条带店名的成片，账本扣 3.75 + 0.045，通知 +1。

## 你拍我剪（M3）

见 `4bb0d546:docs/LIGHT_FOOTAGE_EDIT.md`：新工具 `footage_analyze`（无桌面读素材）、`file_assets.meta`（迁移 `pj06c7d8e9f0`）、`Timeline.audio` / `Shot.volume`、`billing/footage.py` 两行计价、技能 `footage-edit`、通知 `footage_edit_ready/failed`。入口 `footage_edit` 已转主入口（免费档可用）。

## 未做

- 已经打开的 Light 对话不会实时刷出托管运行的新消息（重新进入或点通知即可看到）。
- 「直接发」与店务模板只做了服务端与 App 选项，测试机没有云桌面，未实测。

## 首条视频

全部带现有鉴权头与 `X-Workspace-Id`（缺省用默认工作空间）。

| 调用 | 作用 |
|---|---|
| `GET /api/first-video` | 本工作空间首条视频的状态 |
| `POST /api/first-video` | 提交表单，启动生成；同一工作空间只跑一次，重复 POST 返回同一作业 |
| `GET /api/first-video/templates` | 表单选项：行业、模板、预计耗时 |

```
POST body: { "industry": "food"|"beauty"|"retail"|"other",   // 缺省 other
             "shop_name": string|null, "headline": string|null,
             "template": "signature"|"ambience"|"promo",      // 招牌推荐 / 门店氛围 / 活动促销
             "asset_id": string|null }                        // 参考图：本人已 complete 的 image/* 资产
→ FirstVideoState = { "status": "none"|"skipped"|"submitted"|"running"|"ready"|"failed",
                      "session_id", "job_id", "asset_id",       // asset_id 只在 ready 时给，是最终成片
                      "eta_seconds", "error": {"code","message"}|null }
```

- `GET /templates` 的每个模板带 `sample_url`：这一模板的真实样片（签名链接，12 小时；模板文件里写 `oss:<key>`）。App 选模板页的卡片用随包截帧做封面，点播放键拉这条样片。
- 行业会回写 `assistant_profile.business`（只接受 food / beauty / retail）。
- 状态存在 `user_preferences.extra.first_video`（独立键；不进 `onboarding`，那张表被手机整体替换）。App 跳过整个流程时写 `PUT /api/auth/me/preferences {"extra":{"first_video":{"status":"skipped"}}}`。
- **谁进六屏**：注册时后端写 `extra.first_video = {"status":"offered"}`；App 只在 `status == "offered"` 时进六屏。**没有这个键的是上线前的老账号，视为已跳过**，不用回填。`GET /api/first-video` 对 `offered` 返回 `status="none"`。
- 完成/失败各推一条通知：kind `first_video_ready` / `first_video_failed`，链接是成片所在会话。
- 错误：`400 FIRST_VIDEO_INVALID`（参考图不是本人的图片等）。余额从不成为拒绝理由（见下）。

### 赠送额度

- 注册即送：`plans.json` free 档 `signup_gift_credits`（现 4 积分），kind `signup_gift`，幂等键 `signup_gift:{ws}`，密码注册与 Logto 首登两条路径都发；账单标签「新人首条视频」。
- 提交首条视频时若余额不够一条（15 秒 H3 768p = 3.75 积分），一次性补差额，幂等键 `first_video_topup:{ws}`。只在 `BILLING_MODE=enforce` 下执行。

## 素材剪辑

| 包 | 落点 | 说明 |
|---|---|---|
| F1 媒体探测 | 迁移 `pj06c7d8e9f0`（`file_assets.meta JSON`）、`video/media_probe.py`、`api/assets.py` `/complete` | 视频上传完成后台探测写 `meta`（`duration_sec / width / height`（已按旋转换算显示方向）`/ rotation / orientation / codec / fps / has_audio / media_id`）；`ensure_meta` 按需补探 |
| F2 采帧 | `tool/footage_analyze.py` | OSS `video/snapshot` 签名链接直接喂视觉模型，每段 4–5 帧（约 3 秒一帧，宽 360），不经桌面、不落盘。**上传即读**：你拍我剪会话里的视频在 `/complete` 时就后台读画面和人声（同一段两者并行），结果缓存在 `file_assets.meta.reading`，agent 调工具时直接取或等在途的那次；视觉调用 20 秒没回就再问一次、先回的算数，单次 45 秒放弃；回复里的围栏、前后说明和尾逗号都能读 |
| F3 转写 | 同上；`video_transcribe` 放开 `video/*` | fun-asr 读视频 URL；`_dashscope_transcribe` 现在返回 `sentences[{from_sec,to_sec,text}]` |
| F4 音轨 | `video/timeline.py` `Timeline.audio[]`、`Shot.volume`；`video/ims_compiler.py`；`video/bgm_library.py` | 音床（BGM / 配音）各占一条 `AudioTrack`。**配乐（11-03）**：IMS 公共曲库按 MediaId 引用（`audio[].library_id = icepublic-…`，不落我们的 OSS），曲库按需向 IMS 拉一次缓存一天、拉不到用仓库快照（45 首 8 标签）；比成片短就循环（接缝处淡出淡入，剩不到 4 秒不再起头、在那里淡出结束）、长就截；`duck_under_captions` 在字幕段压低（你拍我剪的字幕只跟人声走）；首尾淡入淡出。只在你拍我剪用，首条视频 / Light 做视频 / 托管不加 |
| F5 合成完成链 | `video/compose_recovery.py`（阶段 A 已上） | 合成在本轮等待预算外完成时，补扫唤醒对话取回成片。你拍我剪的合成提交后进程内每 4 秒盯一次，完成即把成片直接贴进对话并配固定一句话（不再起一轮 agent）；其他会话仍走唤醒 |
| F6 费率 | `billing/footage.py`、`rates.json` `media.footage` | 素材分析：整批素材按分钟向上取整，1 积分/分钟，每批只收一次（`footage_analyze:{session}:{素材集合}`）；成片：你拍我剪会话里的合成按阶梯结算（≤60 秒 5、≤180 秒 9、之后每分钟 +2），账单标题「素材分析」「成片」 |
| F7 技能 | `.openbox/skills/footage-edit/`（SKILL.md + `references/structure-templates.md`） | 不调 `video_generate` / `image_gen`；`footage_analyze` 一次读全部素材 → 一张方案卡（镜头、字幕、花字、原声、两行价格）→ `video_compose`。默认 40–60 秒、≥3 段时每段至少用一次；结构模板写在技能里不再翻参考文件；合成不查 schema，validate 一次就 submit，提交后不等、一句话收尾。说「剪」「素材」或带视频附件就直接带上视频工具（不再先搜工具）；时间线的嵌套对象以 JSON 文本传来也能读 |
| F8 入口与 App | `entries.json` `footage_edit` 转主入口（免费档可用）；`LightInputBar(allowVideo, maxPhotos: 10)` | 相册多选照片和视频（`pickMultipleMedia`，最多 10 段），单段 >200 MB 跳过并提示；视频按流上传，逐段显示「正在上传第 n/N 段」 |
| F9 通知 | `notifications/*` 新 kind `footage_edit_ready / footage_edit_failed`；`tool/video_compose.py` `poll_compose_job` | 你拍我剪会话的合成落定即推送，链接回对话 |

新工具 `footage_analyze`（`sandbox_required=False`）注册在 build agent 与 video 意图包里。

## 翻译与术语

> - 品牌名 `bossip` 三语都保留原样，不翻。
> - 平台名用英文：Douyin、TikTok、Meituan、Dianping、Xiaohongshu、WeChat。
> - 越南语允许夹英文专有名词（PDF、MB、AI、Light、Pro、OK），不强行造词。
> - 中文版术语不变；英文版复用现有 `en-US` 文案；越南语以英文为源、中文校对语气（对象是小店老板，口语、短句，用「bạn」称呼用户，助理自称「tôi」）。

| 中文 | 英文 | 越南语 | 备注 |
| --- | --- | --- | --- |
| 助理 / 个人助理 | Assistant / Personal assistant | Trợ lý / Trợ lý riêng | 文字助理，tab 名用「Trợ lý」 |
| 帮手 | Helper | Trợ thủ | 助理派出去干活的子任务角色 |
| 任务单 | Task card / Task | Phiếu việc | 「一件一张任务单」= mỗi việc một phiếu |
| 现场 | The work | Hiện trường | 「去现场」= Đến hiện trường |
| 回报 | Report (back) | Báo lại | 「做好了我回报」= Xong tôi báo lại |
| 积分 | Credits | Điểm | 「{{n}} 积分」= {{n}} điểm |
| 套餐 | Plan | Gói | 开通套餐 = Mở gói；餐饮语境的「家庭套餐」用 combo |
| 云电脑 / 云桌面 | Cloud desktop | Máy tính đám mây | 不区分「云电脑」「云桌面」 |
| 省心托管 | Running for you / autopilot | Tự động lo giúp | 「以后省心托管这个」= Từ nay tự động làm việc này；「托管中的事」= Việc đang tự động làm |
| 样片 | Sample | Video mẫu / Mẫu | 图片样例用 Mẫu |
| 成片 | Final video / Clip | Video thành phẩm | |
| 你拍我剪 | You shoot, we cut | Bạn quay, tôi cắt | 入口名 |
| 做一条视频 | Make a video | Làm một video | 入口名 |
| 做菜单 | Make a menu | Làm thực đơn | 入口名 |
| 做海报 | Make a poster | Làm poster | 入口名 |
| 发到抖音 | Post to Douyin | Đăng lên Douyin | |
| 掌柜 / 老板 | Shop owner / you | Chủ quán / bạn | 对用户直接称呼用 bạn |
| 成绩复盘 | Weekly review | Tổng kết tuần | |
| 语音助手 | Voice assistant | Trợ lý giọng nói | 首页卡与语音通话 |
| 首页 | Home | Trang chủ | tab |
| 消息 | Inbox | Tin nhắn | tab 与消息中心 |
| 我的 | Me | Tôi | tab |
| 设置 | Settings | Cài đặt | |
| 授权中心 | Authorization center | Trung tâm ủy quyền | |
| 资源 | Resources | Tài nguyên | |
| 记忆 | Memory | Ghi nhớ | |
| 工作区 | Workspace | Không gian làm việc | |
| 项目 | Project | Dự án | |
| 对话 | Chat / Conversation | Cuộc trò chuyện | 动词「说」用 nói/nhắn |
| 技能 | Skill | Kỹ năng | |
| 档位 | Tier | Mức | 深度 / 专业 / 快速 = Sâu / Chuyên nghiệp / Nhanh |
| 专业（模式） | Pro | Pro | 界面模式名保留英文 |
| 充值 | Top up | Nạp điểm | |
| 退出登录 | Sign out | Đăng xuất | |
| 素材 | Footage / material | Tư liệu | 视频片段用 clip |
| 旁白 | Narration / voiceover | Lời dẫn | |
| 字幕 | Subtitles | Phụ đề | |
| 花字 | On-screen text | Chữ trên hình | |
| 海报 | Poster | Poster | |
| 菜单 | Menu | Thực đơn | |
| 门店 | Shop / store | Cửa hàng / quán | 餐饮口语用 quán |
| 通知 | Notification | Thông báo | |
| 发布 | Publish / post | Đăng | |

### 任务五态

| 中文 | 英文 | 越南语 |
| --- | --- | --- |
| 在做 | In progress | Đang làm |
| 等你 | Needs you | Chờ bạn |
| 停了 | Stopped | Đã dừng |
| 做完了 | Done | Đã xong |
| 出错了 | Failed / Something went wrong | Có lỗi |

### 常用按钮

| 中文 | 英文 | 越南语 |
| --- | --- | --- |
| 确定 | OK | OK |
| 取消 | Cancel | Hủy |
| 保存 | Save | Lưu |
| 删除 | Delete | Xóa |
| 重试 | Retry | Thử lại |
| 继续 | Continue / Resume | Tiếp tục |
| 暂停 | Pause | Tạm dừng |
| 下一步 | Next | Tiếp theo |
| 先跳过 | Skip for now | Để sau |
| 就这样 | That's it | Cứ vậy |
| 开始 | Start | Bắt đầu |
| 返回 | Back | Quay lại |
| 关闭 | Close | Đóng |
| 复制 | Copy | Sao chép |
| 已复制 | Copied | Đã sao chép |
| 加载中… | Loading… | Đang tải… |

越南语术语仍需母语审校。
