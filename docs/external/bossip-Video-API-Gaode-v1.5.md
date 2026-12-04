# bossip 视频创作开放接口文档

| 项目 | 内容 |
|---|---|
| 文档版本 | v1.5 |
| 发布日期 | 2026-11-17 |
| 适用方 | 高德 |
| 接口版本 | `/v1` |
| 维护方 | bossip 技术团队 |

**修订记录**

| 版本 | 日期 | 说明 |
|---|---|---|
| v1.5 | 2026-11-17 | 确认卡支持上传素材：确认卡问题新增 `allow_attachments`；回复确认卡新增 `attachments`（每题一组文件 ID，可只传文件不选选项）；新增 8.4「在确认卡上补素材」；说明确认卡待回复期间不能发送新需求。旧调用方式不受影响 |
| v1.4 | 2026-10-16 | 发送需求新增「预估与预校验」：AI 在分镜与报价确认卡前把整片计划交服务端报价并登记，回复该卡确认选项时按整片总额校验余额与 `max_credits`；查询会话新增 `estimate`；确认卡问题新增 `kind`、选项新增 `estimated_credits`；新增错误码 `INSUFFICIENT_CREDITS_FOR_PLAN`；计费说明新增「计划预校验」 |
| v1.0 | 2026-09-18 | 首版，最小接口集与待确认问题 |
| v1.1 | 2026-09-21 | 回写高德确认结果：轮询为主、服务端调用、成片拉取签名 URL；模型参数改为质量 / 标准 / 灵活三档；固化视频规格默认值；删除已确认问题 |
| v1.3 | 2026-10-13 | 发送需求新增 `max_credits`（本次请求付费步骤预估总额上限，超限在提交生成前拒绝）；查询会话新增 `credit_cap` 状态；新增会话级错误码 `CREDIT_CAP_EXCEEDED` |
| v1.2 | 2026-10-11 | 对外品牌统一为 bossip；档位扩为极致 / 质量 / 标准 / 快速 / 灵活五档，按默认分辨率定价、换分辨率乘倍率与 `medium` 的 720p 选项；新增查询生成档位、查询账户、积分消费记录、消费汇总四个接口；计费说明补充阶梯计费与对账口径（单价见价目表附件） |

---

## 目录

1. [概述](#1-概述)
2. [对接约定](#2-对接约定)
3. [接入准备](#3-接入准备)
4. [通用约定](#4-通用约定)
5. [接口列表](#5-接口列表)
6. [接口详情](#6-接口详情)
7. [消息与部件](#7-消息与部件)
8. [确认卡交互](#8-确认卡交互)
9. [完整调用时序](#9-完整调用时序)
10. [计费说明](#10-计费说明)
11. [遗留事项](#11-遗留事项)
12. [附录 A：错误码](#12-附录-a错误码)
13. [附录 B：事件流（可选）](#13-附录-b事件流可选)

---

## 1. 概述

### 1.1 能力范围

本接口开放 bossip 的对话式视频能力，接入方通过自然语言驱动 AI 完成：

- **视频创作**：给一个主题或讲稿，AI 完成写稿、分镜、逐镜生成、口播校验、合成，输出成片。
- **视频剪辑**：上传素材，用自然语言描述剪辑要求（拼接、转场、片头等），输出成片。

### 1.2 交互模型

接口是**会话式**的，一次视频任务对应一个会话，会话内可多轮修改。

```
上传素材（可选） → 创建会话 → 发送需求 → 轮询消息 → 回复确认卡 → 取得成片 → 结束
```

视频创作涉及付费生成，AI 在花费前会通过**确认卡**向用户确认（讲稿确认、分镜与报价确认）。接入方在自己的界面上展示确认卡并把用户选择回传，详见第 8 节。

### 1.3 名词

| 名词 | 说明 |
|---|---|
| 会话 Session | 一次视频任务的上下文容器，`ses_` 开头 |
| 消息 Message | 会话内的一条用户输入或 AI 回复，`msg_` 开头 |
| 部件 Part | 一条消息里的内容块：文本、确认卡、文件、进度 |
| 确认卡 Question | AI 向用户提出的选择题，`qst_` 开头 |
| 文件 File | 上传的素材或 AI 产出的视频，`fil_` 开头 |

---

## 2. 对接约定

以下为双方已确认的对接方式，接口设计以此为准。

| 项 | 约定 |
|---|---|
| 调用方 | 高德服务端调用，API Key 不下发到客户端 |
| 结果获取 | 轮询消息接口（6.5），建议间隔 2–3 秒；事件流为可选能力，见附录 B |
| 确认卡 | 高德按第 8 节结构自行渲染 |
| 成片交付 | 高德拉取签名下载地址自行存储 |
| 任务回调 | 不需要 Webhook |
| 用户范围 | 仅高德 B 端用户，按高德整体对账，不区分终端用户 |
| 视频规格 | 竖屏 9:16，1080p，成片时长 30 秒以内，不加字幕，不强制片头片尾 |
| 素材 | 由高德上传；无素材时允许 AI 生成画面 |
| 模型参数 | 五档代号 `ultra` / `high` / `medium` / `fast` / `low`（极致 / 质量 / 标准 / 快速 / 灵活），与网页端一致；按档位默认分辨率定价，`resolution` 可选，见 6.3 |
| 调用量 | 日调用 100 以内，峰值每分钟 10 以内 |
| 确认卡超时 | 10 分钟 |
| 数据保留 | 素材与成片保留 30 天 |
| 内容审核 | 高德自行审核成片 |
| 安全 | API Key 鉴权，HTTPS |

上述视频规格已作为高德接入的**默认值**预置，每次请求无需重复传递。个别任务需要不同规格时，在需求文本中说明即可（如"这条做 16:9 横屏"）。

---

## 3. 接入准备

| 项 | 说明 |
|---|---|
| 接口地址 | 测试环境：`https://<待提供>/v1`　生产环境：`https://<待提供>/v1` |
| API Key | 由 bossip 签发，形如 `obx_sk_xxxxxxxx`；泄露请联系 bossip 重置 |
| 网络 | HTTPS，服务端到服务端 |
| 素材格式 | 图片 `jpg/png/webp`，视频 `mp4/mov`，音频 `mp3/wav/m4a`；单文件 ≤ 200 MB |

---

## 4. 通用约定

### 4.1 请求

- 所有请求带请求头 `Authorization: Bearer <API Key>`。
- 请求体与响应体为 `application/json; charset=utf-8`，文件上传为 `multipart/form-data`。
- 字段命名为 `snake_case`，时间为 ISO 8601 UTC 字符串，如 `2026-09-21T08:00:00Z`。

### 4.2 响应

- 成功返回 `2xx`，响应头 `X-Request-Id` 为本次请求唯一标识，排查问题时请提供。
- 失败返回非 `2xx`，响应体统一为：

```json
{
  "error": {
    "code": "SESSION_BUSY",
    "message": "session is busy, abort it first",
    "request_id": "req_01J8ZK..."
  }
}
```

错误码见附录 A。

### 4.3 限流

| 维度 | 额度 |
|---|---|
| 请求频率 | 60 次 / 分钟 |
| 同时处理中的会话 | 5 个 |

按高德预期量（峰值每分钟 10 次以内）留有余量。超限返回 `429`，响应头 `Retry-After` 为建议等待秒数。

### 4.4 幂等

发送需求接口支持 `client_message_id` 幂等键。网络超时重发时带相同的键，服务端返回原结果，不重复执行。

---

## 5. 接口列表

| 序号 | 方法 | 路径 | 说明 |
|---|---|---|---|
| 1 | POST | `/v1/files` | 上传素材 |
| 2 | POST | `/v1/sessions` | 创建会话 |
| 3 | GET | `/v1/sessions/{session_id}` | 查询会话状态 |
| 4 | POST | `/v1/sessions/{session_id}/messages` | 发送需求或修改意见 |
| 5 | GET | `/v1/sessions/{session_id}/messages` | 轮询消息 |
| 6 | POST | `/v1/sessions/{session_id}/questions/{question_id}` | 回复确认卡 |
| 7 | POST | `/v1/sessions/{session_id}/questions/{question_id}/reject` | 拒绝确认卡 |
| 8 | POST | `/v1/sessions/{session_id}/abort` | 中止当前处理 |
| 9 | GET | `/v1/files/{file_id}/content` | 重新获取文件下载地址 |
| 10 | GET | `/v1/models` | 查询生成档位与当前单价 |
| 11 | GET | `/v1/me` | 查询账户余额、本月累计用量与限额 |
| 12 | GET | `/v1/usage` | 积分消费记录查询 |
| 13 | GET | `/v1/usage/summary` | 消费汇总（按日 / 按档位） |

---

## 6. 接口详情

### 6.1 上传素材

`POST /v1/files`

**请求** `multipart/form-data`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| file | 文件 | 是 | 素材文件，≤ 200 MB |

**响应** `201`

```json
{
  "id": "fil_01J8ZK3M...",
  "filename": "road.mp4",
  "mime_type": "video/mp4",
  "size": 10485760,
  "duration_s": 12.4,
  "created_at": "2026-09-21T08:00:00Z"
}
```

| 字段 | 说明 |
|---|---|
| id | 文件 ID，发送需求时放入 `attachments`（6.4）；确认卡允许上传时也可放入回复的 `attachments`（6.6） |
| duration_s | 音视频时长，秒；图片为 `null` |

文件保留 30 天。

---

### 6.2 创建会话

`POST /v1/sessions`

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| title | string | 否 | 会话标题，便于后台查看 |
| quality | string | 否 | 生成档位 `ultra` / `high` / `medium` / `fast` / `low`，缺省 `medium`，见 6.3 |
| resolution | string | 否 | 输出分辨率，缺省为档位默认值；可选值与倍率见 6.3 |
| metadata | object | 否 | 接入方自定义键值，用于对账，最多 16 个键，值为字符串 |

```json
{
  "title": "五一杭州自驾攻略口播",
  "quality": "high",
  "metadata": { "task_id": "t_456" }
}
```

**响应** `201`

```json
{
  "id": "ses_01J8ZK...",
  "title": "五一杭州自驾攻略口播",
  "status": "idle",
  "quality": "high",
  "resolution": "1080p",
  "metadata": { "task_id": "t_456" },
  "credits_used": "0",
  "created_at": "2026-09-21T08:00:00Z",
  "updated_at": "2026-09-21T08:00:00Z"
}
```

| status | 含义 |
|---|---|
| idle | 空闲，可发送新消息 |
| busy | 处理中 |
| error | 上一轮出错，可继续发消息 |

建议一个视频任务一个会话。同一会话内继续发消息即为修改（如"第二段语气轻快一点"）。

---

### 6.3 生成档位

`quality` 与 bossip 网页端的视频档位一致，接入方无需关心底层模型名称。每个档位有默认分辨率，按默认分辨率定价；通过 `resolution` 选择其他分辨率时，单价 × 该档位的分辨率倍率。

| 代号 | 名称 | 默认分辨率 | 可选分辨率（倍率） | 单镜最长 | 说明 |
|---|---|---|---|---|---|
| `ultra` | 极致 | 1080p（×1） | 720p ×0.4、480p ×0.19 | 30 秒 | 长叙事与全模态参考（首尾帧、参考音频），单价最高 |
| `high` | 质量 | 1080p（×1） | 720p ×0.4、480p ×0.19 | 15 秒 | 画质优先，适合正式成片 |
| `medium` | 标准 | 720p（×1） | 1080p ×2、480p ×0.5 | 30 秒 | 日常短视频的均衡选择，**默认** |
| `fast` | 快速 | 768p（×1） | 480p ×0.66 | 15 秒 | 快速生成，支持文字与首尾帧 |
| `low` | 灵活 | 768p（×1） | 512p ×0.7、2K ×1.6 | 15 秒 | 成本最低，适合预览效果 |

成片时长 30 秒以内由多镜拼接完成，档位只影响单镜生成，不限制成片总长。
高德要求 1080p 成片时，`ultra` / `high` 直接使用默认分辨率，`medium` 需传 `resolution: "1080p"`（×2）；`fast` / `low` 最高 768p，仅适合预览。
档位可在会话创建时指定，也可在后续需求文本中切换（如"用质量档重做"）。各档单价与阶梯见价目表附件，当前生效单价可通过 6.11 查询。

---

### 6.4 发送需求

`POST /v1/sessions/{session_id}/messages`

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| text | string | 是 | 自然语言需求或修改意见，≤ 20 KB |
| attachments | string[] | 否 | 素材文件 ID 列表，≤ 20 个 |
| client_message_id | string | 否 | 幂等键，建议用接入方任务 ID + 序号 |
| max_credits | string | 否 | 本次请求允许的最高消耗（积分，十进制字符串，0 < 值 ≤ 1,000,000，最多 6 位小数）。只约束本次需求触发的付费步骤（镜头生成、云端合成、语音转写、生图）的**预估**总额：某一步提交前若「已消耗 + 该步预估」超过它，该步不提交、不产生费用，AI 停下并说明；文本处理不计入。不传则本次请求不设上限，并清除上一次设置 |

```json
{
  "text": "帮我做一条 25 秒的五一杭州自驾攻略口播，用我上传的路况视频做素材",
  "attachments": ["fil_01J8ZK3M..."],
  "client_message_id": "t_456-1",
  "max_credits": "120"
}
```

**响应** `202`

```json
{
  "session_id": "ses_01J8ZK...",
  "user_message_id": "msg_01J8ZK...",
  "assistant_message_id": "msg_01J8ZL..."
}
```

接口立即返回，之后通过 6.5 轮询 `assistant_message_id` 对应的消息获取进展与结果。
一条输入受理后即占用会话，领取前到达的其他新请求也会收到 `409 SESSION_BUSY`。新输入与其 `max_credits` 一起提交。相同 `client_message_id`、正文和附件的重试返回原受理结果，沿用首次受理的额度。
有确认卡待回复时会话同样不接受新需求：请先回复（6.6）或拒绝（6.7）该卡。确认卡要求补素材时，素材随回复一起提交，见 8.4。

**预估与预校验**

AI 在给出「分镜与报价确认」卡之前，会把整片计划交给 bossip 服务端按当前价目与档位重新报价，并登记为本会话的预估。预估包含：计划内每个镜头的生成费、每镜口播校验的转写费，以及（选带转场合成时）云端合成费；**不含**后续因口误或画面文字而重拍的镜头——重拍前会单独报价并再次确认。

- 预估总额写在确认卡的问题文本里，同时以结构化字段出现在卡片上：该问题带 `kind: "plan_confirm"`，「可以」选项带 `estimated_credits`（整片预估积分，十进制字符串），见 8.2。
- 随时可通过 6.9 的 `estimate` 字段查询：`exceeds_cap` 表示「预估 + 本次请求已消耗」是否超过 `max_credits`；`balance_sufficient` / `shortfall` 表示当前余额是否足够、还差多少。
- 接入方回复「可以」（6.6）时作为硬校验：余额不足整片预估返回 `402 INSUFFICIENT_CREDITS_FOR_PLAN`（`details.required / available / shortfall`）；超过 `max_credits` 返回 `402 CREDIT_CAP_EXCEEDED`（`details.expected` 为整片预估，并记入 `credit_cap.exceeded`，`step` 为 `plan`）。两种情况都不进入生成、不产生费用，卡片仍为 `pending`；充值或在下一条需求提高 `max_credits` 后，可再次回复同一张卡。
- AI 自己发现预估已超出余额或 `max_credits` 时不会出卡，而是在回复中说明差额并给出缩减镜头数 / 时长或换档的方案。

预估按登记时的价目计算；实际扣费仍以每一步完成时的报价为准（第 10 节）。此前的逐步校验保持不变：确认后每一镜提交前仍按「已消耗 + 该步预估 ≤ max_credits」检查。

---

### 6.5 轮询消息

`GET /v1/sessions/{session_id}/messages`

**查询参数**

| 参数 | 必填 | 说明 |
|---|---|---|
| after | 否 | 消息 ID，只返回其后的消息（含该消息本身的最新状态） |
| limit | 否 | 默认 50 |

建议间隔 2–3 秒。响应体结构见第 7 节。

**轮询逻辑**

1. 发送需求后，以 `after=<user_message_id>` 轮询。
2. 每次取回 AI 消息（`role=assistant`），按 `parts` 更新界面：文本追加显示、出现 `status=pending` 的确认卡则渲染并等待用户、出现 `role=final` 的文件即为成片。
3. AI 消息 `finish` 不为 `null` 即本轮结束，停止轮询。

也可用 `GET /v1/sessions/{session_id}` 只看 `status`，`idle` 后再拉一次消息。

---

### 6.6 回复确认卡

`POST /v1/sessions/{session_id}/questions/{question_id}`

**请求**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| answers | string[][] | 是 | 与确认卡 `questions` 顺序一一对应，每项为选中的选项 `label` 数组 |
| attachments | string[][] | 否 | 与确认卡 `questions` 顺序一一对应，每项为该题上传的文件 ID 数组（来自 6.1）。只有 `allow_attachments=true` 的题可以带文件，其它题传空数组；整张卡都不带文件时省略此字段 |

```json
{ "answers": [ ["可以"], ["带转场和动效字幕（约 120 积分）"] ] }
```

带素材的回复（第 1 题上传两张商品图、不选选项；第 2 题照常选择）：

```json
{
  "answers": [ [], ["配字幕"] ],
  "attachments": [ ["fil_01J8ZK3M...", "fil_01J8ZK4P..."], [] ]
}
```

- 单选题数组长度为 1，多选题可多个。
- 确认卡 `custom=true` 时，可填写选项之外的自由文本，如 `["缩短到 20 秒左右"]`。
- 每道题必须有回答：选了选项、填了文本，或（`allow_attachments=true` 时）带了文件，三者至少其一。带文件的题 `answers` 对应项可以是空数组。
- `attachments` 的数组个数必须与 `questions` 相同；同一题内文件 ID 不能重复；整张卡合计不超过 32 个文件。
- 文件必须已上传成功且属于本工作区。给不允许上传的题带文件、文件不存在或不属于本工作区，均返回 `400 INVALID_REQUEST`，卡片状态不变（仍为 `pending`），修正后可再次回复。

**响应** `200` `{ "ok": true }`

确认卡已回复或已超时返回 `409 INTERACTION_RESOLVED`。

回复带 `kind: "plan_confirm"` 的「分镜与报价确认」卡、且选中带 `estimated_credits` 的选项时，服务端先按整片预估校验：余额不足返回 `402 INSUFFICIENT_CREDITS_FOR_PLAN`，超过 `max_credits` 返回 `402 CREDIT_CAP_EXCEEDED`；两者都不改变卡片状态（仍为 `pending`），见 6.4「预估与预校验」。选择其它选项或自由文本不触发校验。

---

### 6.7 拒绝确认卡

`POST /v1/sessions/{session_id}/questions/{question_id}/reject`

用户不想继续时调用。AI 停止当前流程并说明，之后可发新消息继续。

**响应** `200` `{ "ok": true }`

---

### 6.8 中止当前处理

`POST /v1/sessions/{session_id}/abort`

**响应** `200`

```json
{ "ok": true, "aborted": true }
```

中止请求会取消已受理、尚未领取的输入，并停止正在运行的回合。任一项生效即返回 `aborted=true`。之后发送的新消息单独受理。已提交的付费生成按原订单处理。

---

### 6.9 查询会话

`GET /v1/sessions/{session_id}`

响应结构同 6.2，另含 `credit_cap`（当前请求的消耗上限状态，未设上限时为 `null`）与 `estimate`（AI 登记的整片预估，尚未登记时为 `null`）。

```json
"credit_cap": {
  "max_credits": "120",
  "spent": "45.5",
  "remaining": "74.5",
  "since": "2026-10-13T08:00:00Z",
  "exceeded": null
}
```

某一步因超限被拒绝后 `exceeded` 变为 `{ "code": "CREDIT_CAP_EXCEEDED", "step": "generation" | "compose" | "plan", "expected": "33.6", "spent": "100", "at": "…" }`，会话回到 `idle`，AI 的回复会说明原因；`step` 为 `plan` 时是回复分镜与报价确认卡被拒（6.4），卡片仍可回复。接入方可提高 `max_credits` 重新发送需求（同一会话内继续即可，已生成的镜头会复用）。`credits_used` 为本会话累计消耗积分。

```json
"estimate": {
  "total": "233.1",
  "items": [
    { "kind": "generation", "shot": 1, "model": "wan3.0-video", "resolution": "1080p", "seconds": 12, "credits": "43.2" },
    { "kind": "transcribe", "shot": 1, "model": "fun-asr", "resolution": null, "seconds": 12, "credits": "0.05" },
    { "kind": "compose", "shot": null, "model": null, "resolution": "1080p", "seconds": 58, "credits": "0.09" }
  ],
  "exceeds_cap": false,
  "balance_sufficient": true,
  "shortfall": "0",
  "created_at": "2026-10-16T08:00:00Z",
  "confirmed_at": null
}
```

| 字段 | 说明 |
|---|---|
| total | 整片预估积分（十进制字符串），为 `items[].credits` 之和 |
| items | 计划内每个付费步骤：`kind` 为 `generation`（镜头生成）/ `transcribe`（口播转写）/ `compose`（云端合成）；`shot` 镜头序号；`seconds` 计划秒数；`credits` 该步预估 |
| exceeds_cap | 「预估 + 本次请求已消耗」是否超过 `max_credits`；未设上限时为 `false` |
| balance_sufficient / shortfall | 当前余额是否足够支付整片预估，不足时还差多少（积分） |
| created_at / confirmed_at | 登记时间；接入方确认分镜与报价卡的时间，未确认为 `null` |

预估在每次 AI 重新规划（修改拆段、换模型或分辨率）后更新；重拍不计入。

---

### 6.10 重新获取文件下载地址

`GET /v1/files/{file_id}/content`

**响应** `302` 跳转至签名下载地址，有效期 24 小时。消息中的 `url` 过期后用此接口重新获取。

---

### 6.11 查询生成档位

`GET /v1/models`

返回当前账户的档位、默认分辨率、分辨率倍率与阶梯状态。`base_price` 为**运行时计费单价**（第一阶梯，默认分辨率下每成片秒积分）；`base_prices` 为三个阶梯的单价；`ladder` 为本月该档位按累计用量所处阶梯（月末对账按此返还差额）。

```json
{
  "currency": "CNY",
  "unit": "credits_per_output_second",
  "tariff_version": "2026-10-11.1",
  "billing_month": "2026-10",
  "ladder": {
    "billing": "charged at ladder 1; the ladder difference is rebated after month end",
    "video_thresholds": [5000, 20000],
    "llm_thresholds": [50000000, 200000000],
    "llm_ladder": 1,
    "month_llm_tokens": 12840000
  },
  "tiers": [
    { "quality": "ultra",  "name": "极致", "available": true, "default_resolution": "1080p", "max_shot_seconds": 30,
      "base_price": "8.30", "base_prices": ["8.30", "7.10", "5.90"], "multipliers": { "1080p": "1", "720p": "0.4", "480p": "0.19" },
      "ladder": 1, "month_output_seconds": 0 },
    { "quality": "high",   "name": "质量", "available": true, "default_resolution": "1080p", "max_shot_seconds": 15,
      "base_price": "5.55", "base_prices": ["5.55", "4.70", "3.90"], "multipliers": { "1080p": "1", "720p": "0.4", "480p": "0.19" },
      "ladder": 1, "month_output_seconds": 1200 },
    { "quality": "medium", "name": "标准", "available": true, "default_resolution": "720p",  "max_shot_seconds": 30,
      "base_price": "1.40", "base_prices": ["1.40", "1.20", "1.00"], "multipliers": { "720p": "1", "1080p": "2", "480p": "0.5" },
      "ladder": 1, "month_output_seconds": 3450 },
    { "quality": "fast",   "name": "快速", "available": true, "default_resolution": "768p",  "max_shot_seconds": 15,
      "base_price": "0.80", "base_prices": ["0.80", "0.70", "0.60"], "multipliers": { "768p": "1", "480p": "0.66" },
      "ladder": 1, "month_output_seconds": 0 },
    { "quality": "low",    "name": "灵活", "available": true, "default_resolution": "768p",  "max_shot_seconds": 15,
      "base_price": "0.25", "base_prices": ["0.25", "0.20", "0.20"], "multipliers": { "768p": "1", "512p": "0.7", "2k": "1.6" },
      "ladder": 1, "month_output_seconds": 0 }
  ],
  "text_models": [
    { "tier": "medium", "name": "专业档", "input": "10.2", "output": "51", "cache_read": "1.19",
      "prices": { "input": ["10.2", "8.7", "7.2"], "output": ["51", "43.5", "36"], "cache_read": ["1.19", "1.02", "0.84"] } }
  ],
  "compose": { "per_second": { "480p": "0.000375", "720p": "0.00075", "1080p": "0.0015", "2k": "0.003", "4k": "0.006" },
               "min_seconds": 60, "round_seconds": 60 }
}
```

| 字段 | 说明 |
|---|---|
| base_price | 默认分辨率下每成片秒积分（第一阶梯）；实际单价 = base_price × multipliers[resolution] |
| ladder | 本月该档位当前所处阶梯（1 / 2 / 3），按当月累计成片秒数与 `video_thresholds` 判定 |
| available | 该档位在当前环境是否可用（不可用的档位不能创建会话） |
| text_models | 文本模型三档（`prices` 为三阶梯），运行时按第一阶梯计费 |

---

### 6.12 查询账户

`GET /v1/me`

```json
{
  "account_id": "acc_01J8ZK...",
  "name": "高德",
  "balance": "18234.5",
  "billing_month": "2026-10",
  "month_usage": {
    "output_seconds": { "high": 1200, "medium": 3450 },
    "llm_tokens": 12840000,
    "credits": "17655"
  },
  "limits": { "requests_per_minute": 60, "concurrent_sessions": 5 }
}
```

`balance` 为当前可用积分；`month_usage` 为本自然月累计（用于判断阶梯），每月 1 日归零。

---

### 6.13 积分消费记录

`GET /v1/usage`

**查询参数**

| 参数 | 必填 | 说明 |
|---|---|---|
| from / to | 否 | ISO 8601 时间范围，缺省最近 7 天，最长 92 天 |
| session_id | 否 | 只看某个会话 |
| task_id | 否 | 按会话 `metadata.task_id` 过滤 |
| kind | 否 | `video_generate` / `video_compose` / `chat` / `video_transcribe` / `image_gen` |
| cursor / limit | 否 | 游标分页，`limit` 默认 100、最大 500；按时间倒序 |

**响应**

```json
{
  "items": [
    {
      "id": "usage_01J8ZK...",
      "created_at": "2026-10-10T08:12:30Z",
      "session_id": "ses_01J8ZK...",
      "task_id": "t_456",
      "kind": "video_generate",
      "model": "wan3.0-video",
      "quality": "medium",
      "resolution": "1080p",
      "quantity": { "seconds": 12 },
      "base_price": "1.40",
      "multiplier": "2",
      "unit_price": "2.800000000000",
      "ladder": 1,
      "credits": "33.6",
      "status": "charged"
    },
    {
      "id": "usage_01J8ZL...",
      "created_at": "2026-10-10T08:20:05Z",
      "session_id": "ses_01J8ZK...",
      "task_id": "t_456",
      "kind": "chat",
      "subkind": "chat",
      "model": "openai/gemini-3.8-flash",
      "model_tier": "medium",
      "quantity": { "input_tokens": 38210, "output_tokens": 5120, "cached_tokens": 12000 },
      "ladder": 1,
      "credits": "0.66",
      "status": "charged"
    },
    {
      "id": "usage_01J8ZM...",
      "created_at": "2026-10-10T08:25:40Z",
      "session_id": "ses_01J8ZK...",
      "task_id": "t_456",
      "kind": "video_compose",
      "resolution": "720p",
      "quantity": { "seconds": 61, "billed_seconds": 120 },
      "unit_price": "0.00075",
      "credits": "0.09",
      "status": "charged"
    }
  ],
  "next_cursor": "eyJpZCI6..."
}
```

聊天用量中的 `quantity.cached_tokens` 是报告的缓存读取词元数。明确未命中时为 `0`，缺少读取明细时省略该字段。

`quantity.billed_seconds` 为计费秒数（云端合成按整分钟向上取整）。`kind=chat` 时 `subkind` 标明文本调用的具体用途（`chat` / `title` / `suggestions` / `compaction` 等），均按文本模型价目计费。

| status | 含义 |
|---|---|
| charged | 已扣积分 |
| pending | 调用进行中，尚未结算 |
| free | 不收费（上游未扣费的失败任务） |

记录在任务完成后 1 分钟内可查，保留 180 天。

---

### 6.14 消费汇总

`GET /v1/usage/summary?month=2026-10&group_by=quality|day`

```json
{
  "month": "2026-10",
  "group_by": "quality",
  "rows": [
    { "quality": "high",   "output_seconds": 1200, "credits": "6660", "ladder": 1, "ladder_credits": "6660" },
    { "quality": "medium", "output_seconds": 3450, "credits": "4830", "ladder": 1, "ladder_credits": "4830" },
    { "kind": "video_compose", "billed_seconds": 5700, "credits": "4.275", "events": 95 },
    { "kind": "chat", "tokens": 12840000, "credits": "131", "events": 410 }
  ],
  "total_credits": "11625.275",
  "ladder_credits": "11490",
  "ladder_rebate": { "status": "pending", "credits": "0" }
}
```

`ladder_credits` 为按阶梯口径重算的应付；`ladder_rebate` 为月末对账后的阶梯折让（按第一阶梯预扣、次月返还），对账完成后 `status` 变为 `settled` 并给出返还积分与 `settled_at`。`group_by=day` 时 `rows` 为按日的 `events` / `output_seconds` / `credits`。

---

## 7. 消息与部件

### 7.1 消息结构

```json
{
  "data": [
    {
      "id": "msg_01J8ZL...",
      "role": "assistant",
      "finish": null,
      "error": null,
      "created_at": "2026-09-21T08:00:05Z",
      "updated_at": "2026-09-21T08:00:12Z",
      "parts": [ ... ]
    }
  ],
  "has_more": false
}
```

| 字段 | 说明 |
|---|---|
| role | `user` 用户消息，`assistant` AI 回复 |
| finish | `null` 处理中；`stop` 已完成；`error` 出错；`aborted` 被中止 |
| error | 出错时 `{ "code": "...", "message": "..." }`，见附录 A |
| parts | 内容部件数组，按产生顺序排列，处理中会不断追加与更新 |

### 7.2 部件类型

接入方需处理以下四种，其他 `type` 忽略即可。

**文本 `text`**

```json
{ "type": "text", "id": "prt_01...", "text": "好的，先给你写讲稿。\n\n## 讲稿\n..." }
```
Markdown 格式。同一部件的 `text` 在处理中会增长，按 `id` 覆盖更新。

**确认卡 `question`**

```json
{
  "type": "question",
  "id": "prt_02...",
  "question_id": "qst_01J8ZM...",
  "status": "pending",
  "expires_at": "2026-09-21T08:10:00Z",
  "questions": [ ... ]
}
```
`status`：`pending` 待回复；`answered` 已回复；`rejected` 已拒绝；`timeout` 超时。结构详见第 8 节。

**文件 `file`**

```json
{
  "type": "file",
  "id": "prt_03...",
  "file": {
    "id": "fil_01J8ZN...",
    "filename": "final_1080p.mp4",
    "mime_type": "video/mp4",
    "size": 24117248,
    "duration_s": 26.2,
    "width": 1080,
    "height": 1920,
    "url": "https://.../signed?...",
    "role": "final"
  }
}
```
`role`：`final` 成片；`intermediate` 单镜或中间产物；`input` 素材回显。`url` 有效期 24 小时。

**进度 `progress`**

```json
{ "type": "progress", "id": "prt_04...", "stage": "generating", "detail": "正在生成第 2/4 镜", "percent": 40 }
```
`stage`：`scripting` 写稿、`planning` 分镜、`generating` 生成镜头、`transcribing` 口播校验、`composing` 合成。可选展示。

---

## 8. 确认卡交互

### 8.1 何时出现

| 场景 | 确认卡 | 说明 |
|---|---|---|
| 视频创作 | 讲稿确认 | AI 写完讲稿后，确认内容与成片风格 |
| 视频创作 | 分镜与报价确认 | 展示每镜画面、时长与总价，用户确认后才开始付费生成。问题带 `kind: "plan_confirm"`，「可以」选项带 `estimated_credits`；回复该选项时按整片预估校验余额与 `max_credits`（6.4） |
| 视频创作（条件） | 口播校验结果 | 生成后转写发现口误时，确认重拍或接受 |
| 视频创作（条件） | 合成确认 | 合成费用高于报价或用户中途改风格时 |
| 视频剪辑 | 剪辑方案确认 | 通常一张，简单任务可能没有 |

一次创作通常 2 张卡。**用户确认分镜与报价前不产生生成费用。**

### 8.2 数据结构

```json
{
  "question_id": "qst_01J8ZM...",
  "status": "pending",
  "expires_at": "2026-09-21T08:10:00Z",
  "questions": [
    {
      "header": "成稿",
      "question": "讲稿如上，可以开始分镜吗？",
      "options": [
        { "label": "可以", "description": "" },
        { "label": "需要修改", "description": "" }
      ],
      "multiple": false,
      "custom": true,
      "allow_attachments": false
    },
    {
      "header": "成片风格",
      "question": "选择成片方式",
      "options": [
        { "label": "无特效拼接（免费）", "description": "" },
        { "label": "带转场和动效（约 120 积分）", "description": "预估价，以实际合成为准" }
      ],
      "multiple": false,
      "custom": false,
      "allow_attachments": false
    }
  ]
}
```

| 字段 | 说明 |
|---|---|
| questions | 一张卡 1–4 个问题，推荐答案排在 `options` 第一位 |
| header | 问题短标题 |
| multiple | 是否多选 |
| custom | 是否允许用户输入选项之外的文本 |
| allow_attachments | 该题是否可以上传素材作为回答。`true` 时请在该题下提供上传入口，文件经 6.1 上传后把文件 ID 放入回复的 `attachments`（6.6）；`false` 时不要展示上传入口 |
| kind | 可选，问题类型。目前只有 `plan_confirm`：分镜与报价确认，其确认选项的回复会按整片预估做硬校验（6.4）；其它问题不带此字段 |
| options[].estimated_credits | 可选，选中该项所承诺的预估积分（十进制字符串，与服务端报价一致），只出现在会产生费用的选项上；接入方可用它展示「约 N 积分」 |
| expires_at | 超时时间，10 分钟。超时按拒绝处理，AI 停下，用户可再发消息继续 |

分镜与报价确认卡的问题示例：

```json
{
  "header": "分镜与报价",
  "question": "共 5 镜 58 秒，整片预估 233.1 积分（含转写与合成），可以开始生成吗？",
  "kind": "plan_confirm",
  "options": [
    { "label": "可以", "description": "", "estimated_credits": "233.1" },
    { "label": "修改拆段或 prompt", "description": "" },
    { "label": "更换模型、分辨率或素材", "description": "" }
  ],
  "multiple": false,
  "custom": true
}
```

确认卡正文（讲稿全文、分镜表、报价明细）在同一消息中位于卡片之前的 `text` 部件里，需一并展示。

### 8.3 渲染建议

- 每个问题渲染为单选或多选组，`custom=true` 时增加"自己输入"框。
- `allow_attachments=true` 的问题增加上传入口（见 8.4）；为 `false` 时不要展示，卡片文案中出现的「附件按钮」指的就是这个入口。
- 展示 `expires_at` 倒计时，超时后禁用提交。
- 提交时按问题顺序组装 `answers`，调用 6.6。
- 提交后继续轮询，卡片 `status` 变为 `answered` 后收起。

### 8.4 在确认卡上补素材

AI 发现缺少必要素材（例如商品实物图、人物照片、门店照片）时，会出一张 `allow_attachments=true` 的确认卡请用户补充。此时会话在等待这张卡，**不能用 6.4 另发一条带附件的消息**（会返回 `409 SESSION_BUSY`），素材要随卡片回复提交：

```
1. 轮询到确认卡，某题 allow_attachments=true     → 在该题下展示上传入口
2. 用户选好文件：POST /v1/files（每个文件一次）   → 得到 fil_A、fil_B
3. POST /v1/sessions/{id}/questions/{question_id}
   { "answers": [ [] ], "attachments": [ ["fil_A", "fil_B"] ] }
4. 继续轮询；AI 以这些文件为素材继续当前任务
```

- 上传与回复是两步：先全部上传成功，再提交回复。上传耗时计入卡片 10 分钟有效期，建议用户选好文件后立即上传。
- 通过卡片提交的文件与发送需求时 `attachments` 里的文件等效，AI 可以直接看到并用作生成参考。
- 用户没有素材可传时，请让其选择卡片上的其它选项或填写文字说明，不要提交「已上传」这类选项而不带文件——AI 无法区分，只能再次询问。
- 如果一开始就有素材（例如商品详情图），建议在发送需求（6.4）时就放进 `attachments`，可以省掉这一轮确认。

---

## 9. 完整调用时序

```
高德服务端                                     bossip
  │  POST /v1/files (road.mp4)                  │
  │◄─ 201 fil_A                                 │
  │  POST /v1/sessions  {quality:"high"}        │
  │◄─ 201 ses_1                                 │
  │  POST /v1/sessions/ses_1/messages           │  text="25秒杭州自驾攻略口播", attachments=[fil_A]
  │◄─ 202  msg_u1 / msg_a1                      │
  │  GET  .../messages?after=msg_u1  (每 2–3 秒) │
  │◄─ msg_a1: text(讲稿)                        │
  │◄─ msg_a1: text(讲稿) + question(pending)    │
  │   ── 用户在高德界面选择 ──                    │
  │  POST .../questions/qst_1  {answers}        │
  │  GET  .../messages?after=msg_u1             │
  │◄─ msg_a1: … + text(分镜表+报价) + question   │
  │  POST .../questions/qst_2  {answers}        │
  │  GET  .../messages?after=msg_u1             │
  │◄─ msg_a1: … + progress(generating 2/4)      │
  │◄─ msg_a1: … + progress(composing)           │
  │◄─ msg_a1: … + file(role=final), finish=stop │  ← 停止轮询，拉取 url 存储
  │                                             │
  │  POST /v1/sessions/ses_1/messages           │  text="第三段语气轻快一点"   ← 修改轮，流程同上
```

参考耗时：写稿与分镜约 30–60 秒；每镜生成约 1–3 分钟，多镜并行；合成约 1–2 分钟。一条 30 秒以内成片端到端约 4–8 分钟。

---

## 10. 计费说明

| 项 | 说明 |
|---|---|
| 计费单位 | 积分（1 积分 = 1 元），由合同预充到高德账户 |
| 费用点 | 镜头生成（主要，按档位 × 成片秒）、云端合成（选"带转场"风格时，按成片秒计价，计费秒数向上取整到整分钟，按输出分辨率分档）、文本对话（按 token，极少） |
| 阶梯 | 按自然月累计成片秒数累进，每月 1 日归零；先按第一阶梯预扣，月末对账后差额次月返还。阈值与各档单价见价目表附件 |
| 计费原则 | 凡在 bossip 上游渠道实际产生扣费的消耗均按价目表计费；上游未扣费的不计费 |
| 确认机制 | 分镜与报价确认卡明示生成总价，用户确认后才开始镜头生成；确认卡之前的讲稿、分镜等文本处理已按 token 计费，超时或拒绝不退 |
| 生成失败 | 以上游供应商是否实际扣费为准：未扣费则不收费，已扣费则按价目表收取 |
| 修改轮 | 每次修改按实际重生成的镜头秒数与文本消耗计费，无免费次数 |
| 余额不足 | 发送需求返回 `402`；处理中 AI 消息 `error.code` 为 `INSUFFICIENT_CREDITS` |
| 单次上限 | 发送需求时传 `max_credits`，付费步骤预估超限即拒绝提交（不产生该步费用）；状态见 `GET /v1/sessions/{id}` 的 `credit_cap`，错误码 `CREDIT_CAP_EXCEEDED` |
| 计划预校验 | 分镜与报价确认卡前，AI 登记整片预估（计划内镜头 + 转写 + 合成，不含重拍）；回复该卡确认选项时按整片总额校验余额与 `max_credits`，不足返回 `402 INSUFFICIENT_CREDITS_FOR_PLAN`、超限返回 `402 CREDIT_CAP_EXCEEDED`，都不进入生成；预估见 `GET /v1/sessions/{id}` 的 `estimate` |
| 消耗查询 | 会话级 `GET /v1/sessions/{id}` 的 `credits_used`；明细 `GET /v1/usage`；月汇总 `GET /v1/usage/summary` |
| 对账 | 以 bossip 账单为准，按会话 `metadata.task_id` 关联；消费记录保留 180 天 |

各档位单价、阶梯阈值与附加条款见《bossip 视频创作开放接口 价目表》附件。

---

## 11. 遗留事项

| 序号 | 事项 | 责任方 | 说明 |
|---|---|---|---|
| 1 | 测试 / 生产环境地址与 API Key | bossip | 测试环境 `https://gaode.bossipai.com.cn`（已含五档与 `resolution`）；生产地址与正式 Key 签约后提供 |
| 2 | 各档位单价 | 双方商务 | 已出价目表附件（2026-10-10），待签署 |
| 3 | 开发周期与联调时间 | bossip | 由开发方（麦兔）评估后另行同步 |
| 4 | `fast` / `low` 档最高 768p | 高德 | 与 1080p 要求不符，请确认是否需要开放这两档；不需要则接口只接受 `ultra` / `high` / `medium` |
| 5 | 阶梯累计口径 | 双方商务 | 接口实现为**按档位分别累计**（`/v1/models` 的 `ladder` 按档位给出）；如需合计口径需另行约定 |

---

## 12. 附录 A：错误码

| HTTP | code | 含义 | 处理建议 |
|---|---|---|---|
| 400 | `INVALID_REQUEST` | 参数错误，`message` 说明字段 | 修正参数 |
| 401 | `UNAUTHORIZED` | API Key 缺失或无效 | 检查 Key |
| 402 | `INSUFFICIENT_CREDITS` | 积分不足 | 联系充值 |
| 402 | `INSUFFICIENT_CREDITS_FOR_PLAN` | 回复分镜与报价确认卡时余额不足整片预估；`details` 含 `required` / `available` / `shortfall` | 充值后再次回复同一张卡，或让 AI 缩减计划 |
| 404 | `NOT_FOUND` | 会话或文件不存在 | 检查 ID |
| 409 | `SESSION_BUSY` | 会话处理中 | 等待 `idle` 或先中止 |
| 409 | `INTERACTION_RESOLVED` | 确认卡已回复或已超时 | 刷新状态 |
| 409 | `DUPLICATE_CLIENT_MESSAGE_ID` | 幂等键重复但内容不同 | 换新的幂等键 |
| 413 | `PAYLOAD_TOO_LARGE` | 文件或文本超限 | 压缩后重试 |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | 素材格式不支持 | 转换格式 |
| 429 | `RATE_LIMITED` | 触发限流 | 按 `Retry-After` 重试 |
| 500 | `INTERNAL_ERROR` | 服务内部错误 | 携带 `request_id` 联系 bossip |
| 503 | `LLM_UNAVAILABLE` | 上游模型暂不可用 | 稍后重试 |
| 402 / — | `CREDIT_CAP_EXCEEDED` | 付费步骤或整片预估超过本次请求的 `max_credits`，未提交。回复分镜与报价确认卡时作为 `402` 返回（`details.step` 为 `plan`，`expected` 为整片预估）；其它步骤出现在 `credit_cap.exceeded.code` | 提高上限后重新发送需求（再次回复同一张卡即可继续） |

---

## 13. 附录 B：事件流（可选）

高德当前采用轮询，本节仅供后续需要更低延迟时参考，不在首期联调范围。

`GET /v1/sessions/{session_id}/events`，`Accept: text/event-stream`，查询参数 `after=<事件 id>` 断线续传。
推送与第 7 节部件对应的事件：`session.status`、`message.delta`、`message.updated`、`question.asked`、`question.resolved`、`progress`、`file.created`、`session.error`。每 20 秒一条 `: ping` 保活。

---

*本文档为对接稿，接口地址、单价与限额以正式协议为准。技术问题请联系 bossip 技术对接人。*
