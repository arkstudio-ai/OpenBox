# 权限审批改成持久的提问卡片

- 状态：实施中（D1 经 PR #366 合入 v2，2026-12-09，未发布；D2 在发布后）
- 负责模块：权限（`backend/permission/permission.py`、`backend/agent/tools/permission.py`）、提问（`backend/question/`）、助理（`backend/assistant/`）、Web 与 Flutter 聊天
- 基于：`v2@67c07576` · 关联：[v2 审查修复](v2-review-fixes.md#八会话恢复与子-agent)的重构 25「持久审批」，[实施顺序](v2-review-fixes.md#实施顺序)第 6 批；缺陷 28（「始终允许」的范围）；依赖[一个运行只有一个租约](run-single-lease.md)

## 现状与问题

### 内核的权限请求只活在进程里

工具需要确认时，`ToolPermissionPolicy.authorize_tool` 对每个权限平面调用一次 `permission.ask`（[permission.py:232-249](../../backend/agent/tools/permission.py#L232-L249)）。它发生在 `prepare_execute` 阶段，工具派发之前（[hooks.py:232](../../backend/agent/hooks.py#L232)）。`ask` 的等待（[permission.py:506-641](../../backend/permission/permission.py#L506-L641)）：

- 请求放在进程内的 `_pending` 字典（[permission.py:60](../../backend/permission/permission.py#L60)），同时写一份 Redis `perm_req:<id>`，TTL 300 秒（[permission.py:71](../../backend/permission/permission.py#L71)）。
- 发布 `permission.asked`。回复经 `POST /api/agent/permission/{id}`（[permissions.py:42](../../backend/api/permissions.py#L42)）进入 `reply`（[permission.py:657-814](../../backend/permission/permission.py#L657-L814)），落到别的进程时经 Redis 的 `perm_resp:`/`perm_reply:` 转交（[permission.py:358-427](../../backend/permission/permission.py#L358-L427)）。
- 300 秒没有回复，抛 `PermissionUnavailableError`，工具结果是「Permission unavailable」，元数据 `permission_expired`（[permission.py:254-257](../../backend/agent/tools/permission.py#L254-L257)）。
- 「始终允许」写 `permission_rules`。PR #320 之后按会话的项目保存（[permission.py:267-283](../../backend/permission/permission.py#L267-L283)），进程内缓存分账户级 `_approved` 和项目级 `_project_approved`（[permission.py:64-65](../../backend/permission/permission.py#L64-L65)），跨进程靠总线事件 `_sync_grants_from_bus` 同步（[permission.py:817-827](../../backend/permission/permission.py#L817-L827)）。只记什么由 `_always_patterns` 决定：敏感路径记具体路径，其余记整个工具 `*`（[permission.py:310-323](../../backend/agent/tools/permission.py#L310-L323)）。

进程重启时，`_pending` 随进程消失。等待中的运行死亡，Driver 恢复把还在 `pending`/`running` 的工具片段改成 `TOOL_NOT_STARTED` 或 `TOOL_OUTCOME_UNKNOWN`（[tail_repair.py:128-143](../../backend/session/tail_repair.py#L128-L143)）。卡片从列表里消失（`list_pending` 只读进程内字典）；还开着的旧卡片再点，Redis 键过期后得到 404，键还在时回复会被接受（「始终允许」甚至会写规则，[permission.py:687-730](../../backend/permission/permission.py#L687-L730)），但已经没有等待者，工具不会执行。

提问则是持久的：`QuestionCheckpoint` 挂在回合上，运行以 `waiting_input` 结束，回答后由续跑 worker 应用并开新运行（[continuation.py:177-282](../../backend/question/continuation.py#L177-L282)）。同一次「需要用户拍板」，两种机制，重启后表现不同。

### 助理自己搭了一套「持久审批」

助理托管的 Task 会话通过 `ApprovalInteraction` 插件接口（[contracts.py:539-576](../../backend/agent/extensions/contracts.py#L539-L576)）接管等待：

- [permission_requests.py](../../backend/assistant/permission_requests.py)（447 行）把请求记成 `assistant.permission.asked` 事件，回复记成 `AssistantCommand`，运行每秒轮询 `consume`（[permission.py:446-475](../../backend/permission/permission.py#L446-L475)）。
- 它导入内核的私有名字：`permission.permission._use_db`（4 处）、`_get_redis_client`、`_pending`，见[反向导入基线](../../backend/tests/unit/kernel_reverse_import_baseline.txt) 155-157 行。
- 它只是「决定持久」，不是「等待持久」。`fresh` 要求原运行的 Driver 行和执行行都活着、工具片段仍是 `pending`/`running`（[permission_requests.py:88-110](../../backend/assistant/permission_requests.py#L88-L110)），重启后请求一律变成 `superseded`，`recover_decisions` 把未应用的回复记成 `PERMISSION_GONE`（[permission_requests.py:349-375](../../backend/assistant/permission_requests.py#L349-L375)）。
- 它的「始终允许」写成 `project_id=None` 的账户级规则（[permission_requests.py:322](../../backend/assistant/permission_requests.py#L322)），与 PR #320 之后内核按项目保存不一致。Web 卡片也因此分两种文案（[PermissionCard.tsx:34-46](../../frontend-v2/src/features/chat/components/PermissionCard.tsx#L34-L46)）。

### 客户端

| 端 | 权限 | 提问 |
|---|---|---|
| Web | `permission.asked`/`permission.replied`（[useChatEvents.ts:161-162](../../frontend-v2/src/features/chat/hooks/useChatEvents.ts#L161-L162)），`GET /api/agent/permission` 轮询（[permission.ts:43-50](../../frontend-v2/src/features/chat/api/permission.ts#L43-L50)），`PermissionCard` 三个按钮与 5 分钟倒计时 | `question.*` 事件，`QuestionDock`；不认识的 `detail.kind` 按普通选项卡片显示（[QuestionDock.tsx](../../frontend-v2/src/features/chat/components/QuestionDock.tsx)） |
| App | `pending_store` 处理 `permission.*`（[pending_store.dart:51-69](../../mobile/lib/features/chat/state/pending_store.dart#L51-L69)），`listPermissions`/`replyPermission`（[chat_api.dart:271-287](../../mobile/lib/features/chat/api/chat_api.dart#L271-L287)），`PermissionCard` | `ServerCard.of` 要求 `detail` 有 `kind`、`present` 和至少两个选项（[server_card.dart:22-38](../../mobile/lib/features/chat/cards/server_card.dart#L22-L38)）；没有登记的 kind 照样弹出并按选项文字回答（[card_registry.dart:8-11](../../mobile/lib/features/chat/cards/card_registry.dart#L8-L11)） |
| 助理请求列表 | Web 与 App 都按 `question`/`permission` 两类读取（[AssistantRequests.tsx](../../frontend-v2/src/features/chat/components/AssistantRequests.tsx)、[assistant_requests.dart:24](../../mobile/lib/features/chat/widgets/assistant_requests.dart#L24)、[assistant_pending.dart:86](../../mobile/lib/features/chat/state/assistant_pending.dart#L86)） | |
| /v1 | 没有权限接口，合作方答不了，只能等它过期 | 问题部分带可选的 `kind`（[public.py:135-149](../../backend/api/v1/public.py#L135-L149)），经 `/v1/sessions/{id}/questions/{qid}` 回答 |

已核实：Web 与 App 都不发送拒绝理由（`message`），WebSocket 的 `permission.reply`（[ws.py:306-308](../../backend/api/ws.py#L306-L308)）没有客户端使用。通知已经能处理非提问类卡片：`question_waiting` 对 `kind != "question"` 的卡片发 `approval_required`（[events.py:123-129](../../backend/notifications/events.py#L123-L129)）。

关于 DSH：它把审批建模成意图为 `approval` 的用户提问记录，但审批是同进程阻塞等待，没有超时也不续跑，重启后该工具记为结果未知。所以[修复计划](v2-review-fixes.md#八会话恢复与子-agent)里「重启后的行为和提问一致」是本稿要做到的目标，而不是 DSH 已有的行为。

## 目标与范围

完成后：

- 权限请求是一张提问卡片（`kind = "approval"`），和提问一样存在 `question_checkpoints`，由客户端的提问通道显示和回答。
- 运行活着时，体验与今天相同：卡片出现，点「允许一次」后同一个工具调用立即执行；5 分钟不答，工具得到「Permission unavailable」。
- 运行死了（进程重启、租约丢失）而卡片还没答时，卡片照旧等着，会话显示 `waiting_input`，和提问一样。回答后续跑：拒绝就告诉模型被拒；允许就告诉模型「已允许，尚未执行，请用同样的参数再调用一次」，下一次调用不再询问。
- 内核不再用 Redis 和进程内字典保存请求。助理的私有副本和 `ApprovalInteraction` 接口删除。
- 「始终允许」无论来自普通会话还是助理 Task，都写同一种按项目保存的规则。

必须保留：

- 规则评估顺序和结果：受信任规则与继承的拒绝优先，用户的「始终」只能回答 `ask`（[permission.py:537-565](../../backend/permission/permission.py#L537-L565)）。
- `_always_patterns` 的记忆范围。
- 回放 `permission_approval.json` 的对话与工具调用不变。
- 助理不能替用户回答审批（[request_answers.py:59-60](../../backend/assistant/request_answers.py#L59-L60)）；用户在助理对话里说「好」「不行」仍算回答，且只能是「允许一次」或「拒绝」。

本次不做：

- 不改「始终允许」的粒度（[待拍板](v2-review-fixes.md#待拍板)第 3 项，缺陷 28）。
- 不做「到 5 分钟时挂起而不是失败」，见下文备选。
- 不改 `permission_rules` 表结构，不新增表。

## 方案与取舍

### 卡片

新增内核模块 `backend/question/approvals.py`，内核续跑类型 `approval` 加入 `KERNEL_CONTINUATIONS`（[registry.py:569](../../backend/agent/extensions/registry.py#L569)）。审批不走 `ask_card`：`ask_card` 要求工具登记在 `QUESTION_TOOL_CONTINUATIONS` 里（[cards.py:125-156](../../backend/question/cards.py#L125-L156)、[question.py:313-316](../../backend/question/question.py#L313-L316)），而任何工具都可能需要审批。`approvals.py` 复用 `ask` 的写入步骤（检查点记录、`bind_question_locked`、`question_waiting_locked`、片段置为 `waiting_input`、提交后发布 `question.asked`），只是不做工具白名单检查。

一行 `QuestionCheckpoint`：

| 字段 | 值 |
|---|---|
| `generation` | 回合纪元 |
| `message_id`、`part_id` | 直接调用的工具片段。嵌套调用和子 Agent 会话见下文 |
| `questions[0]` | `kind="approval"`；`question` 写明工具和目标（目标由模型写出，Web 与 App 按纯文本显示，不按 Markdown 渲染）；三个选项「允许一次」「始终允许」「拒绝」，「始终允许」的说明写出记住的范围（本项目同类执行空间内的整个工具，或具体路径）；`multiple=False`，`custom=False` |
| `questions[0].detail` | `{"kind": "approval", "present": "sheet", "options": [{"id": "once"}, {"id": "always"}, {"id": "reject", "role": "cancel"}], "tool", "patterns", "always", "input", "live_deadline"}` |
| `continuation` | `{"kind": "approval", "checks": [{"permission", "patterns", "always"}, ...], "project_id", "run_id", "live_deadline", "live_only"}` |
| `expires_at` | NULL，见「期限」 |

一次调用只有一张卡片。`grep`、`glob` 这类工具有两个权限平面（[permission.py:282-309](../../backend/agent/tools/permission.py#L282-L309)），今天会连问两次；改为先对所有平面做不提示的评估（`allow_prompt=False`），把需要询问的平面合进同一张卡片的 `checks`。

选项的 `id` 与今天的 `action` 一一对应，助理的回复绑定（`expected_request_revision`、`options_hash`）沿用提问的那套（`AssistantQuestions`，[interaction.py:26](../../backend/assistant/interaction.py#L26)）。

### 运行活着时：同一个调用就地继续

`permission.ask` 的评估部分不变。需要确认时：

1. 在运行的写入防护下提交卡片（Session 锁、Driver 精确防护、回合纪元）。
2. 等待：收到这张卡片的 `question.replied`、`question.rejected` 或 `question.cancelled`（本进程发布的，或其他进程经 Redis 总线转来的）时读一次卡片行；没有唤醒时每 5 秒（`POLL_SECONDS`）读一次兜底，覆盖没有 Redis 的多进程和丢失的消息。以 SQL 为准，唤醒只缩短等待。等待随运行的 `abort` 结束。（2026-12-09 起；原为每秒读一次，一张卡片最多约 300 次查询。）
3. 卡片被回答（`answered`/`rejected`）后，由等待者自己在一个事务里应用：运行的写入防护通过；`ext.verify_decisions_locked` 复核助理绑定；「始终允许」在同一事务里写 `permission_rules`（带 `project_id` 和 `execution_space_kind`）；卡片 `applied = True`；本回合没有其他已答未应用的卡片时清掉 `resume_pending`（`resolve_locked` 会置它，[question.py:522-525](../../backend/question/question.py#L522-L525)）；片段的 `question_status` 改为已答，状态恢复到等待前的值。提交后更新本进程的规则缓存，发布内部事件 `permission.granted` 让其他进程同步缓存。
4. 「允许」返回，工具派发照常进行。「拒绝」抛 `PermissionRejectedError`，结果文字与今天相同。

续跑 worker 不会抢着应用：它只处理没有活着的 Driver 行的会话（[单一租约](run-single-lease.md#提问怎么跨重启继续)），`apply_answers` 也同样检查。若第 3 步的防护失败（租约刚好丢了），事务回滚，卡片保持「已答未应用」，交给下一节。

### 运行死了：卡片等着，答案经续跑应用

进程死亡后，Driver 行过期，[单一租约](run-single-lease.md#谁判定运行死亡)里唯一的恢复路径修尾部。待答的审批卡片和提问一样：片段保持 `waiting_input`（尾部修复只在 `close_questions` 时关闭等待中的片段，[tail_repair.py:130](../../backend/session/tail_repair.py#L130)），会话状态由 `waiting_status` 算成 `waiting_input`。通知用提问的守卫（`guard.kind = "question"`），运行死了也不会被撤回。

回答后，`resolve_locked` 置 `resume_pending`，worker 调 `apply_answers`，`_apply` 对 `approval` 类给出工具结果：

| 回答 | 工具结果 | 另外写入 |
|---|---|---|
| 拒绝（或 `reject` 接口） | 与运行中拒绝相同的「Permission rejected」 | 无 |
| 允许一次 | 「用户允许了这次调用，但它还没有执行。需要的话用同样的参数再调用一次。」 | 卡片 `continuation.grant = {"checks", "consumed_by": null}` |
| 始终允许 | 同上，并说明以后同项目、同类执行空间不再询问 | 同一事务写 `permission_rules` |

然后照常 `run_loop(expected_generation)` 续跑。模型再次调用时，授权在询问之前查本回合纪元里已应用、`grant.consumed_by` 为空、`checks` 完全相同的卡片，在运行的写入事务里把 `consumed_by` 设为这次调用的片段 ID 后放行。授权只在同一回合有效，只能用一次。

不在续跑里直接执行原调用，原因有二：续跑模块明确不做「把工具再执行一次」（[continuation.py:1-4](../../backend/question/continuation.py#L1-L4)）；原调用所在的模型步已经结束，同一步里的并行调用可能已被修成结果未知，在新运行里补执行一个旧步的调用需要改处理器。现有卡片也用同样的约定，例如换视频模型的卡片让模型「用同样的参数再提交一次」（[model_card.py:200](../../backend/video/tools/model_card.py#L200)）。

### 期限

300 秒是活着的运行占用并发名额和 Driver 租约的上限，不再是卡片的寿命：

- 卡片的 `expires_at` 为 NULL，期限记在 `continuation.live_deadline`，由活着的等待者执行：到点时它在写入防护下把卡片标为 `expired`，片段写「Permission unavailable」，与今天相同。`expire_questions` 不碰这些卡片，避免两个写入方争同一个片段。
- 运行先死了，卡片没有期限，和提问一样等到被回答，或者被新消息、停止、删除取代（`invalidate_locked`）。
- 客户端倒计时读 `detail.live_deadline`。运行已死时，服务端在恢复事务里把 `detail.live_deadline` 清空，提交后对待答的卡片发布 `question.updated`，倒计时消失（两端的待答列表接受草稿修订号相同的更新）。倒计时属于运行的等待，不属于要决定的请求：助理 Task 的绑定修订（`request_revision`）不含它，运行死后、恢复前在卡片上给出的回答，恢复后照常应用（[`_decided`](../../backend/assistant/requests.py)）。

### 只能活着等待的情形

以下卡片的 `continuation.live_only = True`。运行死亡时，恢复事务把它们标为 `cancelled`，片段写「Permission unavailable」，不进入续跑：

- 嵌套调用：`batch`、`browser_action` 的子调用和 MCP 的二次授权经 `_authorize_nested`（[hooks.py:354-359](../../backend/agent/hooks.py#L354-L359)）。子调用的片段是嵌套片段（`provider_dialect == "nested"`，提问同样不接受，[question.py:313-314](../../backend/question/question.py#L313-L314)），「再调用一次」只能指向外层调用，而外层里的其他子调用可能已经执行过。这类卡片不绑定片段（`part_id` 为 NULL）。
- 子 Agent 会话：`ask` 拒绝子会话提问（[question.py:281-282](../../backend/question/question.py#L281-L282)），子会话由 Task 机制而不是续跑 worker 恢复。审批卡片在子会话里允许提交，但只在运行活着时有效。

两种情形的活着时体验与今天相同。

### 助理 Task 会话

Task 会话里的审批卡片经 `bind_question_locked` 绑定到 Task，回复经 `AssistantQuestions.take_reply`/`verify_locked` 复核，和 Task 里的提问一样。随之删除：

- [permission_requests.py](../../backend/assistant/permission_requests.py) 全文件、`AssistantApprovals`（[interaction.py:199-250](../../backend/assistant/interaction.py#L199-L250)）、恢复钩子 `assistant_permissions_recovered`（[recovery_hooks.py:47-61](../../backend/assistant/recovery_hooks.py#L47-L61)、[recovery_service.py:35](../../backend/agent/recovery_service.py#L35)）。
- 助理请求读取里的 `permission` 分支（[request_reads.py:68-73](../../backend/assistant/request_reads.py#L68-L73)）和 `api/assistant.py` 的 `kind="permission"`（[assistant.py:412](../../backend/api/assistant.py#L412)、[435](../../backend/api/assistant.py#L435)）。为旧 App，`kind=permission` 在过渡发布里返回空列表。
- 助理对话里「好」「不行」的判断（[request_reply.py:56-60](../../backend/assistant/request_reply.py#L56-L60)）改为对 `approval` 卡片选「允许一次」或「拒绝」。

助理写的账户级规则（`project_id IS NULL`）已经在库里，`_rules_for` 仍会读它们（[permission.py:119-124](../../backend/permission/permission.py#L119-L124)）。处理办法见下文「已定」。

### 删除的内核部分

| 删除 | 位置 |
|---|---|
| `_pending`、`PendingPermission`、Redis 键 `perm_req:`/`perm_resp:`/`perm_reply:`、`_wait_via_redis`、`_read_recorded_reply`、`_wait_linked`、`_wait_legacy`、`_resolve_related_pending`、`list_pending`，`reply` 的 Redis 分支 | [permission.py](../../backend/permission/permission.py)，约 400 行 |
| `PermissionCorrectedError`（拒绝理由）和 `permission.reply` WebSocket 消息 | 没有客户端使用 |
| `ApprovalInteraction` 协议、注册槽和 6 个分发函数（等待与结束的通知 2026-12-08 起已是 `TurnHook.observe` 的 `ApprovalWaiting`、`ApprovalResolved` 事实，随之删除） | [contracts.py:539-576](../../backend/agent/extensions/contracts.py#L539-L576)、[registry.py:171](../../backend/agent/extensions/registry.py#L171)、[462-465](../../backend/agent/extensions/registry.py#L462-L465)、[interactions.py:263-317](../../backend/agent/extensions/interactions.py#L263-L317) |
| `TurnNotices.observe` 的审批分支（原 `ApprovalNotices`）、`permission_waiting`/`permission_resolved` 和守卫里的 `permission` 分支 | [plugin.py:51-62](../../backend/notifications/plugin.py#L51-L62)、[events.py:141-155](../../backend/notifications/events.py#L141-L155)、[events.py:268-270](../../backend/notifications/events.py#L268-L270) |
| 插件装配测试里的必需注册 `assistant.permission_requests` | [test_kernel_plugins.py:156](../../backend/tests/unit/test_kernel_plugins.py#L156) |

保留：`_approved`（按用户、项目、执行空间类型分组）作为 `permission_rules` 的进程内缓存，`load_persisted_rules`，`_sync_grants_from_bus`（改听 `permission.granted`）。轨迹事实 `permission.requested`/`permission.resolved`/`permission.expired` 照旧记录，消费方不变。

### 事件与接口

| 通道 | 之后 |
|---|---|
| 总线与 WebSocket | 审批只发 `question.asked`/`question.replied`/`question.cancelled`，载荷就是现有的 `QuestionRequest`。不再发 `permission.asked`/`permission.replied`。新增内部事件 `permission.granted`（规则缓存同步），客户端按类型订阅，不认识的类型不处理 |
| Web 与 App 接口 | 回答走 `POST /api/agent/question/{id}`（选项文字），拒绝也可以走 `/question/{id}/reject`。`GET /api/agent/permission` 在过渡发布里返回空列表，`POST /api/agent/permission/{id}` 返回 404，下一个发布删除路由 |
| /v1 | 卡片绑定了工具片段，会自动以 `kind: "approval"` 的问题部分出现，可经 `/v1/sessions/{id}/questions/{qid}` 回答。是否对合作方开放见待拍板 |

### 客户端与旧版本

不做双发，也不按版本号区分。理由：旧客户端已经能显示和回答不认识 kind 的卡片，双发会让旧客户端同时显示一张权限卡和一张提问卡。

| 客户端 | 看到什么 |
|---|---|
| 旧 Web 页面（发布前打开、未刷新） | `QuestionDock` 显示问题文字和三个选项按钮，可以回答。没有倒计时和范围说明（范围写在「始终允许」的说明里）。权限轮询得到空列表 |
| 旧 App | 弹出 `ServerCard` 底部卡片，按选项文字回答 |
| 新 Web | `QuestionDock` 为 `detail.kind == "approval"` 加一个 `ApprovalDetail`，显示工具、目标、范围和倒计时，复用今天 `PermissionCard` 的文案。删除 `PermissionCard.tsx`、`api/permission.ts`、`permission.*` 订阅和 `pending.permissions` |
| 新 App | `card_registry` 为 `approval` 登记显示工具与范围的渲染器。删除 `permission_card.dart`、`listPermissions`/`replyPermission`、`pending_store` 的 `permission.*` 分支，助理请求只按 `question` 读取 |

### 发布与迁移

没有 Alembic 迁移：`question_checkpoints` 现有字段够用，`permission_rules` 不变。

| 发布 | 内容 |
|---|---|
| 前置 | [单一租约](run-single-lease.md)的步骤 4 已发布：活性只看 Driver 行，死亡只由一条恢复路径处理 |
| D1 | 后端切到卡片。助理的旧请求在启动后的一次恢复扫描里全部关闭：写 `assistant.permission.closed`（原因 `gone`），未应用的 `AssistantCommand` 记 `PERMISSION_GONE`。这些请求所在的运行在停机切换时都已死亡，今天的 `recover_decisions` 也会得到同样的结果。旧接口返回空列表。新 Web 随同发布 |
| D2 | 删除旧接口、关闭扫描和 `permission_requests.py` 的残余。新 App 上架后删除 App 的旧代码 |

切换瞬间在等的请求：内核请求在进程内，随进程消失，工具片段由恢复修成结果未知，与今天重启相同；Redis 里的键按 TTL 自然过期。不做数据迁移。

新旧进程重叠时（将来蓝绿切换）：旧进程的运行发 `permission.asked`，回复经 Redis；新进程的运行发卡片，一次请求只走一条路。但旧进程的续跑 worker 若先拿到一张已答的审批卡片，`_apply` 会抛 `ValueError("Unknown saved question continuation")`（[continuation.py:150](../../backend/question/continuation.py#L150)），`_resume_candidate` 把它当成永久失败：清掉 `resume_pending`，会话置为 `error`（[continuation.py:380-397](../../backend/question/continuation.py#L380-L397)）。所以蓝绿切换下 D1 之前要先发一个小改动：未知续跑类型改走 `_retry_later`，保留 `resume_pending` 等新进程处理。停机切换没有这个问题。

回退：D1 退回上一版时，旧代码不认识审批卡片，遇到已答未应用的会把会话置为 `error`（同上）。回退前把 `continuation->>'kind' = 'approval'` 且 `applied = false` 的行（待答或已答）标为 `cancelled`，片段写「Permission unavailable」。回退信号：审批卡片答了不生效、同一调用出现两张卡片、`permission_expired` 结果数异常。

### 备选

| 备选 | 不选的原因 |
|---|---|
| 一律挂起：要审批就让运行以 `waiting_input` 结束，答完再续跑 | 每次审批都让模型多一次「再调用一次」，回放和用户体验都变；`prepare_execute` 阶段的 `QuestionSuspended` 没有被处理器捕获（只在派发阶段捕获，[processor.py:1398](../../backend/agent/processor.py#L1398)、[1430](../../backend/agent/processor.py#L1430)），并行的同步调用会怎样需要先写测试 |
| 到 5 分钟时挂起而不是失败 | 同样依赖准备阶段的挂起。可以作为后续：先有测试证明准备阶段挂起时并行调用能正确收尾，再把「到点失败」换成「到点挂起」 |
| 续跑时直接执行原调用 | 见上文，违反续跑模块的约定，并需要处理器支持跨运行补执行 |
| 保留 Redis，只补一个持久副本 | 仍是两份状态；删除私有导入和 `ApprovalInteraction` 是重构 25 的目标 |

## 验收

| 场景 | 起始条件与操作 | 可观察结果 | 定向测试或验证方法 |
|---|---|---|---|
| 活着时允许一次 | 读 `.env` 触发审批，点「允许一次」 | 同一调用执行，对话与今天相同；没有 Redis 读写 | 回放 `permission_approval.json`（改 `harness.py` 的 `_approve`，按选项文字回答卡片，[harness.py:433-447](../../backend/tests/replay/harness.py#L433-L447)） |
| 活着时始终允许 | 点「始终允许」后同项目再调用、另一项目再调用 | 同项目不再询问，另一项目询问；规则与卡片在同一事务提交 | 改写 `test_permission_patterns.py`、`test_permission_monotonic.py` |
| 活着时拒绝 | 点「拒绝」 | 「Permission rejected」，工具不执行 | 改写 `test_permission_monotonic.py` |
| 活着时到期 | 300 秒不答 | 卡片 `expired`，「Permission unavailable」，`permission_expired`；`expire_questions` 没有写这个片段 | 改写 `test_permission_expiry.py` |
| 跨进程回答 | 运行在进程 A 等待，回答落到进程 B | A 的等待者应用；B 的续跑 worker 不应用 | 改写 `test_permission_cross_worker.py` |
| 重启后允许一次 | 等待中杀进程，恢复后回答「允许一次」 | 会话 `waiting_input`；回答后续跑，模型收到「已允许，尚未执行」，再次调用时不询问并执行一次；同参数第三次调用重新询问 | 新增 `test_durable_approvals.py`，沿用 `test_kernel_process_death.py` 的夹具 |
| 重启后始终允许、拒绝 | 同上，分别回答 | 规则写入后续跑；或得到拒绝结果后续跑 | 同上 |
| 已答未应用时租约丢失 | 回答后、等待者应用前租约丢失 | 卡片保持已答；恢复后由续跑应用，结果是「已允许，尚未执行」，不会被应用两次 | 同上 |
| 停止与新消息 | 等待中按停止；或运行已死、卡片待答时发新消息 | 卡片 `superseded`/`cancelled`，没有授权，没有规则 | 同上，并复用 `test_run_fencing_execution.py` 的停止场景 |
| 嵌套与子 Agent | `batch` 子调用、子会话里的调用需要审批，等待中杀进程 | 活着时与今天相同；死后卡片 `cancelled`，结果「Permission unavailable」，不续跑 | 新增 |
| 助理 Task | Task 会话触发审批；用户点卡片或在助理对话里说「好」；助理尝试代答 | 点卡片和说「好」生效（只能「允许一次」）；助理代答被拒；「始终允许」按项目保存 | 改写 `test_assistant_permissions.py`、`test_assistant_request_answers.py` |
| 旧客户端 | 用发布前的 Web 构建和 App 构建打开有审批卡片的会话 | 都能显示并回答 | Web：`QuestionDock` 组件测试加 `detail.kind = "approval"` 的夹具；App：`ServerCard.of` 与 `card_popup_host` 对未登记 kind 的测试 |
| 通知 | 审批卡片出现、被回答 | 发 `approval_required`，回答后撤回 | 改写 `test_interaction_reply_events.py` 相关用例 |
| /v1 | 合作方会话触发审批 | 按待拍板的决定：出现并可回答，或不出现 | 新增 /v1 用例 |
| 内核结构 | 删除 `ApprovalInteraction` | 接口数和成员数下降；反向导入基线去掉 `assistant/permission_requests.py` 各行 | `test_kernel_structure.py`、`test_kernel_plugins.py`、`test_kernel_import_direction.py`，`make check-kernel` |

`test_card_pipeline.py`、`test_card_admission.py`、`test_durable_questions.py`、`test_trajectory_producers_permission.py` 全绿。

## 交付与文档去向

- 交付时更新[内核架构](../architecture.md#事务与恢复)：审批是持久卡片，与提问同一条恢复路径。更新[插件契约](../kernel-refactor/plugin-interfaces.md)，删去 `ApprovalInteraction`。在[修复计划](v2-review-fixes.md)的重构 25 下记录落地提交。
- 实际提交、验证环境和结果在实施时填入本节。
- D1 的前置改动「未知续跑类型稍后重试」已在代码里落地（2026-12-09，未发布）：`_apply` 对没有处理器的种类抛 `UnknownContinuation`（[continuation.py](../../backend/question/continuation.py)），续跑 worker 记一行带种类名的警告，保留答案与 `resume_pending`，10 秒后重试。验证：本地 SQLite 上的 `test_durable_question_failures.py::test_unknown_continuation_kind_waits_for_a_process_that_knows_it`（改动前会话变成 `error`），`make check-kernel` 通过。
- 新 Web 的显示部分已先行加入（2026-12-09，未发布，增量）：`QuestionDock` 对 `detail.kind == "approval"` 显示 [ApprovalDetail](../../frontend-v2/src/features/chat/components/ApprovalDetail.tsx)（工具、参数、目标、「始终允许」的范围，`live_deadline` 非空时倒计时），沿用 `permission.*` 文案，新增 `permission.countdown`；回答仍是选项文字经 `POST /api/agent/question/{id}`。`PermissionCard.tsx`、`api/permission.ts` 和 `permission.*` 订阅留到后端切换时删除。验证：`QuestionDock.approval.test.tsx`。
- 新 App 的渲染器已先行加入（2026-12-09，未发布，增量）：`card_registry` 为 `approval` 登记 `cardDetail`，底部卡片在问题下显示 [approval_card.dart](../../mobile/lib/features/chat/cards/approval_card.dart)（工具、参数、目标、范围、倒计时），回答仍经 `answerServerCard` 按选项文字提交。`permission_card.dart`、`listPermissions`/`replyPermission` 和 `pending_store` 的权限分支留到后端切换时删除。验证：`card_popup_host_test.dart`，其中新增的未登记 kind 用例确认旧行为不变。
- D1 已落地（2026-12-09，未发布）：`d36b103a` 卡片与运行活着时的等待；`76e784f0` 续跑应用、一次性授权和运行结束时的结算；`8e4cdbdb` 助理迁移与关闭扫描；`133f23ce` 删除内核旧路径，/v1 过滤审批卡片；`95fb25f9` Web；`884edd2c` App。上面两条先行加入的 Web、App 代码里「留到后端切换时删除」的部分已随 `95fb25f9`、`884edd2c` 删除。
- 与本稿的差别：
  - 运行活着时不写工具片段。等待和应用都不改片段的 `question_status` 和状态，回放 `permission_approval.json` 因此逐字节不变。片段只在运行结束或死亡时由 `approvals.settle_turn_locked` 改写：顶层卡片改为 `waiting_input`，只能活着等待的卡片取消，片段写「Permission unavailable」。进程正常关闭时的例外见下文「进程正常关闭」一条。
  - `permission.ask` 改名 `check`，只评估规则，需要确认时抛 `PermissionApprovalRequiredError`。卡片的提交、等待和应用都在 [approvals.py](../../backend/question/approvals.py)。
  - 运行在等待中被撤销而卡片已答时，答案留给续跑应用，这次调用得到「Permission unavailable」；没有运行凭据的调用得到「Permission required」。
  - 进程正常关闭（`session.status.abort_all` 置位 `shutting_down()`）时，等待中的顶层卡片不取消：`authorize` 在运行的租约下清掉卡片的倒计时，把调用片段置为 `waiting_input`，抛 `QuestionSuspended`；处理器把这个调用挂在卡片上（`_authorise_tool_call` → `_waiting_outcome`），同一步里其他调用照常完成，运行结束后会话是 `waiting_input`。重启后回答与进程死亡后回答相同。停止、撤销、Task 暂停、回合预算用尽和只能活着等待的卡片仍按本稿取消，调用得到「Permission unavailable」。
  - 「允许一次」的授权绑定工具、参数和 `checks`：`continuation.grant` 另存 `tool` 和 `input`，只有参数相同的调用才能用掉它。没有声明对象的工具（例如 MCP）按整个工具询问，`checks` 都是 `[(工具, ["*"])]`，只比 `checks` 会让任意参数通过。
  - /v1 合作方会话（`sessions.api_key_id` 非空）与嵌套调用、子 Agent 和定时任务一样，卡片只能活着等待：运行结束或死亡时取消，调用得到「Permission unavailable」，与「合作方会话的审批仍到点失败」的决定一致。
  - 只能活着等待的卡片在进程死后、恢复前被回答时，续跑 worker 不续跑：`apply_answers` 用与运行结算相同的 `end_live_only_locked` 取消卡片、写「Permission unavailable」，没有别的待应用回答时清掉 `resume_pending` 并返回 None。
  - 审批卡片不能「稍后」：`POST /question/{id}/fold` 对审批卡片返回 409 `QUESTION_NOT_FOLDABLE`（`question.QuestionNotFoldable`）。服务端以前没有「不可折叠」的错误，客户端本来就不对带 `detail.kind` 的卡片显示「稍后」。
  - 关闭扫描是助理的恢复扫描器 `assistant_permissions_closed`（[events.py](../../backend/assistant/events.py) 的 `close_legacy_permission_requests`），每个进程跑一次，只读既没关闭、也没有任何决定（`assistant_commands` 里没有 `request_reply`）的请求，与旧版的待答列表一致；有决定的请求不写 `assistant.permission.closed` 和 `assistant.request.changed`，其中还没应用的决定照旧以 `PERMISSION_GONE` 失败。
  - 卡片存下调用的轨迹标识（`continuation.trace_context`），运行死后应用答案时，轨迹事实仍记在原调用下。
  - 卡片没有得到决定就结束时记 `permission.expired`，`data.reason` 写原因：`live_deadline`（到期）、`run_aborted`（运行中止）、`cancelled`（`invalidate_locked` 的停止和删除）、`superseded`（新消息，包括运行死后才被取代的卡片）、`run_ended`（只能活着等待的卡片随运行结束）、`wait_cancelled`（等待者被取消，例如进程死亡）、`run_revoked`、`question_gone`（助理 Task 不再认可这个决定）。`wait_cancelled` 和 `run_revoked` 只说明等待结束，卡片之后仍可能被回答或取消，所以这两条的事件 ID 带上原因（`permission.expired:卡片 ID:原因`），之后同一请求的 `permission.resolved` 或卡片自己的 `permission.expired` 不会在轨迹库按事件 ID 去重时冲突，投影取最后一条。授权被用掉时，为真正执行的调用记 `permission.requested` 和 `permission.resolved`，`source_kind = "grant"`，`granted_by` 是卡片 ID，请求 ID 是「卡片 ID:片段 ID」。
  - 已知限制：需要审批的工具在同一个片段上再问自己的提问卡片时，`ask` 看到片段上已有的审批卡片，抛 `QuestionGone`。`question_checkpoints` 对 `part_id` 有唯一约束（`uq_question_checkpoint_part`），一个片段放不下两张卡片，改动需要数据库迁移，本批不做。
  - 修复计划重构 25 下的落地记录没有写：本批不改 [v2-review-fixes.md](v2-review-fixes.md)。
- D1 的验证（本地，2026-12-09）：SQLite 上与权限、提问、卡片、助理、记忆、通知、/v1、轨迹和内核相关的 319 个测试文件和回放目录，5382 例通过、118 例跳过；临时 PG16 容器（用后删除）上 `test_durable_approvals.py`、`test_durable_questions.py`、`test_durable_question_failures.py`、`test_card_pipeline.py`、`test_card_admission.py`、`test_trajectory_producers_permission.py`、`test_permission_monotonic.py`、`test_assistant_permissions.py`、`test_kernel_process_death.py` 共 164 例通过。`make check-kernel` 通过，单轮 SQL 预算前后相同（baseline/text 184/46，baseline/tool 291/81，production/text 223/54，production/tool 331/90，语句数/提交数）。Web：`tsc -b`、`check:i18n` 和 `src/features/chat` 等 90 个测试文件通过。App：`flutter analyze` 无错误，chat、inbox、onboarding、通知和语音的 539 例通过。
- 合入前复核（2026-12-09）：独立审查 `546a602f` 的后端，发现 8 项缺陷。7 项由 `699a41dc`、`86b68ad9` 修复，改动见上面「与本稿的差别」里进程正常关闭、授权绑定参数、/v1 合作方、恢复前回答、不能「稍后」、轨迹事实和关闭扫描七条；第 8 项是上面的已知限制。修复后的复核：SQLite 上与权限、提问、卡片、助理、通知、/v1、轨迹、处理器和内核相关的 212 个测试文件和回放目录，2943 例通过、14 例跳过，回放 `permission_approval.json` 不变；`make check-kernel` 通过（188 例），单轮 SQL 预算不变。修复只改后端和文档，Web 与 App 沿用 `546a602f` 上的结果：`tsc -b` 与 `check:i18n` 通过，vitest 958 例中 957 例通过（`WorkspaceLayout.unread` 一例只在并行负载下失败，单独运行和基线都通过）；`flutter analyze` 无错误，Flutter 652 例通过。
- 发布时：在 gw2 上数一下 `permission_rules` 里 `project_id IS NULL` 的规则，记入发布记录，作为以后是否清理的依据（见下表第 4 项）。

已定（2026-12-08，按「自主决定」的授权）：

| 问题 | 决定 | 理由 |
|---|---|---|
| 活着时 5 分钟到点是失败还是挂起 | 按本稿，到点失败 | 与今天的行为一致。挂起要先有准备阶段挂起的测试，留给以后单独评估 |
| /v1 合作方能否看到并回答审批卡片 | 不开放。`public.py` 过滤 `kind == "approval"`，合作方会话的审批仍到点失败 | 今天 /v1 没有权限接口，合作方本来就答不了。开放属于合作方接口的变化，需要产品和合作方对接人同意，并同步更新合作方文档 |
| 定时任务会话的审批 | 到点失败，与今天一样 | 定时任务没有人在看，`question_waiting` 也跳过 `cron` 会话。让它等人回答，需要先有能通知到任务主人的渠道 |
| 助理以前写的账户级规则（`project_id IS NULL`）怎么处理 | 不做数据迁移，存量规则照旧作为账户级规则生效，与缺陷 28 对存量规则的兼容一致。本批起，助理 Task 的审批改走卡片，「始终允许」写入会话的项目 | 清理会悄悄收回用户已经给过的授权。发布时在 gw2 上数一下这类规则，作为以后要不要清理的依据 |
| 届时是否已改蓝绿切换 | 不论是否切换，D1 之前都先发「未知续跑类型改为稍后重试」 | 改动很小，停机切换下也无害，免得发布前再确认一次切换方式 |

缺陷 28 的执行空间区分已由 PR #342 先行落地，不再随本稿实施：`permission_rules.execution_space_kind` 记录写入规则时会话的执行空间种类（本地沙箱、云桌面），新规则只回答同一种执行空间里的询问。存量规则这一列为空，仍对所有执行空间生效。本稿的卡片写入「始终允许」时沿用这一列。
