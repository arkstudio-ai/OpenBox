# 语音通话总规格：体验、状态机、协议、文案

本文是语音通话的跨端契约，覆盖状态机、协议、文案和验收范围。服务端、Web 与 App 的源码位置见[实现入口](#实现入口)。

文中“现有”指已核对的源码；其余为待实现要求。所有事件名、字段名、文案 key 以本文为准，三端不得各自另起名字。

## 1. 体验目标

用户点一下就在和个人助理“打电话”：接通有声音、说话有反应、它去办事会先应答、办完主动开口、随时能打断、挂断干脆。具体要求：

1. **接通像接通**：按下后 1 秒内听到接通音并看到“已接通”，紧接着助理打招呼（“嗨，我在，你说。”）。
2. **听得见它在听**：说话时球体随音量起伏；停下 0.5 秒内它开始回应或开始去办。
3. **办事先应答**：涉及项目、任务、记忆的请求，它先说“好，我看一下”，再去问文字版助理；结果回来后它主动开口“我这边查到了……”。
4. **等得明白**：超过 20 秒还没结果，它说一句“还在办，好了我马上告诉你”；用户这期间可以继续聊别的。
5. **打断即停**：用户一开口，它立刻停（目标 200 ms 内停止播放）。2026-10-07 实测：从开口到 `playback.clear` 中位 0.80 秒（供应商 VAD 在模型说话时较慢），客户端收到后立即停播；要达到 200 ms 需在真机调好客户端即时压低音量的阈值，见方案文档 §7.1。
6. **一个脑子**：电话里说的和文字里写的是同一轮对话；通话中文字界面照常出现这一轮。通话界面本身不显示对话文字——像打电话一样只听不看；要看文字去对话页。
7. **不挡事**：PC 是一个小悬浮窗，可以收成一条小药丸；手机上收起后变成顶部通话条，其它页面照常用，随时点回来。
8. **挂断干脆**：挂断立即停止收音和播放，1 秒内显示时长与费用；如果还有没办完的事，告诉用户“结果会写在对话里”。

## 2. 术语

| 词 | 含义 |
| --- | --- |
| 前台 | 百炼 `qwen3.8-omni-flash-realtime` 实时模型：听、判停、打断、寒暄、口播 |
| 后台 / 个人助理 | 现有文字版个人助理（主会话 + Inbox + 工具），`backend/assistant/*` |
| 通话 `VoiceCall` | 一次从接通到挂断的会话；一个用户同时只能有一通 |
| 语音轮次 `VoiceTurn` | 前台把用户一句话交给后台的一次 `assistant_ask` 调用，对应主会话的一条用户消息和一条回复 |
| 口播稿 | 后台这一轮的回复文本，经清洗后交给前台念 |
| 固定短语 | 服务端触发、前台模型按指定文本原样说出的短句（打招呼、还在办、结果在对话里、积分用完了）：`response.create` 带 `response.instructions`，与通话同一个声音，实测 0.6 秒出声 |
| 空闲窗口 | 前台既没有在生成/播报、用户也没有在说话的时刻；晚到的结果只能在这里注入 |

## 3. 一通电话的时间线

```
用户          客户端                      后端 /ws/assistant/voice              百炼前台            个人助理
 │ 点“通话”     │                                 │                                 │                  │
 │─────────────►│ 申请麦克风；响回铃音“嘟——”         │                                 │                  │
 │              │ POST /api/auth/ticket {audience:voice}                            │                  │
 │              │──── ws 连接 ?ticket= ───────────►│ 校验票据/并发/积分                │                  │
 │              │   （一直响回铃音）                 │── 连接 + session.update(tools) ─►│                  │
 │              │                                 │── response.create(招呼语) ──────►│                  │
 │              │                                 │◄── 招呼语音频（先攒在服务端）─────│                  │
 │              │◄── ready + 整段招呼语 ─────────────│ 招呼语生成完（≤8 s）才“接听”      │                  │
 │              │ 停回铃音，播招呼语（期间上行不送模型）│                                 │                  │
 │ “帮我看看贪吃蛇进展”                             │                                 │                  │
 │─────────────►│── PCM16 16k 100ms/包 ──────────►│── input_audio_buffer.append ───►│                  │
 │              │◄── phase:listening ───────────────────────────────────────────────│                  │
 │              │◄── playback.clear（speech_started 时）                              │                  │
 │              │◄── phase:thinking ──────────────│◄── speech_stopped ──────────────│                  │
 │              │◄── phase:speaking + 二进制 24k 音频（“好，我看一下”）◄── response ──│                  │
 │              │◄── turn{accepted} + phase:working ◄── function_call assistant_ask │                  │
 │              │                                 │── accept_turn(entrypoint=assistant_voice) ────────►│
 │              │   文字界面出现这条用户消息          │   wait_for_inbox_terminal        │                  │
 │              │◄── phase:working(late) + “还在办”（>20 s、空闲窗口，response 级指令）  │                  │
 │              │                                 │◄── turn.finished / result_message_id ─────────────│
 │              │                                 │── function_call_output（立即）    │                  │
 │              │                                 │── response.create(逐字朗读)（空闲）►│                  │
 │              │◄── turn{delivered} + 二进制音频（“我这边查到了……”）◄──────────────│                  │
 │ 点“挂断”      │── {type:stop} ─────────────────►│── response.cancel；等最后用量 ≤2 s │                  │
 │              │◄── ended{reason:hangup, duration, cost} ；ws 关闭 1000                │                  │
```

## 4. 状态机

### 4.1 客户端通话状态（PC 与手机完全一致）

```
idle ──start()──► requesting_mic ──granted──► connecting ──ready──► connected ──stop()──► ending ──ended──► ended
                        │ denied/missing/busy                │ error/limit/close                           │
                        └──────────────► ended(reason)       └───────────► ended(reason) ◄──────────────────┘
```

`connected` 内的 `phase`（由服务端 `phase` 事件决定，客户端不自行推断）：

| phase | 含义 | 界面文案 key |
| --- | --- | --- |
| `greeting` | 刚接通，固定短语打招呼中 | `voice:state.greeting` |
| `listening` | 在听 | `voice:state.listening` |
| `thinking` | 用户说完，前台在生成 | `voice:state.thinking` |
| `speaking` | 前台在播报 | `voice:state.speaking` |
| `working` | 有语音轮次挂起（后台在办）；`late=true` 时显示“还在办…” | `voice:state.working` / `voice:state.late` |

`working` 与 `listening/speaking` 可以同时成立（用户可以边等边聊）；界面以 `phase` 为主、`working` 为副标记（小字或图标），见各端文档。

客户端本地标记：`muted`（静音：客户端改发静音帧，不通知服务端）、`speakerOn`（仅手机）、`expanded`（PC 悬浮窗/手机通话页是否展开）。

手机端多一个本地状态 `paused`（来电或系统中断：暂停采集与播放、继续发零帧保持连接；中断结束回到 `connected`，取消固定 60 秒结束；恢复失败最多自动重试 3 次，并提供手动恢复按钮），见移动端文档 §4。

`ended.reason` 枚举：`hangup`（用户挂断）、`error`（服务端 `error` 后关闭）、`limit`（仅解码历史事件）、`quota`（积分不足）、`concurrent`（别处已在通话）、`mic_lost`（麦克风断开）、`network`（连接断开）、`unsupported`（浏览器/设备不支持）、`mic_denied`、`mic_missing`、`mic_busy`。

### 4.2 服务端桥接状态

```
idle ─speech_started─► user_speaking ─speech_stopped─► idle
idle/user_speaking ─response.created─► responding ─response.done─► idle
```

另有两张表：`pending_calls: call_id → VoiceTurn`（前台发出但尚未回传结果的 `assistant_ask`）和 `deliveries: [VoiceTurn]`（结果已到、等待空闲窗口注入）。规则：

1. `response.function_call_arguments.done` → 创建 `VoiceTurn`，向后台 `accept_turn`，向客户端发 `turn{state:accepted}` 和 `phase:working`。
2. 后台结束 → 立刻 `conversation.item.create(function_call_output)`（任何状态下都可以），把 `VoiceTurn` 放进 `deliveries`。
3. 仅当状态为 `idle` 且上一段播放结束后请求 `response.create`；`response.created` 到达后把队首标记为 `delivering`。`response.done` 只表示供应商生成结束；协商播放回执的客户端在真实播完后发送 `playback.completed`，服务端才记录 `turn{state:delivered}`。旧客户端使用音频时长估算，取消或打断不能记作完整送达。每个工具 `call_id` 只回传一次，后台结果按 inbox/result 身份跨入口去重，共享一次播放结论。
4. `pending_calls` 中某项超过 `late_after_seconds`（默认 20）且状态 `idle` → 固定短语 `still_working`（`response.create` 带“只说这一句，不要调用任何工具：还在办，好了我马上告诉你。”；实测照说且不重复调用工具；每个轮次最多一次），向客户端发 `phase:working late=true`。
5. 超过 `turn_timeout_seconds`（默认 120）→ 回传 `{"status":"timeout","speech":"这件事还在办，办好了我在对话里告诉你。"}`，`VoiceTurn.outcome=late`；后台稍后结束时结果照常进主会话，不再注入前台。
6. 用户挂断时仍有 `pending_calls` → `ended` 事件带 `pending_turns: n`，客户端提示 `voice:ended.pendingHint`；后台继续办。
7. 固定短语与结果朗读都是前台模型的一次回复：只在 `idle` 触发；同一时刻只有一个回复；用户开口时服务端 VAD 自动取消（`interrupt_response=true`），桥接器照常发 `playback.clear`。接通后的招呼 `greeting` 在 `session.updated` 后立即触发。

第二轮（2026-10-07，[修复计划](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/ASSISTANT_VOICE_FIX_PLAN.md) §5）起规则 2–4 改为：`assistant_ask` 一到就回传 `{"status":"accepted"}`；结果作为“后台备注”（user 角色的文字消息）在空闲窗口注入，紧接着请前台用自己的话转述一次；有工作在办且安静超过 `late_after_seconds`（默认 12）时，前台用一句话说后台真实在做的步骤（每件事最多 3 次，间隔 ≥12 秒）。招呼不再是固定文本。客户端事件与状态不变，见[后端文档 §16](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VOICE_CALL_BACKEND.md)。

## 5. 协议

### 5.1 票据与握手

- 客户端先 `POST /api/auth/ticket`，请求体 `{"audience": "voice"}`（现有路由无请求体；新增可选字段，缺省行为不变）。服务端用现有 `create_ticket(..., audience="voice")`。
- 连接 `wss://<api>/ws/assistant/voice?ticket=<票据>`。服务端用现有 `consume_ticket(ticket, audience="voice")`，再用现有 `SocketAccess.from_ticket(...).check()`；通话期间 `access.watch()` 每 5 秒复核（与 `/ws/agent` 相同）。
- 主会话必须已存在（`assistant.service.get_main_session`）；不存在则关闭 4404，客户端先调用现有 `POST /api/assistant/ensure` 再重试（网页和手机打开助理页时已经做过）。
- 握手通过后服务端先发 `ready`，客户端收到 `ready` 前不得发送音频。

### 5.2 二进制帧

| 方向 | 内容 | 约束 |
| --- | --- | --- |
| 客户端 → 服务端 | PCM16 小端、16 kHz、单声道 | 每帧 100 ms = 3,200 字节；服务端拒绝 >12,800 字节或奇数长度的帧（关闭 4400）；静音时客户端照常发零帧 |
| 服务端 → 客户端 | PCM16 小端、24 kHz、单声道 | 大小不定，按到达顺序播放；收到 `playback.clear` 后丢弃队列中未播放的音频 |

### 5.3 服务端 → 客户端 JSON 事件

所有事件形如 `{"type": "...", ...}`。未知类型客户端忽略。

| type | 字段 | 说明 |
| --- | --- | --- |
| `ready` | `call_id`, `model`, `input_sample_rate` (16000), `output_sample_rate` (24000), `max_seconds`, `price_date`, `playback_ack` | 握手完成；`max_seconds=null`，无通话时长上限；`playback_ack=true` 表示支持可选的播放回执协商 |
| `phase` | `value` ∈ greeting/listening/thinking/speaking/working, `working` (bool), `late` (bool), `hearing` (bool，可选，默认 false) | 服务端状态；listening + hearing=false 表示待命，true 表示检测到用户语音。客户端实际播放未排空时仍显示 speaking |
| `playback.clear` | — | 用户开口或回复被取消：客户端立即清空播放队列并停止当前播放 |
| `playback.started` | `response_id` | 协商回执后，在该回复首个 PCM 帧之前发送；ID 包含供应商会话代次 |
| `playback.finished` | `response_id` | 该回复生成完成，等待真实播放结束；不是“用户已听完” |
| `phrase` | `key` ∈ greeting/progress/result_in_text/limit_reached/reconnected | 我们请求的一个回复开始（招呼、进度、固定提示；音频走普通二进制帧）；客户端只用于计时与调试，不显示文字。第二轮起 `progress` 取代 `still_working`；2026-10-10 起 `reconnected`：百炼会话断开后续上，用户当时被打断，请其再说一遍 |
| `turn` | `turn_id`, `state` ∈ accepted/working/late/delivered/timeout/failed, `inbox_id`, `message_id` (可空)；仅 `accepted` 且是用户原话时另带 `text`、`client_message_id` | 一个语音轮次的进度；`accepted` 时消息尚未生成（`message_id` 为空），助理认领后发 `working` 并带 `message_id`，客户端据此让文字界面滚到该消息。认领要等上一轮结束，期间上一轮的回复文字会先落下、排在这句话前面，所以 `accepted` 直接带用户原话 `text` 和这条消息将来的 `client_message_id`（2026-11-09 起）：助理页立刻按该 client id 放一条待处理的用户气泡，服务端消息到达后原位替换；卡片作答等没有自己消息的轮次不带这两项 |
| `cost` | 同现有 demo `CallMeter.snapshot()`：`total_yuan`, `confirmed_yuan`, `provisional_yuan`, `costs_yuan{input_text,input_audio,output_text,output_audio}`, `tokens{...}`, `settled_rounds`, `unreported_rounds`, `pending`, `final`, `price_date` | 每轮 `response.done` 后与挂断后各发一次 |
| `heartbeat` | `elapsed_seconds` | 每 10 秒；客户端 30 秒没有任何帧视为断线 |
| `limit` | `reason` = credits, `elapsed_seconds` | 积分耗尽：服务端先说明积分不足，再发 `ended{reason:quota}` |
| `error` | `code`, `message` | `message` 已是可直接显示的用户语言文案；随后关闭连接 |
| `ended` | `reason` (同 4.1 枚举), `duration_seconds`, `pending_turns`, `cost` | 通话结束的最终事件；之后服务端关闭 1000 |
| `transcript` | `role` ∈ user/assistant, `text`, `item_id`, `final` (bool), `at` (epoch 秒) | 2026-11-02 起：本通电话里用户说的和前台答的，供通话页"对话卡"显示（VOICE_SEAM_PLAN §11.2）。`final=false` 是同一 `item_id` 的前台回复到目前为止的全文，最终行替换它。后台备注、静音保活回复不下发。旧客户端忽略 |
| `focus` | `task` = `{task_id, title, session_id, progress}` 或 `null`，`bound` (bool) | 2026-11-02 起：这通电话当前在说哪个任务：某次交办把工作交给了它、刚播了它的结果、或用户正开着它的执行页（`view`）；接通时若 24 小时内有动过的任务也会发。`progress` 是该任务房间此刻在做的一步（"在生成视频"，空串表示空闲），变化时再发一次。`bound=true` 表示用户已口头进入这间（VOICE_SEAM_PLAN §9.4 步 3）：之后说的话直接交给该任务；对话卡据此自动切到"任务间"通道，`false` 切回通话 |

转写只发给本通电话自己的客户端，仍不写入任何可被其他人读到的地方；服务端另用于 `VoiceTurn.transcript`、通话小结和调试日志（默认关）。`turn{accepted}` 的 `text` 是其中已交给助理的那句用户原话，与主会话里将要落库的用户消息内容相同，供文字对话按说话顺序先行显示（2026-11-09）。

### 5.4 客户端 → 服务端 JSON 事件

| type | 字段 | 说明 |
| --- | --- | --- |
| `stop` | — | 挂断：服务端 `response.cancel`、等待最后用量最多 2 秒、发 `ended`、关闭 |
| `ping` | — | 可选；服务端回 `heartbeat` |
| `capabilities` | `playback_ack: true` | 客户端见到 `ready.playback_ack` 后开启播放回执；不发送则保留旧客户端时长估算行为 |
| `room` | `task_id`（字符串或 null） | 2026-11-03 起：任务单上的"盯现场"开关。给任务号即把这通电话绑到该任务的现场（之后说的话直接给它，它的回复直接播），null 即解绑；只认本人在这通电话所在空间里的任务，其他空间的任务号忽略；服务端回 `focus{bound}`。任务做完或被停下时服务端自动解绑 |
| `playback.completed` | `response_id` | 对应 `playback.finished` 已收到且成功入队的音频实际播完后发送一次。清空队列、挂断或播放失败不能发送；过早、重复或已取消 ID 会被忽略 |

播放回执超时只记录未知状态，不自动重播整段；迟到的有效回执仍可完成送达。用户打断正在播放的主动结果汇报时，暂停该批结果的自动重播，由当前对话结合最新任务事实承接；保留未完整送达状态和文字结果，不把插话后的任意回复当作送达凭据。无效语音起声可恢复排队，状态更新撤回不等同于用户打断。SQL 任务状态、当前代次确认项与已就绪文件组成一致快照；语音回答前重新读取，过期的待确认播报或旧任务版本应撤回。后台结果先整批入队，相邻通知保留 400 ms 合并窗口，最多三个普通结果合并汇报。图片就绪只说明文件可用，不能据此宣布整个任务完成。

普通网页输入的成功答复随共享快照进入语音上下文，供当前问答参考，不再作为主动语音通知重播。本通电话的迟到执行结果、后台任务结果与卡片确认续接仍保留汇报路径，并按 inbox/result 身份去重。

静音、扬声器切换、展开收起都是客户端本地行为，不上报。

### 5.5 关闭码与错误码

| WebSocket 关闭码 | 含义 | 客户端 `ended.reason` |
| --- | --- | --- |
| 1000 | 正常结束（`ended` 已发） | 按 `ended.reason` |
| 4001 | 票据无效/过期/受众不符 | `error`（文案 `voice:errors.connectFailed`） |
| 4003 | 无工作区权限 | `error` |
| 4009 | 该用户已有一通电话 | `concurrent` |
| 4029 | 积分不足（计费为 enforce 时，余额扣除进行中的付费任务和其他通话的预留后，不够开场白加结束语），通话不计时长配额，按积分结算 | `quota`（文案“积分不足，充值后再打吧。”，附“去充值”） |
| 4404 | 主会话不存在 | `error`（客户端先 ensure 再重试一次） |
| 4400 | 帧格式错误 | `error` |
| 4503 | 语音未配置/未开通 | `error`（文案 `voice:errors.disabled`） |
| 1011 | 服务端异常（含百炼连接失败） | `error`（文案 `voice:errors.connectFailed`） |

`error.code` 枚举：`provider_unavailable`、`provider_error`、`assistant_unavailable`、`bad_frame`、`internal`。`message` 永不包含供应商原始错误、密钥、ID。

### 5.6 心跳与超时

- 服务端每 10 秒发 `heartbeat`；客户端 30 秒无帧 → 本地结束（`network`），P2 起改为尝试恢复。
- 服务端 30 秒收不到客户端音频帧 → 关闭 1011（客户端卡死或网络断）。
- 连接百炼：环境代理与直连两条路线竞速（代理先发、直连 0.4 秒后跟上，先建立会话者胜），单次 `open_timeout` 5 秒，最多两轮；期间客户端处于 `connecting`，超过 25 秒客户端自行结束（`error`）。实测连接到 `ready` 中位 0.35 秒。
- 通话中百炼连接断开：P1 直接 `error` 结束；P2 服务端重连一次并用 `instructions` 带上本通电话已完成轮次的摘要续上。2026-10-10 实现：已接听、未挂断、未到积分上限时，服务端重开会话（每次断开最多 2 次、约 1 秒间隔、20 秒内，每通至多 3 次），带上摘要、最后几句和进度，客户端连接不断；用户当时被打断就说一句 `phrase{reconnected}`，否则不出声；重开失败仍按 `error`（`provider_error`，1011）结束。会话长时间没有回复时服务端发一条不出声的保活回复，避免百炼按空闲关闭（Audio 180 秒、Omni 300 秒），见后端文档 §27。

## 6. 口播内容来源

| 内容 | 来源 | 谁念 |
| --- | --- | --- |
| 寒暄、澄清、应答（“好，我看一下”） | 前台模型自己 | 前台 |
| 后台回复 | 主会话这一轮的回复文本 → 清洗（去链接留标签、去列表/标题/代码标记、去 ID 样式串、超过 300 字截断到句末并加“详细的我写在对话里了”） → `function_call_output.speech` | 前台逐字朗读：`response.create` 的 `response.instructions` 要求“逐字朗读：我这边查到了，<speech>”（实测逐字一致） |
| 打招呼、还在办、结果在对话里、积分用完了 | 固定短语文本（第 7 节表格） | 前台按 response 级指令原样说，同一个声音 |

前台提示词、后台语音轮次附加提示见 [后端文档 §9](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VOICE_CALL_BACKEND.md)。

## 7. 文案（命名空间 `voice`）

网页 `frontend-v2/src/locales/{zh-CN,en-US}/voice.json` 与手机 `mobile/assets/locales/{zh-CN,en-US}/voice.json` **字节一致**（现有门禁 `mobile/scripts/check_locales.sh`），并在 `mobile/lib/shared/i18n/i18n.dart` 的 `_namespaces` 登记 `'voice'`。

zh-CN：

```json
{
  "button": { "start": "通话", "startLabel": "和个人助理通话", "inCall": "通话中" },
  "title": "个人助理",
  "state": {
    "requestingMic": "请允许使用麦克风",
    "connecting": "正在接通…",
    "greeting": "已接通",
    "listening": "我在听",
    "thinking": "想一下…",
    "speaking": "在说话",
    "working": "在办，稍等…",
    "late": "还在办…",
    "ending": "正在挂断…",
    "reconnecting": "正在重新连接…",
    "paused": "通话已暂停"
  },
  "controls": {
    "mute": "静音", "unmute": "取消静音", "speaker": "扬声器", "earpiece": "听筒",
    "hangUp": "挂断", "cancel": "取消", "collapse": "收起", "expand": "展开", "cost": "本次费用", "move": "拖动"
  },
  "banner": { "inCall": "通话中", "tapToReturn": "点按返回通话" },
  "hint": { "start": "直接说话就好，随时可以打断。" },
  "ended": {
    "title": "通话已结束",
    "hangup": "通话已结束",
    "error": "通话中断了",
    "limit": "积分用完了，这通电话先到这里，充值后可以接着打。",
    "quota": "积分不足，充值后可以继续通话。",
    "concurrent": "你在另一台设备上正在通话。",
    "micLost": "麦克风断开了，通话结束。",
    "network": "网络断开，通话结束。",
    "pendingHint": "还有 {{count}} 件事在办，结果会写在对话里。",
    "duration": "时长 {{duration}}",
    "cost": "费用约 ¥{{yuan}}"
  },
  "errors": {
    "unsupported": "当前浏览器不支持语音通话，请用最新版 Chrome 或 Edge。",
    "micDenied": "麦克风权限未开启，请在设置里允许后重试。",
    "micMissing": "没有找到麦克风。",
    "micBusy": "麦克风被其他应用占用。",
    "connectFailed": "没能接通，请稍后再试。",
    "disabled": "语音通话还没开通。",
    "backlog": "网络不稳定，通话已断开。",
    "assistantUnavailable": "先打开个人助理，再打电话。"
  },
  "actions": { "redial": "重新拨打", "close": "关闭", "viewInChat": "在对话里查看", "retry": "重试" },
  "cost": { "pending": "本轮金额待确认", "partial": "部分用量未返回，金额可能偏低", "settled": "已核算 {{count}} 轮",
    "items": { "inputText": "文字输入", "inputAudio": "语音输入", "outputText": "文字输出", "outputAudio": "语音输出" } },
  "permission": {
    "title": "需要使用麦克风",
    "body": "和个人助理通话需要麦克风。只在通话时收音，不保存录音。",
    "allow": "允许", "later": "以后再说", "openSettings": "去设置"
  },
  "interruption": { "phoneCall": "有来电，通话已暂停", "resumed": "通话已恢复", "background": "回到应用继续通话" }
}
```

en-US：

```json
{
  "button": { "start": "Call", "startLabel": "Call the personal assistant", "inCall": "In call" },
  "title": "Personal assistant",
  "state": {
    "requestingMic": "Allow the microphone",
    "connecting": "Connecting…",
    "greeting": "Connected",
    "listening": "Listening",
    "thinking": "Thinking…",
    "speaking": "Speaking",
    "working": "On it, one moment…",
    "late": "Still on it…",
    "ending": "Hanging up…",
    "reconnecting": "Reconnecting…",
    "paused": "Call paused"
  },
  "controls": {
    "mute": "Mute", "unmute": "Unmute", "speaker": "Speaker", "earpiece": "Earpiece",
    "hangUp": "Hang up", "cancel": "Cancel", "collapse": "Collapse", "expand": "Expand", "cost": "This call", "move": "Move"
  },
  "banner": { "inCall": "In call", "tapToReturn": "Tap to return to the call" },
  "hint": { "start": "Just talk. Interrupt any time." },
  "ended": {
    "title": "Call ended",
    "hangup": "Call ended",
    "error": "The call dropped",
    "limit": "You're out of credits, so I'll end the call here. Top up to call again.",
    "quota": "Today's call time is used up. Try again tomorrow.",
    "concurrent": "You are already on a call on another device.",
    "micLost": "The microphone disconnected, so the call ended.",
    "network": "The network dropped, so the call ended.",
    "pendingHint": "{{count}} thing(s) still in progress; the results will appear in the conversation.",
    "duration": "Duration {{duration}}",
    "cost": "About ¥{{yuan}}"
  },
  "errors": {
    "unsupported": "This browser cannot make voice calls. Use the latest Chrome or Edge.",
    "micDenied": "Microphone access is off. Allow it in settings and try again.",
    "micMissing": "No microphone found.",
    "micBusy": "The microphone is in use by another app.",
    "connectFailed": "Could not connect. Try again later.",
    "disabled": "Voice calls are not enabled yet.",
    "backlog": "The network is unstable; the call ended.",
    "assistantUnavailable": "Open the personal assistant first, then call."
  },
  "actions": { "redial": "Call again", "close": "Close", "viewInChat": "View in conversation", "retry": "Retry" },
  "cost": { "pending": "This turn is not settled yet", "partial": "Some usage was not reported; the amount may be low", "settled": "{{count}} turn(s) settled",
    "items": { "inputText": "Text in", "inputAudio": "Audio in", "outputText": "Text out", "outputAudio": "Audio out" } },
  "permission": {
    "title": "Microphone needed",
    "body": "Calling the personal assistant needs the microphone. It listens only during the call and nothing is recorded.",
    "allow": "Allow", "later": "Not now", "openSettings": "Open settings"
  },
  "interruption": { "phoneCall": "Incoming phone call; the call is paused", "resumed": "Call resumed", "background": "Return to the app to continue the call" }
}
```

固定短语文本（服务端常量，不走 i18n，按用户语言选择；由前台模型按 response 级指令原样说出）。第二轮起招呼和进度是前台自己的话（指令只给目标和事实），只剩下面两句固定：

| key | zh-CN | en-US |
| --- | --- | --- |
| `result_in_text` | 办好了，结果我写在对话里了。 | Done. I've put the result in the conversation. |
| `limit_reached` | 积分用完了，这通电话先到这里，充值后可以接着打。 | You're out of credits, so I'll end the call here. Top up to call again. |

## 8. 提示音与触感

| 时机 | 声音 | 手机触感 |
| --- | --- | --- |
| 接通中（ws 打开到 `ready`） | 回铃音：450 Hz 响 1 s、停 4 s 循环（国内回铃音节奏，音量 0.2），`ready` 时立即停 | 无 |
| 接通成功 | 无提示音，直接播招呼语（像对方接起电话） | `lightImpact` |
| 挂断/结束 | 下行双音（660→440 Hz，各 90 ms） | `lightImpact` |
| 错误结束 | 单音 330 Hz 200 ms | `mediumImpact` |

网页用 WebAudio 振荡器生成（无资源文件）；手机用 `assets/sounds/` 下的 wav（回铃音、挂断、错误，由 ffmpeg 生成，命令见该目录 README），回铃音由播放器循环。提示音不经过通话播放队列，不被 `playback.clear` 影响。

服务端在实时模型连接并配置完成后立即发 `ready`，随后流式生成开场。开场、回答和后台播报期间都持续接收用户音频。供应商确认有效用户轮次，或返回关联用户音频项的已确定转写增量时，发送 `playback.clear` 并取消当前响应；原始声学活动、环境音转写和未确定的 `stash` 不能直接停播，以免回声或环境声把开场取消后留下静默。转写增量仅控制播放，不生成完整用户消息或业务授权，旧响应后续音频会被丢弃。回声由采集端的回声消除处理，不通过屏蔽整段麦克风输入来保护开场。

Audio 3.1 通话使用云端 `server_vad`，沿用 `vad_threshold` 和 `silence_ms` 配置，在用户起声时及时获得事件；不等待 `smart_turn` 对整句话的语义轮次确认。打断控制与业务意图判断分开，起声事件本身不授予业务权限。

身份介绍只在首次使用助理或用户主动询问时进行；首次使用状态复用文字助理引导与历史人工输入，跨工作区与设备判断。普通接通根据实际上下文简短接话，表达由模型生成，不提供固定台词。关闭回顾时，开场上下文不包含旧通话、文字回复、完成记录及记忆摘要；开场结束或用户插话时恢复完整查询上下文。连接时已有的待确认卡片保持可查询，但不因重拨重新播报；通话中新增或变更的卡片尊重主动播报偏好。

语音 `tasks_overview` 包括用户自建的普通项目对话和助理关注任务，按最近活动分页，支持视频记录筛选。视频生成状态和输出资产可用性分别读取；对话 idle 不代表工作完成。标题筛选无匹配或范围未覆盖问题时继续分页或由模型主动转交个人助理，不要求用户说出内部工具名称。

## 9. 限额、费用、隐私

- 音色：用户在“设置 → 语音通话”里选（15 个中英文音色，均在当前模型上实测可用，可试听）；下一通电话起生效，通话中途不换；未选或选择已下架时用配置默认（Tina，阿里官方默认「甜甜」，2026-10-09 对齐）。详见 [后端 §17](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VOICE_CALL_BACKEND.md#17-读卡确认说了不做的兜底音色选择2026-10-07修复计划-13-9)。

- 2026-10-12 起移除单次通话上限和倒计时；旧 `max_call_seconds` / `VOICE_MAX_CALL_SECONDS` 配置不再生效，`ready.max_seconds=null`。没有每日时长配额：通话和其他用量一样走积分（1 积分 = 1 元）。
- 积分：开场白、说到一半的回复（取消后百炼仍会说完并计费）和结束语，无论通话何时停下都要计费，合称尾量，按两轮回复估算（`voice.meter.CallMeter.tail_yuan`）：每轮按本通模型的单价，取最近一轮的实际用量，各类 token 不低于 `REPLY_BUDGET`（输入为会话提示和工具定义约 1.2 万文字 token，输出为 15 秒语音及其文字）。计费模式 enforce 时，拨号前余额扣除在途预留后不够尾量 → 关闭码 4029。接通时按可用积分预留尾量加一段（`billing.media.VOICE_HOLD_YUAN`，1 元），尾量之外剩余不到半段时再从工作区可用积分里续一段，同一空间的视频、图片等付费准入和其他通话都会扣除这笔预留；续不上、预留只剩尾量 → `limit{reason:credits}`，前台说“积分用完了，这通电话先到这里，充值后可以接着打。”后以 `ended{reason:quota}` 结束。挂断后按百炼返回的用量（文字/语音 × 输入/输出四种 token，单价在 `billing/rates.json` 的 `media.voice-realtime`）写一条 `usage_events`（kind `voice_call`，标题“语音通话”，每通一条），enforce 扣积分并在同一事务里删除预留，shadow 只记录、不预留。客户端费用显示为“本次消耗 0.0035 积分”。通话中服务端每 30 秒记录已通话时长和用量；服务进程中途退出时，这通电话在 5 分钟后按最后记录的用量结算，记为 `failed`/`error`。挂断时结束通话和记账在同一事务里；记账失败的通话保持进行中，同样在 5 分钟后按挂断时写入的用量结算一次。接通失败时结束通话和删除预留也在同一事务里。已由恢复任务按最后记录结算的通话，之后挂断不改写通话记录，也不再记账。
- 同一用户同时一通；第二处连接收到 4009。占线锁带本通电话的令牌：续期或释放只作用于自己持有的锁，锁过期后已被下一通电话拿走时，旧电话不会把它删掉。
- 费用按 `response.done.usage` 核算（价目见后端文档），存 `VoiceCall`；客户端只展示，不参与计算。固定短语与结果朗读都是前台模型的回复，已包含在用量里。
- 不保存音频；用户的话以主会话用户消息保存（仅 `assistant_ask` 轮次），前台自己答的寒暄不入库也不展示；通话界面没有任何文字记录。
- 日志不记录音频、转写全文、密钥；只记事件名、时长、token 数、错误码（QA 可打开 `debug_transcripts` 临时记录转写）。

## 10. 跨端验收清单（P1 网页、P2 手机各过一遍）

| # | 场景 | 通过标准 |
| --- | --- | --- |
| 1 | 首次点“通话” | 出现麦克风权限请求；允许后 ≤3 秒听到接通音 + 招呼语，状态“已接通”→“我在听” |
| 2 | 说“我有什么待办” | ≤1 秒内球体停止跟随、状态“想一下…”；先听到应答句；文字界面出现这句话；≤30 秒内听到“我这边查到了……”，内容与文字界面回复一致 |
| 3 | 后台超过 20 秒 | 听到“还在办，好了我马上告诉你”；期间问“今天几号”能正常对话 |
| 4 | 结果回来时正在说话 | 不插话；当前句说完后再播结果 |
| 5 | 它说话时插话 | ≤200 ms 停止播放，状态回到“我在听” |
| 6 | 问“今天天气怎么样” | 回答不知道/没法查，不编造 |
| 7 | 静音 | 球体不再跟随，它不再响应；取消后恢复 |
| 8 | 收起 | PC 变药丸/手机变顶部通话条；切换页面通话继续；点回来展开 |
| 9 | 挂断 | ≤1 秒显示时长与费用；若有未完成轮次显示“还有 n 件事在办” |
| 10 | 刷新/杀进程 | 通话结束；后台未完成轮次的结果仍出现在文字对话 |
| 11 | 另一设备再拨 | 提示“你在另一台设备上正在通话” |
| 12 | 长通话 | 超过原 30 分钟和 2 小时配置边界仍可通话，无倒计时；积分耗尽才结束为 `quota` |
| 13 | 断网 | 30 秒内提示“网络断开，通话结束”，可重拨 |
| 14 | 费用 | `VoiceCall` 行的金额与界面一致；账本独立于主助理 |

## 11. 分期

- **P1**：后端 + 网页悬浮窗，QA 环境可打电话；验收 1–14（网页）。
- **P2**：手机端（iOS 优先，Android 跟进）；验收 1–14（手机）+ 来电中断、锁屏、耳机切换、断线恢复。
- **P3**：后台任务结果主动播报（通话中有新任务结果时在空闲窗口播）、拖动悬浮窗位置记忆、通话记录回看、费用进计费中心。逐字口播已由 response 级指令在 P1 实现。

### 2026-10-29 音频恢复与交办提示补充

- 客户端可发送 `client.audio`，state 仅允许 `paused` / `resumed` / `resume_failed`；服务端只记录状态用于诊断，不接收音频内容或设备标识。旧服务端可以忽略该事件。
- 服务端可发送非终止 `notice`，`code=handoff_check_unavailable` 表示当前语音交办检查两次均未成功；客户端显示提示，保持通话，不据此创建任务或确认卡片。下一次用户发言或新交办已接收时清除提示。
- 交办检查使用 `authorization_source` 指向当前允许读取的用户发言；服务端绑定原话。旧的 authorization 原文格式仍接受严格校验。无效 JSON/来源可重试一次，始终检查当前发言身份与幂等状态。
- 视频业务档位逐项遵守配置名称，保留快速、灵活、标准、质量、极致各自模型绑定。历史 standard/premium 选择保留其明确记录的模型，不改变已创建任务。

## 实现入口

| 环节 | 维护位置 |
|---|---|
| 通话入口、桥接与供应商适配 | [通话 API](../backend/api/voice.py)、[桥接](../backend/voice/bridge.py)、[Provider](../backend/voice/provider.py) |
| Web 悬浮窗与状态 | [Web 语音模块](../frontend-v2/src/features/voice) |
| App 音频会话、中断与恢复 | [Flutter 语音模块](../mobile/lib/features/voice) |
| 交办、任务确认与已选答案 | [个人助理 V2](PERSONAL_ASSISTANT_DESIGN_V2.md)、[语音交办进度](plans/VOICE_DISPATCH_PLAN_20261112.md) |

通话的产品状态、提示和权限沿用本文。定位单端回归时同时检查前后台切换、音频中断、WebSocket 断连和返回任务页后的恢复。
