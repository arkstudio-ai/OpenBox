# 修复 v2 审查发现的缺陷并收敛剩余的内核耦合

- 状态：待验收（第 0 至 6 批已合入 v2，未发布；单租约步骤 5、重构 15 的第 5 步和持久审批的 D2 要在发布后做，见[实施记录](#实施记录)）
- 负责模块：Agent 内核（`backend/agent/`、`backend/session/`、`backend/question/`、`backend/permission/`、`backend/snapshot/`、`backend/tool/framework/`）、Skill、MCP、计费、沙箱与无影桌面的接入层
- 基于：`v2@3edb4bf8`，对照 `main@22e77932` 与 DSH `0.2.3-alpha.2` · 关联：[计划 2](agent-kernel-refactor.md)、[计划 3](agent-media-refactor.md)、[计划 4](agent-step-context-refactor.md)、[停止时把排队消息退回输入框](stop-returns-queued-input.md)

## 现状与问题

2026-12-08 对 v2 做了第五次审查，分七个领域对照 main 和 DSH 的设计：回合编排、上下文与提示词、Skill、工具、插件接口与分层、模型与执行空间、会话与恢复。本稿记录审查得到的事实、每项缺陷的修法和剩余重构的顺序。审查本身没有改代码。

### 核实等级

每一项结论后面标注核实方式，实施前按等级决定要不要先复现。

| 标注 | 含义 |
|---|---|
| 复跑 | 用真实的 Loop、Processor、Driver、Inbox 或持久层，加脚本化的模型流，在本地 SQLite 上复现，并由主审再跑一遍确认 |
| 读代码 | 主审逐行读完了触发路径，没有运行 |
| 未复核 | 分领域审查报告了现象和位置，主审没有再验证。实施前先写一个失败用例 |

探针脚本是一次性的，没有入库。每项修复随提交补一个能区分修复前后的定向测试，场景按本稿「触发与后果」的描述构造。

代码位置相对本仓库根目录，行号对应 `v2@3edb4bf8`。以 `packages/` 开头的路径和 `docs/*.zh.md` 属于 DSH 仓库。

### 量出的事实

| 项目 | main | v2 |
|---|---|---|
| 内核对上层的导入 | 345 处（11-28 测） | 36 处（[基线](../../backend/tests/unit/kernel_import_baseline.txt)：沙箱 23、平台服务 9、`assistant.resource_control` 4） |
| `backend/agent/loop.py` | 5,105 行，主函数约 2,800 行 | 2,949 行，最长函数 145 行 |
| `backend/tool/` | 66 个文件 28.0k 行，含产品工具 | 41 个文件 9.2k 行，产品工具归 `video/`、`image/` 等 |
| 内核包总行数 | 约 4.7 万 | 约 5.3 万，另有 3,600 行工具框架从 `tool/` 归入内核 |
| 内核检查 | 无 | `make check-kernel` 190 项通过 |

v2 当前的结构规模：`_Run` 74 个槽位，`_Step` 43 个，`ToolContext` 53 个字段，`process_step` 27 个参数；注册接口 35 个共 156 个成员，正好等于[结构检查](../../backend/tests/unit/test_kernel_structure.py)的上限；`backend/tests/unit` 平铺 786 个文件。

### 问题分三类

1. **v2 落后 main。** 上次是手工把 main 移植到 `8f22ffc2`，此后 main 又进了 31 个非合并提交，含计费与经销上线后的修复和 5 个迁移。见[一、对齐 main](#一对齐-main)。
2. **缺陷。** 共 30 项，其中 3 项是 v2 新引入的（缺陷 4、19、20），其余在 main 上同样存在。12 项复跑确认，6 项读代码确认，12 项未复核。数据损坏和会话卡死的几项优先。各项的触发、原因和改法见第二至第八节。
3. **对照 DSH 的结构差距。** v2 已经把依赖方向理顺，但多处是「在旧调用点前面加了一层协议」，还没有形成 DSH 那样的少量通用扩展点。共 25 项重构，按风险从低到高分批。

全部条目和批次见[实施顺序](#实施顺序)。

## 目标与范围

完成后：

- v2 包含 main 截至合并时的全部产品与计费修复，两条分支的 Git 拓扑能表达这一点，之后 v2 合入 main 不需要再逐文件比对。
- 文件编辑工具不再改动用户没有要求改的内容；按停止后会话能继续使用；自动压缩不改变本轮的输出格式、工具和产品上下文；删除旧回合不会让会话无法读取。
- 同一轮内系统提示词逐字节稳定，模型看到的每类输入都能从会话记录重建。
- 新增一种沙箱、一个模型或一个 Skill 来源时，改动落在对应的提供方，不需要改 `backend/agent/` 下的文件。

保留的行为：

- 重试、压缩的提交路径、租约与领取和结算的顺序、任务交接仍由内核直接编排。DSH 把它们做成插件，OpenBox 多租户、计费且需要崩溃恢复，这部分硬编码是对的。
- 工具延迟加载、常驻核心和意图包的设计不变（原稿可用 `git show 4bb0d546:docs/TOOL_SCHEMA_DEFERRED_LOADING_PLAN.md` 查看）。
- 带事务语义的契约保留专用接口：Inbox 事件、结算参与者、运行参与者、模型计量、准入回执、副作用对账。
- 模型历史继续由一份事件日志投影得到，派发前的摘要校验不变。

本稿明确不做：

- **不搬目录。** 全量迁移要改约 5,500 条生产导入语句（其中 3,600 条是函数内导入）、5,500 条测试导入、1,050 个测试 patch 字符串和 13 处引用 `trajectory.*` 的部署脚本。先做[重构 14](#六插件接口分层与目录)，它用一天左右的工作量换到同样的可读性。
- **不引入 CI。** 沿用 `make check-kernel` 作为入口，新增的检查都以普通测试的形式加进这个目标。
- **不改存储格式的主结构。** 消息行与事件日志并存的格局保留，只收敛写入口。

## 方案与取舍

### 实施顺序

每一批是若干个指向 v2 的 PR，PR 标题写明条目编号。同一批里的条目互不依赖，可以分开合。

| 批 | 目标 | 条目 | 规模与风险 | 前置 |
|---|---|---|---|---|
| 0 | v2 不再落后 main | [第一节](#一对齐-main) | 53 个冲突路径加一次迁移合并，中 | 上一轮适配的验收 |
| 1 | 不再损坏数据，会话不再卡死 | 缺陷 11、12、1、26、27，缺陷 5（随重构 4），缺陷 21 | 逐项小到中。缺陷 11 的第二步要发容器镜像 | 缺陷 21 的优先级见[待拍板](#待拍板) |
| 2 | 其余缺陷 | 缺陷 2、3、4、6、7 至 10、13、14、22、28 至 30。缺陷 17 至 20、23 至 25 先写失败用例再修 | 逐项小 | 缺陷 4 要跑评测，缺陷 28 要拍板 |
| 3 | 不改行为的结构收紧 | 重构 14，重构 15 的第 1 步，重构 18 里已满足删除条件的各项，各节的「顺手清理」 | 小，几乎都是删除和新增检查 | 无 |
| 4 | 中等重构 | 重构 3、5、7 至 13、16、17、19、21、24，重构 15 的第 2 至 4 步，重构 25 里除持久审批以外的部分 | 逐项中。重构 11 顺带解决缺陷 15、16 | 重构 12 先于 10，重构 19 先于 21，重构 24 先于 6 |
| 5 | 大重构 | 重构 2、6、20、22、23 | 大，以机械改动为主 | 重构 22 先于 23 的修复部分 |
| 6 | 风险最高的部分 | 重构 1 的第二步，重构 15 的第 5 步，重构 25 的持久审批 | 大，高 | 第 5 批完成且回放与围栏测试全绿。动手前各写一份设计 |

第 0 批排在最前，因为 main 每天在动，拖得越久冲突越多。第 1 批不依赖它，可以同时进行。第 3 批先于第 4 批，是让后面的重构有检查可依：反向导入有了基线，接口成员数如实统计，之后每个 PR 的结构变化都看得见。

### 一、对齐 main

**现状。** `080709d0`（12-07）把 main 的产品与计费改动手工移植到 v2，基线是 `main@8f22ffc2`，没有做 Git 合并，所以两条分支的共同祖先仍是 `69cad87e`。此后 main 又有 31 个非合并提交。对 `backend/` 的净变更是 124 个文件、+5,335 / −784 行。

| 类别 | main 上的提交 | v2 的状态 |
|---|---|---|
| GPT 额度 | `58b031e7` 整轮准入一次，带迁移 `rf02a1b2c3d4` | 缺失。v2 每次模型调用都查额度（`backend/billing/service.py:154-160`）。enforce 模式下，额度在一轮中途用尽时后续步骤被拒绝。读代码 |
| 固定模型的上限 | `6449f97a` 输出上限 128,000、窗口 1,050,000，带迁移 `rf07a1b2c3d4` | 输出上限缺失。v2 对 `openai/gpt-6.2-sol` 解析出 32,000（`backend/agent/model/capabilities.py:265-304`：内置规则只认 `gpt-5*`，配置值只能调低）。长的工具参数会以 `length` 结束，重试得到同样的结果。窗口已是 1,050,000。复跑 |
| 合作方接口 | `03ec1d45` 恢复 `/v1` 的聊天、交付与积分合同；`0e0a7de1` `/v1` 的子任务和定时会话按视频积分计费 | 缺失。v2 以 `session.api_key_id` 判断合作方（`backend/billing/service.py:132`），子任务和定时会话没有自己的 API Key，会去扣消费者的 GPT 额度，而合作方工作区没有这项额度。读代码。另报：合作方会话请求 `xhigh` 被固定成 `medium`（`backend/agent/loop.py:659-660`）。未复核 |
| 支付与退款 | `d095017b` 升级差价与付款日期、`7be461c1` 订单关闭时释放结账预留、`8c661879` 退款重试的重算与对账、`85bcc9d0` 其余上线修复 | 缺失（`backend/billing/checkout_reservations.py` 不存在） |
| 经销 | `2abf2057` 结账归属与销售邀请（迁移 `rf06a1b2c3d4`）、`d9367647` 和 `6f19d260` 销售链接与二维码 | 缺失 |
| 定时营销 | `8041bd0d` 强制定时营销预算 | 缺失 |
| 交付水印 | `d9c5be1b` 在定时器之外补发水印交付、`0f1a2977` 缺字体可重试并限制恢复并发、`55f7f411` 交付标签 | 缺失 |
| 模板审核 | `e4b5b780` 直接提交与独立的管理员试做（迁移 `mt9c5e7f2a4b`、`mtac6f8b1d2e`） | 缺失 |

**改法。**

1. 先完成[上一轮适配](agent-step-context-refactor.md#远程-main-增量适配计划2026-12-07)的验收，确认 `main@8f22ffc2` 之前的改动确实都在 v2。
2. 在 v2 上记录一次与 `main@8f22ffc2` 的合并，策略取 v2 的树（`git merge -s ours 8f22ffc2`）。树不变，只让 Git 知道这个点已经合过。
3. 之后用普通合并接 main。预演（`git merge-tree --write-tree --merge-base=8f22ffc2 origin/v2 origin/main`）的冲突路径是 53 个；不做第 2 步直接合是 202 个（146 个内容冲突、41 个双方新增、9 个改删冲突、2 个改名冲突）。
4. main 的修复有一部分落在 v2 已经搬走的文件上，按下表落位，不要把旧路径的文件带回来：

| main 改的文件 | v2 的落位 |
|---|---|
| `backend/agent/loop.py` 里的 `admit_gpt_turn` 调用 | 计量插件（`backend/billing/plugin.py`）。准入在回合开始时做一次，把准入时间写在触发消息上，后续调用凭它放行。内核不 import `billing.gpt_quota` |
| `backend/agent/llm.py` 的输出上限 | `backend/agent/model/capabilities.py`。配合[重构 19](#七模型与执行空间)，让声明值优先于按名字的启发式 |
| `backend/agent/compaction.py` 的窗口与准入 | `backend/agent/context/compaction.py` 和 `backend/agent/model/capabilities.py` |
| `backend/agent/model_resolve.py` | `backend/agent/model/resolve.py` |
| `backend/tool/video_compose.py`、`video_analyze.py`、`video_production.py` | `backend/video/tools/compose.py`、`analyze.py`、`production.py` |
| `backend/tool/autopilot_run.py`、`hot_trends.py`、`task.py` | `backend/autopilot/run_tool.py`、`backend/trends/tool.py`、`backend/tool/builtin/task.py` |

5. 迁移链再做一次显式合并修订。v2 的头是 `fx07a3b562cd`，main 新增 `rf02`、`rf06`、`rf07`、`mt9c`、`mtac` 五个修订。沿用上一轮的做法，在 PostgreSQL 上从空库、main 头、v2 头三条路径升级到同一结构。

**取舍。** 第 2 步之后，Git 不会再提示 `8f22ffc2` 之前漏移植的内容，所以它依赖第 1 步的验收。另一条路是继续手工移植，代价是每次都要重新比对全部差异，而且 main 每天在动。

### 二、回合编排与停止

**缺陷 1 · 流式中途按停止，已领取的输入一直停在 `claimed`**（main 同样存在；复跑）

- 触发与后果：回合正在流式输出第一段回复时用户按停止。
  - 普通会话：被停止那一代领取的 Inbox 行保持 `state=claimed, outcome=None`，回复保持 `finish=None`，两轮孤儿扫描都不处理。要等用户再发一条消息，新回合把尾部修成 `aborted`，再过一轮扫描，它才以 `recovered` 结算。同步发送接口 `POST /session/{id}/message` 等这条输入结束时没有超时（`backend/api/sessions.py:775`），会一直轮询。
  - 助理主会话：`backend/assistant/queue.py:26-29` 在主会话有任何 `claimed` 行时不选下一轮。停止后第二条消息被受理但永远不被领取，两轮完整的 `recover_agent_work_once` 也没有变化。
- 原因：停止先撤销运行票据、后等待这一代结束（`backend/session/abort.py:221-222`）。运行的下一次受保护写入抛 `RunRevoked`，`_on_run_revoked`（`backend/agent/loop.py:2515-2519`）只释放租约，`settle_claimed_inbox_items` 没有机会执行。停止的维护代际（`backend/session/abort.py:241-286`）只写中断标记和待办状态。孤儿扫描看到已有回复就跳过（`backend/agent/inbox.py:2297-2302`、`2367-2376`）。
- 改法：新增 `settle_stopped_generation(identity, maintenance_lease)`，把未完成的回复收成 `aborted`、结算这一代的领取、关闭悬空的工具卡片。停止的维护代际和 `_settle_orphaned_generation` 都调用它，后者顺带修复已经卡住的存量行。函数体可以取自 `repair_interrupted_session`（`backend/agent/recovery.py:546`），它对过期标记已经做了同样的写入。约 150 行加测试。
- 同步修正文档：[内核架构](../architecture.md)和[停止退回](stop-returns-queued-input.md)里「已领取的输入随被中止的代际收尾」在这条路径上不成立，修复后才成立。
- 不受影响：被新消息抢占的路径和助理 Task 的取消，这两条由运行自己以 `aborted` 结算。

**缺陷 2 · 补充输入的附件终态失败时，回合中途写出 Task 结果**（main 同样存在；复跑）

- 触发与后果：Task 的执行会话在第 2 步，此时补充一条带附件的输入，附件因不可重试的原因传输失败（来源变更、资产不可用、订阅失效）。回合继续运行，但 Task 已经显示 `error`。回合结束时再写一条 `succeeded`，`latest_result_id` 仍指向那条错误，同一回合有两个 `turn.finished`。
- 原因：`backend/agent/loop.py:788-794` 以 `deliver_attachments=True` 领取并丢弃结果；这个边界只有补充输入时 `close_turn` 为真（`backend/agent/inbox.py:2022`），于是 `_settle_delivery_failures` 写收尾错误回复并提交 `TurnResult("delivery_error")`（`backend/agent/inbox.py:1860`）。
- 改法：第一个边界之后的边界只结算失败的那一条（`close_turn=False`，不产生 `TurnResult`）。第一个边界的行为不变。约 20 行。

**缺陷 3 · 补充输入的附件暂时失败时，整个运行中的回合被结束**（main 同样存在；读代码，前半段复跑）

- 触发与后果：同上，但失败原因可重试（沙箱不可达、桌面未连接）。已经跑了多步的回合被整代保留为 `error`。
- 原因：`InboxAttachmentDeliveryPending`（`backend/agent/inbox.py:2025`）与 `InboxAttachmentError` 是兄弟类，`_claim_step_inputs` 只捕获后者（`backend/agent/loop.py:795`），异常走到 `_on_run_error`。
- 改法：在 `_claim_step_inputs` 捕获它，保留这条输入的领取状态，下一个边界重试投递，回合继续。第一个边界维持现有设计（此时还没有任何执行）。
- 未查：恢复流程拿到这一代之后的行为。

**重构 1 · 一个运行只有一个所有者**

- 现状：一个运行同时持有 Driver 租约（`backend/agent/driver.py:47-48`）和提问运行时的票据（`backend/question/runtime.py:29`、`621-635`），各有自己的代际计数和心跳，两个计数会分叉。每次受保护写入要核对两者（`backend/session/agent_event_log.py:474-487`）。`run_loop` 有 5 个退出处理（`backend/agent/loop.py:394-405`）和一个 96 行的 `_close_run` 负责把两者对齐。缺陷 1 是直接后果。
- DSH：每个回合一个取消控制器和一个收件箱，没有第二个身份要对齐（`packages/core/agent-loop/src/agent.ts`）。
- 改法分两步。第一步就是缺陷 1 的修复。第二步让 Driver 行成为唯一的租约，提问运行时的代际退化成回合纪元，不再有 `lease_until` 和心跳。这一步会动 `backend/question/runtime.py`、`backend/agent/driver.py` 和所有用写入围栏的地方，风险高，放在最后一批，回放和围栏测试全绿才能合。
- 第二步的设计：[一个运行只有一个租约](run-single-lease.md)（草案，基于 `v2@67c07576`）。

**重构 2 · 阶段之间传值，不共享整个 `_Run`**

- 现状：15 个步骤阶段、6 个运行阶段和 5 个退出处理都接收整个 `_Run`（74 个槽位，`backend/agent/loop.py:296-342`、`2710-2726`），其中混着只在一步内有效的缓存（`device_locales`、`inbox_accepted_at`、`exposure_user`、`fresh_reveals`）。`process_step` 的 27 个参数里有 5 个只有测试在传（`execution_lookup`、`step_executable_ids`、`provider_to_canonical`、`provider_binding_digest`、`provider_dialect`，`backend/agent/processor.py:399-449`）。`_prepare_tool_call` 有 220 行。
- DSH：`step()` 是一个约 170 行的函数，靠传值，除了会话日志没有东西活过一步。
- 改法：把[计划 4](agent-step-context-refactor.md#分批实施)第 3 批「收窄单步接口」和[六项补充重构](agent-step-context-refactor.md#六项补充重构)第 6 项写下的目标做完：领取返回本步输入，规划请求返回 `_StepRequest`，派发返回 `_ProviderStep`，结算返回流向；`_Run` 只留身份、租约、预算、取消信号和跨步计数。删掉 5 个遗留参数，相关测试改用 `StepToolBinding`。`_prepare_tool_call` 按解析、授权、提问处理拆成三段。中到大，机械改动，`make check-kernel` 的回放覆盖顺序。

**重构 3 · 计划模式收进一个插件**

- 现状：计划模式的切换文案、计划文件准备和 `PlanPart` 写入在主循环里（`backend/agent/loop.py:1447-1488`、`2218`）。`choose_agent`、`validate_request_context`、`revision_fragments` 三个分发点只为它服务。`backend/agent/hooks.py` 还直接导入 `tool.builtin.plan.PlanRejectedError`，这条在导入基线里。
- DSH：计划模式是挂在 `agent/pre-step` 上的插件（`packages/plan/plan-mode/src/index.ts:229`）。
- 改法：收进一个插件，复用已有的 `AgentChoice` 和 `Contribution` 接口，并入上面三个分发点。内核按工具名分支的其余位置（哪些工具算提问、权限主体、结果元数据）归[重构 12](#五工具定义与执行)。

**顺手清理。** `backend/agent/loop.py:617` 直接 import `assistant.resource_control`，改用 13 行之前已经在问的 `RUN_START` 挂起检查，基线可以减一条；`backend/agent/loop.py:1697` 调用了沙箱管理器的私有函数 `_ensure_session_dir`；`backend/agent/loop.py:795-802` 和 `backend/agent/inbox.py:1370-1380` 捕获 `InboxAttachmentError` 的分支已经不可达；`backend/agent/loop.py:2356` 把 `agent="assistant"` 写成了字面量。

### 三、上下文与提示词

**缺陷 4 · 目录延迟加载的首步让系统提示词来回翻转**（v2 新引入；复跑）

- 触发与后果：默认开关、默认的 `portable` 暴露方式，装有 `dev-browser` Skill。每一轮的第 1 步使用延迟目录，系统提示词按「没有浏览器 Skill」渲染。模型调用 `skill`、`skill_search` 或 `capability_search` 之后目录激活，下一步渲染出浏览器手册。下一轮开头又回到延迟状态。两轮四个请求的系统提示词长度依次是 27,070、33,324、33,324、27,070 字符，翻转处与上一个请求的公共前缀只有 3,275 字符。系统消息排在请求最前面，翻转之后整段提示词和全部历史都读不到缓存，每个这样的回合付两次。
- 原因：`backend/agent/loop.py:1238-1239` 把本步 `skill` 加载器的 `model_invocable_names` 传给 `compose_system_prompt`。延迟目录下它是空集（`backend/tool/framework/tool.py:352`、`backend/agent/tools/resolution.py:256-275`），`backend/agent/prompts/system.py:1283-1296` 据此换文案。这个函数自己的说明写着工具集合不能来自某一步的收窄（`backend/agent/prompts/system.py:1268-1275`），但没有检查。由 `10164316`（12-01）和 `be13850c`（12-04）引入，main 调用 `get_system_prompt(model_id)` 时不带 Skill 输入。
- 改法：打开 `browser_prompt_on_demand` 并删除旧的浏览器手册路径。开启后四个请求都是 27,287 字符，完全一致。[计划 4](agent-step-context-refactor.md)的缓存表里，这条路径已经测得 99.2% 对 0% 的缓存读取。开启前跑一轮 24 题评测确认行为。
- 同步修正文档：计划 4 缓存表里「Skill 始终可用 98.5%」一行描述的不是默认配置。默认配置下每轮首步都是延迟目录。

**缺陷 5 · 自动压缩之后，本轮输入的属性全部丢失**（main 同样存在；输出格式和工具暴露两项复跑，其余三项读代码）

- 触发与后果：回合的第一步因为上下文超过阈值而压缩。压缩成功后会追加一条合成的用户消息「Context was compacted. Continue working on the current task.」，此后本轮读到的「用户输入」就是它。
  - 结构化输出：API 调用方带 `output_format` 发消息。不压缩时请求带 `tool_choice=required` 并提供 `StructuredOutput`。压缩后同一轮不再提供，回合以纯文本结束，`structured = None`。调用方要的是 JSON，拿到的是一段文字。
  - 工具暴露：以「调研某站点能否读取动态页面」为例，不压缩时请求带 18 个工具。压缩后第一个真实请求只有 11 个，`web_search`、`web_fetch`、`browser_action`、`computer` 都不在。工具块变了，缓存在压缩之后再丢一次。
  - Light 的引导动作（`backend/light/production_form.py:316-327`）、记忆召回的查询（`backend/memory/turn_context.py:152-167`）、设备语言与时区（`backend/core/device_locale.py:62-68`）都从同一条消息读取，同样丢失。这三项没有运行验证。
- 原因：`backend/agent/loop.py:826` 把最新的用户消息当成本轮输入（`r.last_user`）。至少 11 处从它读取回合级的事实：`backend/agent/loop.py:1040-1041`、`1058`、`1068-1087`、`1107-1109`、`1201`、`1336`、`1390`、`1409-1412`、`1670`、`1724`。认识压缩续跑消息的只有 `backend/skill/selection.py:31-35` 和 `backend/agent/loop.py:1068`。
- 改法：见[重构 4](#三上下文与提示词)。

**缺陷 6 · 一次摘要失败就结束用户的回合**（main 同样存在；读代码）

- 触发与后果：请求达到窗口的 80%（`backend/core/config.py:40`）。摘要调用失败一次，回合就结束且没有回答，而窗口还剩 20%。失败可以是供应商报错、返回了工具调用而不是文本、文本里带工具标记、摘要没有变小，或者范围漂移。分领域的探针里，摘要以工具调用返回时得到「Compaction response did not finish normally: tool_calls」和一条空回复。
- 原因：`process_compaction` 的这些路径都返回 `"stop"`（`backend/agent/context/compaction.py:757`、`852`、`992`、`1045`），`compact_for_step` 把它转成 `COMPACTION_STOP`（`backend/agent/context/pressure.py:252-254`），主循环退出。`max_retries` 管的是另一种情况：压缩成功但缩得不够。
- 改法：压力压缩失败、而请求仍低于硬上限时，记录后继续本轮。可选的阶段摘要已经是这样处理的（`backend/agent/context/pressure.py:241-251`）。只有供应商真实报出溢出且压缩失败时才结束回合。
- DSH：预步压缩失败时记录并继续（`packages/compaction/compaction-basic/src/index.ts:180-187`）。

**较小的问题**（均未复核）

- 工具输出修剪按「字符数 ÷ 4」估算（`backend/agent/context/compaction.py:1197`、`1428`、`1439`）。在中文样本上，它是请求级估算的三分之一到四分之一，`PRUNE_PROTECT = 40_000` 实际保护了约 11 万到 16 万 token 的中文工具输出。修剪得少，代价更高的摘要压缩就来得更早。改用已有的 `proxy_token_count`。
- 召回块和 Light 的流程数据只附着在最新输入上（`backend/agent/loop.py:1385-1392`、`1409-1412`）。下一轮投影同一条消息时不带它们，上一轮的每一步都要未缓存地重读一次。这是「召回不落库」带来的成本，计划 4 的缓存核算里没有列。
- 原生工具搜索的回放不看修剪标记（`backend/agent/context/message_projection.py:231`，普通路径在 `:325-330` 检查）。默认方式是 `portable`，当前不生效。
- `backend/session/surface_log.py:62` 还在剥离 `context_position`，对应的机制已经被 `5f3000c5` 删除。计划 4 的 P2.4 和「稳定布局」数据仍在描述它。

**重构 4 · 回合输入有稳定的身份**

- 现状：见缺陷 5。压缩用一条合成消息顶替了本轮输入，11 个读取点里有 9 个不知情。
- DSH：压缩不产生新输入。摘要和检查点消息原位替换被遮蔽的区间，最新的真实输入仍是最新的（`packages/compaction/compaction-basic/src/region.ts:497-514`）。供应商报溢出时，压缩后对同一个请求返回重试（`packages/compaction/compaction-basic/src/index.ts:228-271`）。
- 改法：每次运行解析一个 `turn_input`，取最新的、类型不是 `compaction_continuation` 或 `stage_summary_continuation` 的用户消息，取法与 `backend/skill/selection.py` 现有的一致。11 个读取点改读它，`r.last_user` 只留给终止判断和父子链接，然后删掉那两处特判。约 60 行加一个辅助函数。每个读取点配一条回归：同一回合在开头压缩与不压缩，发出的工具集合、输出格式和语言必须相同。`should_terminate` 和 `backend/session/event_range.py:191-350` 的回合边界规则仍要看到真实的最新消息。

**重构 5 · 系统提示词的前缀由结构保证稳定**

- 现状：`backend/agent/prompts/layout.py` 只有 7 行，把本步材料拼进同一条系统消息，排在全部历史之前。这些材料包括限制、续跑指令、助理视图片段、沙箱报错文本、可见性说明和结构化输出提示（`backend/agent/loop.py:1250-1280`），任何一项变化都让整段历史重读。`backend/agent/prompts/system.py` 有 1,357 行：约 735 行是六套完整的提示词，505 行用精确匹配替换来改这些字符串，靠导入时的 `_validate_variant_edits()` 兜底。四个开关给每套提示词最多 16 个变体，固定模型下只有 `PROMPT_OPENAI` 在用。提示词构造里还有按名字的判断：`agent_def.name in ("build", "plan")`（`backend/agent/loop.py:2791`、`2854`）、`sandbox_provider == "wuying"`（`:2817`）、托管缓存段落（`:2841`）。
- DSH：系统提示词组装一次后冻结，之后的变化作为 `system/message` 事件追加在尾部（`packages/core/system-prompt/src/admission.ts`）。各部分通过 `ctx.systemPrompt.section()` 注册，组装代码里没有模型名和产品名。
- 改法：
  1. 缺陷 4 的修复。
  2. 本步片段移出系统消息，放进历史之后的一条仅请求可见的消息，`MAX_STEPS_PROMPT` 已经是这样做的。这一步改变模型读到步骤规则的位置，要跑一次 24 题评测。
  3. `make check-kernel` 增加一条回放断言：默认开关下，同一运行内以及工具集合相同的两轮之间，系统消息逐字节相同。
  4. 评测通过后删除五套不用的提示词常量和替换辅助函数，约 1,000 行。沙箱事实和托管缓存段落改成沙箱模块注册的 `PromptSection`。`backend/agent/prompts/base.py` 和 `backend/agent/prompts/sections.py` 已经是统一提示词的注册表。

**重构 6 · 记录模型看到了什么**

- 现状：`checkpoint_model_request`（`backend/session/agent_event_log.py:3087`）只保存三个摘要值和事件位置，说明里写明原始提示词不返回也不写入事件日志（`:3020`、`:3049`）。请求可以校验，但在代码、开关、Skill 目录、记忆或会话状态变过之后无法重建，至少 12 类输入没有落库。已经造成的问题有三个。缓存未命中无法事后解释，计划 4 为此另建了评测器。读取范围只写进进程日志（`backend/agent/loop.py:1214`），[记忆二三阶段](../kernel-refactor/memory-stage2-3.md)把「本轮读取范围写进事件日志」列为未完成。压缩看到的上下文与实际请求不同。
- DSH：规则是「模型可见即已记录」。配置和工具定义变化时记 `request/header`，系统提示词变化时追加 `system/message`，上下文提供方只在内容变化时记一份快照。
- 改法：保留摘要值，在它后面加按内容寻址的存储，每个不同的系统片段、每套不同的工具定义各存一行，键就是已有的摘要。`model.requested` 增加一个有序列表，记录仅请求可见的附加内容（名称、摘要、锚定的消息 ID）和读取范围。涉及隐私的正文（记忆召回）只记摘要和来源 ID。无行为变化。约 150 行加一张表，配一个供测试使用的重建函数。它新增事件内容，排在[重构 24](#八会话恢复与子-agent)之后。

**重构 7 · 压缩只有一个触发入口，产品规则移出压缩模块**

- 现状：`create_compaction` 有 6 个调用点（`backend/agent/context/pressure.py:213`、`283`、`319`、`356`、`392`，`backend/api/sessions.py:1204`），其中三个是同一个判断在一步内的三个时点各做一次。`process_compaction` 是一个 524 行的函数。内核模块里有约 340 行产品规则：调研证据台账及其正则（`backend/agent/context/compaction.py:61-100`）、Skill 专用的修剪策略和开关后面的第二个选择器（`:1210-1474`）、助理的滚动摘要（`:1607-1641`）。死代码有 `provenance` 参数（`:761`、`:782`）和 `is_overflow`（`:116`）。
- DSH：一个 `CompactionEngine` 接口，入口是 `compactIfNeeded(agent, 'pressure' | 'context-overflow', signal)`。工具结果修剪和图片转存是独立的插件。
- 改法：`backend/session/event_range.py` 和 CAS 提交不动，改它们外面的部分。
  1. `ContextPressure` 提供一个 `maybe_compact(reason)`，三个时点都调它，判断和失败策略（缺陷 6）只写一次。
  2. 插件注册一个小的策略协议，分别提供摘要指令与证据（调研）、修剪策略（Skill）、滚动计划（助理）。`kind_policy.summary_instructions` 已经是这个形状。
  3. `prune_stale_skill_copies` 定下去留之后只留一个选择器（见[重构 9](#四skill)），删除 `provenance` 和 `is_overflow`，修剪的估算改用 `proxy_token_count`。
- 规模：约移动 400 行、删除 150 行。压缩有回放覆盖（`backend/tests/replay/cases/compaction.json`）。

### 四、Skill

**缺陷 7 · 一个名字不合规的桌面 Skill，让 Agent 看不到所有桌面 Skill**（main 同样存在；注册表层面复跑，沙箱用的是假对象）

- 触发与后果：桌面上有一个 `SKILL.md`，front matter 写的是 `name: tools/helper`、`name: a\b`，或者 YAML 块标量（会带一个尾随换行）。它可以来自用户、`skill_manage`，或者按 URL 安装的包。此后 `skill_search`、`skill` 加载和提及选择器失去所有桌面 Skill，包括用户自己的。探针里，正常时有 17 个，装入一个 `tools/helper` 之后剩 15 个（只有内置的），诊断是 `provider_snapshot_rejected wuying-scoped`，卸掉之后恢复 17 个。Skill 页面不经过注册表，仍然显示全部已安装，用户无从知道是哪个包出了问题。
- 原因：Action Server 原样上报 front matter 里的名字（`container/action_server.py:2056-2058`）。`backend/skill/providers/sandbox.py:41-56` 只截断不校验。`_validate_candidate` 对这一行抛错（`backend/skill/registry.py:340-342`），外层的 `except` 拒绝整个提供方快照（`:789-813`），`for_invocation()` 只返回主机上的回退项（`:231-237`）。
- 改法：在沙箱提供方的入口逐行校验，丢掉坏行并给出一条指向该包的诊断，快照保持完整。Action Server 在安装时拒绝这类名字。`_required_text`（`backend/skill/user_library.py:77-86`）补上制表符和换行的检查。
- DSH：在读取边界逐文件过滤（`packages/skill/skill-filesystem/src/index.ts:835-836`），注册表的校验只当作提供方契约的检查。

**缺陷 8 · 停用的经验 Skill 仍然可以被 Agent 加载**（main 同样存在；未复核）

- 触发与后果：经验启用时发布为名叫 `experience-<id>` 的个人 Skill，打开 Skill 页面时它的归档被恢复到桌面。用户停用这条经验后，库和 Skill 页面都不再显示它，但 `skill_search` 还能找到，`skill` 还能加载。来源记忆被遗忘之后也一样。
- 原因：`retire` 只改数据库状态（`backend/memory/experiences.py:202-209`），不卸载桌面副本。个人提供方不再认领这一行（`backend/skill/providers/personal.py:106-107`），同一个桌面目录改由 `wuying-scoped` 列出并胜出（`backend/skill/providers/sandbox.py:196-230`）。
- 改法：停用和撤销时卸载桌面副本。沙箱提供方同时排除没有有效授权的 `experience-*` 目录，兜住卸载失败的情况。
- 未查：移动端在停用时是否自己卸载。

**缺陷 9 · `skill_manage(action="export")` 把任意已安装的包变成用户自己的个人 Skill**（main 同样存在；未复核）

- 触发与后果：HTTP 的发布接口拒绝用户不拥有的包，理由是文件系统里的副本不能证明作者身份（`backend/api/metadata.py:419-424`）。模型可以调用的导出动作读取任意已安装目录并调用 `upsert_personal_snapshot`，没有归属或来源检查（`backend/skill/skill_manage.py:187-194`），于是产生了归属行。对上传或按 URL 安装的包，此后发布接口就会放行。发布仍然要过审核，受影响的是来源的真实性，不是直接分发。
- 改法：导出只生成下载，不写归属行。或者套用与 `publish_skill` 相同的检查。

**缺陷 10 · 个人归档入库和转发之前没有经过说明里写的校验，两处读取没有大小上限**（main 同样存在；未复核）

- 现象：`backend/skill/archive.py:1-13` 写明归档在持久化、转发或发布之前校验，但 `validate_skill_zip` 在生产里只有 `backend/light/video_templates.py:182` 一个调用方。`upsert_personal_snapshot` 及其调用方、恢复上传（`backend/api/metadata.py:269-273`）都没有调用它。Action Server 解压时有自己的策略，所以缺的是第二层防线，不是敞开的路径穿越。`download_skill_archive` 返回 `resp.content`，不限大小（`backend/sandbox/client.py:1366-1382`），这些字节来自用户可控的桌面，并且写进数据库列。`POST /skill/upload` 用 `await file.read()` 读完整个上传（`backend/api/metadata.py:637`）。
- 改法：只保留一套归档策略，在持久化和转发归档的三处调用。现在有两套上限不同的校验器（`backend/skill/archive.py:28-31` 和 `backend/skill/package_validation.py`）。两处读取改成带上限的流式读取。
- 未查：反向代理的请求体上限，Action Server 是否限制归档大小。

**重构 8 · 「这个用户有哪些 Skill」只有一个读取入口**

- 现状：五个读取方里只有两个走注册表。Skill 页面直接调用 `client.list_skills()` 并使用自己的合并规则，还在 GET 请求里顺带把归档上传到桌面（`backend/api/metadata.py:229-302`）。常驻内置目录读的是进程级的旧缓存（`backend/skill/skill_tool.py:907-934`）。助理的状态工具另读一遍（`backend/assistant/tools/status.py:129-142`）。由此有两个主机目录扫描器、两套合并实现（`backend/skill/registry.py:953-1043`、`backend/skill/precedence.py:81-114`），以及三种「这个桌面 Skill 是不是用户个人的」判断（`backend/skill/user_library.py:1418-1548`、`backend/skill/providers/personal.py:103-107`、`backend/api/metadata.py:245-255`）。缺陷 7、8 都表现为两条路径给出不同的答案。同名时页面列出的是桌面那一行，Agent 加载的却是内置那一个。
- DSH：`ctx.skills` 是唯一的读取接口，目录、`/name` 手势和工具加载都调用它。摘要里带 `source`、`provider` 和 `resourceBase`，界面不需要第二次查询（`packages/skill/skill/src/index.ts:72-76`、`393`）。
- 改法：
  1. `SkillCatalogSnapshot` 在 `for_invocation()` 旁边增加一个管理视图，包含全部行（含不可调用的），带提供方和归属标签。Skill 页面和助理状态工具读这个视图。
  2. 归档恢复从 GET 移到显式的一步：一个 POST，或者沙箱就绪钩子。
  3. 常驻目录从快照取行，删除 `backend/skill/skill.py`（244 行）和它的进程级缓存。
  4. 归属判断收成一个函数，个人提供方和页面共用。
  5. 删除 `precedence.merge_listing`、`_collect_permitted_skills` 和 `_execute_skill` 的旧分支。
- 规模与风险：约删除 600 行、新增 150 行，分三个 PR。Skill 页面的行序和标签会变，恢复的时机会变，需要页面测试，并在一台重建的桌面上手工过一遍。

**重构 9 · 加载后的 Skill 只有一种生命周期**

- 现状：同一个 Skill 有两条路。
  - 模型加载的正文是 `skill` 工具结果，落库，受 2,000 行或 50 KB 限制，永不修剪（`backend/agent/context/compaction.py:21`、`1190`）。两个工具描述都让模型在每个新请求重新加载（`backend/skill/skill_tool.py:71`、`77`），去重放在默认关闭的 `skill_reload_dedupe` 后面（`backend/core/config.py:179`）。最大的内置 Skill `minimax-h3` 每次约 34 KB，十个请求会留下约 340 KB 相同的文本，直到整段摘要。
  - 用户选择的正文是每次投影时附加到最新用户消息的游离片段（`backend/skill/selection.py:352-388`），不落库、不进摘要，上限按模型输入预算计算（`:305-339`），只对最新一批输入生效。下一个请求里，模型看得到自己之前的动作，看不到产生这些动作的指令。
  - 结果是两套大小上限、两套持久化规则，以及两个「下一轮还在不在上下文里」的答案。
- DSH：一种生命周期。工具加载是普通的工具历史。`/name` 手势追加一条用户角色的消息，用同一个渲染函数，同样记录、同样进摘要。压缩的各个包里没有 Skill 代码，也没有按工具的修剪例外。
- 改法：
  1. 跑完两个开关在等的评测，打开 `skill_reload_dedupe` 和 `prune_stale_skill_copies`（`backend/core/config.py:181`），删除关闭分支和 `PRUNE_PROTECTED_TOOLS`，约 150 行。工具已经声明了正确的策略（`never_prune=True, supersede_key="name"`，`backend/skill/skill_tool.py:598-626`），只是修剪器在开关后面才读它。
  2. 用户选择记录为一条合成的、已完成的 `skill` 工具片段，使用同一个渲染函数和元数据。这样只有一套上限、一套修剪规则，`backend/light/example_gate.py:48-80` 也不必再匹配标题字符串。这一步改变后续回合看到的内容，「重新选择失败即关闭」的规则必须保留。

**重构 10 · Skill 提供方成为真正的扩展点，内核不再认识 `skill`**

- 现状：
  - `SkillProvider` 是干净的协议，注册表也支持注册、注销和失效。但五个提供方和它们的 ID 写死在 `backend/skill/provider.py:24-65`，没有插件级的注册点。Light 不能把视频模板声明成提供方，只能写 `UserSkill` 行。
  - 消费方了解提供方的细节。`backend/skill/skill_tool.py` 自己读主机文件（`:108-165`），两处特判 `dev-browser`（`:510-516`、`:566-572`）。
  - 信任等级靠提供方 ID 字符串在三处推断（`backend/skill/provider.py:37`、`backend/skill/skill_tool.py:924`、`backend/skill/registry.py:931-951`）。
  - `host-project` 在生产里读的是后端容器上不存在的沙箱路径（`backend/skill/providers/host.py:188-197`），所以 `unified_skill_registry` 开关（`backend/core/config.py:200`）在注册表里没有效果。这是读 Dockerfile 和 Compose 得出的，没有对照已部署的挂载。它也是一个隐患：这个路径哪天在后端主机上解析得到，工作区写入的文件就会被当成主机可信的回退项读取。
  - 内核这边，12 个文件 34 行直接写着 `skill`，例如 `backend/agent/tools/resolution.py:194-233`、`backend/agent/tools/deferred.py:46-56`、`backend/agent/tools/exposure.py:42`、`backend/agent/hooks.py:727`、`840`、`backend/agent/context/compaction.py:1289`。内核按字符串名字取目录，并调用协议里没有声明的五个方法。
- DSH：`ctx.skills.registerProvider(create)` 返回一个撤销函数，`skill-filesystem` 是调用它的一个插件。内核里没有任何 Skill 标识，`tool-skill` 是一个注册了工具和两个 `agent/pre-step` 监听器的插件。
- 改法：
  1. `SkillCandidate` 增加 `trust`（主机或沙箱）和 `resource_base`，三处 ID 字符串判断改读字段。
  2. 主机文件读取和内联引用移进 `HostFilesystemSkillProvider.load`，渲染函数只格式化定义。`dev-browser` 的文案移进它自己的文件。
  3. 删除 `host-project`，或者重建成经沙箱读取、标为不可信的提供方。随后删除 `unified_skill_registry` 和 `backend/skill/precedence.py` 的旧模式。
  4. 在 `tool_catalog` 旁边增加一个提供方注册钩子。
  5. 内核里的字面量随[重构 12](#五工具定义与执行)改读工具声明。
- 规模与风险：约移动 250 行、删除 200 行。渲染出的文本是模型可见的，15 个内置 Skill 逐个比对修改前后的输出。
- 同步修正文档：[Skill 提供方生命周期](../SKILL_PROVIDER_LIFECYCLE.md)把 `dispose_skill_registry_for` 写成拆除路径，它实际没有生产调用方。文中还链接了已经改名为 `minimax-h3` 的 `comfyui-h3` 目录。

**顺手清理。** 没有生产调用方的代码约 330 行：`backend/skill/discovery.py` 整个文件，`backend/skill/skill_tool.py:268-278`、`311-408`、`1122-1166`、`1263-1278`，`backend/core/config.py:289` 的 `skill_listing_soft_chars`。`skill_listing_hard_chars` 大于 3,000 的取值不生效（`backend/skill/skill_tool.py:934`、`1241`）。`backend/skill/user_library.py` 有 1,714 行、管着六件事，等重构 8 动到归属判断时再拆。常驻目录现在是 2,633 字符，上限 3,000，每行约 180 字符，再加两个内置 Skill，按字母序排在末尾的几个就只剩名字、没有描述。

### 五、工具定义与执行

**缺陷 11 · `edit`、`multiedit`、`apply_patch` 会截断文件里的长行**（main 同样存在；复跑，用的是与 Action Server 输出格式一致的桩文件系统，没有在真实沙箱上跑）

- 触发与后果：工作区文件里有一行超过 2,000 字符，例如压缩过的脚本、HTML 里内联的 SVG 或 base64 图片、一行 JSON 数据。模型用 `edit` 改了另一行短内容，工具返回「Replaced 1 occurrence(s)」。磁盘上那行长内容变成前 2,000 个字符加 `... (truncated)`。探针里，一行 5,016 字符的内容在编辑别处之后变成 2,015 字符。超过 100,000 行的文件会丢掉尾部，不是合法 UTF-8 的字节变成 U+FFFD。`edit` 是固定模型的常驻编辑器，每个写代码的会话都在这条路径上。
- 原因：三个工具用 `files.read_file(offset=0, limit=100000)` 读文件，去掉行号前缀，改完后整个写回（`backend/tool/builtin/edit.py:377-382`、`398`，`backend/tool/builtin/multiedit.py:53-58`、`79`，`backend/tool/builtin/apply_patch.py:96-107`）。`/read_file` 是给模型看的展示投影，每行截到 2,000 字符，按 `errors="replace"` 解码（`container/action_server.py:842-884`，截断在 `:874-875`）。
- 改法分两步。
  1. 只改后端，不需要发容器镜像。三个工具在写回之前检查读到的内容，只要有被截断的行、行数达到上限，或者出现替换字符，就拒绝写入并返回明确的错误。这一步把静默损坏变成看得见的失败。
  2. 在执行空间的文件接口和 Action Server 增加精确读取，或者直接提供一个 `edit_text` 操作，三个工具改用它。不是合法 UTF-8 或超过大小上限的文件直接拒绝。约 150 行，涉及 `container/action_server.py`、`backend/sandbox/client.py`、`backend/agent/execution_space.py` 和三个工具，需要发一次容器镜像。新后端遇到旧镜像时退回第 1 步的行为。
- 不用现有的 `read_file_raw`（`backend/sandbox/client.py:928`）当精确读取：它经 `cat` 走命令输出，输出上限和解码不归文件接口管。
- DSH：编辑工具只调用一个文件系统操作 `ctx.fs.editText`（`packages/fs/tool-fs/src/edit.ts:135`）。

**缺陷 12 · `apply_patch` 的补丁块对不上时仍然报告成功**（main 同样存在；复跑）

- 触发与后果：模型发来的更新块里，`-` 行与文件内容不符（上下文过期）。`_apply_patch_hunks` 静默跳过删除，把 `+` 行插到当前偏移处，没有任何上下文匹配时就是文件开头。结果是「Updated <path>」和 `error: False`。
- 原因：`backend/tool/builtin/apply_patch.py:122-157`。头部判断写的是 `startswith("@@@")`（`:133`），而文档里的格式用 `@@`，真实的头部落进了上下文分支。
- 改法：换成补丁块对不上就失败的解析器。写入之前先对所有目标文件做预检（没读过、读后已变、二进制），任何一个不通过就一个文件都不写。
- 影响面小于缺陷 11：固定模型的首选编辑器是 `edit`（`backend/agent/tools/exposure.py:385-391`），`apply_patch` 只能经工具发现取得。
- DSH：`packages/fs/tool-fs/src/patch/preflight.ts:47-69`。

**缺陷 13 · 针对某个 MCP 工具的整工具 `ask` 规则从不询问**（main 同样存在；两个判断函数复跑，两者之间的传递读代码）

- 触发与后果：运营配置或 Agent 定义里有 `{permission: "mcp_github_create_issue", pattern: "*", action: "ask"}`。工具不弹确认就执行。`deny` 规则有效，`ask` 丢了。
- 原因：构建目录时 `_binding_rule_action` 得到 `ask`，但 `_filter_permitted_bindings` 只剔除 `deny`（`backend/mcp/mcp_tool.py:163-173`）。调用时的权限名是规范 ID `mcp:v2:<hash>`（`backend/agent/processor.py:1377`、`backend/agent/tools/permission.py:294`），规则匹配不上，由 `* * allow` 决定。
- 改法：调用时同时用规范 ID 和唯一的旧名字去匹配规则，重名的处理沿用目录已有的做法。

**缺陷 14 · MCP 的失败和超时被记成已完成，停止信号被吞掉**（main 同样存在；前半复跑，后半读代码）

- 触发与后果：MCP 服务器超时。工具卡片显示成功，发布了 `TOOL_COMPLETED`，统计工具错误的地方看不到它。另外，停止或丢失租约发生在 MCP 调用期间时，会变成一条「MCP tool error」结果，运行要到下一次围栏检查才结束。
- 原因：`_mcp_failure_result` 返回的元数据没有 `error` 键（`backend/mcp/mcp_tool.py:340-376`），`ToolDispatchOutcome.for_result` 据此给出 `completed`。同一个 `except Exception`（`:463`、`:841`）包住了第二次授权、沙箱调用和溢出写入，而 `RunRevoked` 和 `LeaseLostError` 都是 `Exception` 的子类。`bash`、`read`、`view_image`、`share_file` 都显式重新抛出它们，MCP 没有。
- 改法：失败结果带上 `error` 元数据，两处 `except` 先重新抛出停止信号。做完[重构 11](#五工具定义与执行)之后，这两处都不再由 MCP 自己处理。
- 同一机制的还有三处，都显示为已完成：`read` 的路径与 I/O 错误（`backend/tool/builtin/read.py:74-77`、`91`）、平台插件的非法输入（`backend/tool/platform_loader/discovery.py:364-368`）、MCP 的「没有沙箱」（`backend/mcp/mcp_tool.py:427-431`）。

**缺陷 15 · 可选参数为 null 的 MCP 直接调用被授权两次**（main 结构相同；执行器层面复跑）

- 触发与后果：模型发来 `{"title": "t", "body": null}`。`ask` 规则下，用户对同一次调用收到第二张确认卡，它出现在 `TOOL_RUNNING` 之后，600 秒的工具计时已经开始。`allow` 规则下只是多一条调用记录。
- 原因：钩子按原始参数授权并记住键（`backend/agent/hooks.py:288`）。执行器校验时丢掉值为 null 的可选项（`backend/mcp/catalogue.py:421-436`），比较键不一致，于是再调用一次 `ctx._authorize_tool`（`backend/mcp/mcp_tool.py:258-275`）。
- 改法：随重构 11 解决。先校验，再对校验后的参数授权一次。

**缺陷 16 · MCP 的溢出文件从不清理**（main 实质相同；未复核）

- 现象：结果很大的 MCP 调用每次写 `tool_<ULID>.json` 和一个 `.txt` 视图到 `/tmp/openbox-tool-output/<session>/`（`backend/mcp/mcp_tool.py:385-420`）。`_prune_overflow` 只删除匹配 `tool_<ULID>\.txt` 的名字（`backend/tool/framework/truncation.py:322`），只被 MCP 不使用的 `bound_tool_output` 调用，而且对应的开关默认关闭（`backend/core/config.py:205`）。`.json` 文件留到沙箱销毁。
- 改法：随重构 11 解决。MCP 只返回文本，截断和溢出写入由统一路径负责。

**较小的问题**（均未复核）

- `filetime._trackers` 是按会话 ID 存放的进程级字典，从不清空（`backend/tool/framework/filetime.py:32-44`，`remove_tracker` 没有调用方）。多个 worker 时，「文件已过期」的提醒取决于之前那次 `read` 落在哪个进程。
- `edit` 和 `write` 的描述告诉模型没有先读就会报错（`backend/tool/builtin/edit.py:448`、`backend/tool/builtin/write.py:100`）。代码从不拒绝，只在写完之后给一条提醒。
- 三个延迟包装器和两个 Light 包装器的 `tool.started` 记了两次（`backend/agent/hooks.py:467-469`、`backend/tool/framework/tool.py:426`）。

**重构 11 · 所有工具走同一条校验与输出路径**

- 现状：参数校验有四份实现（`backend/tool/framework/tool.py:419`、`backend/agent/hooks.py:316`、`backend/mcp/mcp_tool.py:433-442`、`backend/tool/platform_loader/discovery.py:372-383`），截断与溢出有两份（`backend/tool/framework/truncation.py:269-307`、`backend/mcp/mcp_tool.py:385-420`）。`bound_tool_output` 在工具侧只有一个调用方（`backend/tool/framework/tool.py:460`）。缺陷 14、15、16 都是 MCP 那份副本走样的结果。
- DSH：原生工具和 MCP 工具都是 `ToolDefinition`，由一个 `ToolExecutionPipeline` 执行（`packages/core/tools/src/pipeline.ts:191-430`，三段是准备、派发、完成）。输出留存是 `tools/post-execute` 上的一个监听器。
- 改法：把校验（含修复）和 `bound_tool_output` 从 `define_tool` 的闭包移到钩子的派发流程。所有工具在 `TOOL_RUNNING` 之前校验，嵌套调用已经是这样；所有工具在执行体之后限长。MCP 只提供参数模型、权限目标和返回文本的渲染函数，`_validated_execute` 和 `_render_mcp_result` 里的写文件逻辑删除。
- 规模与风险：约移动 300 行、删除 150 行。要留意轨迹里 `tool.started` 与校验的先后，以及直接调用 `tool.execute` 的测试。`make check-kernel` 的回放覆盖顺序。

**重构 12 · 工具自己声明契约，内核不按工具名分支**

- 现状：
  - `_extract_patterns` 和 `_canonical_permission_patterns` 按 11 个工具 ID 分支（`backend/agent/hooks.py:704-855`）。
  - `is_question` 列了 5 个 ID（`backend/agent/processor.py:1258-1260`）；还有 `tool_id == "computer"`（`backend/agent/hooks.py:293`）和 `{"batch", "browser_action"}`（`:366-369`）。
  - `PERSISTED_TOOL_METADATA_KEYS` 是内核里的一张产品键白名单（`backend/agent/tools/result_metadata.py:23-46`）。
  - 内核按产品名取目录有 7 处：`backend/agent/hooks.py:807`、`849`，`backend/agent/tools/deferred.py:48`，`backend/agent/tools/resolution.py:151`、`194`、`227`，`backend/agent/tools/exposure_signals.py:285`。字符串不会被导入检查看到。
  - 后果之一：新增一个带路径参数的工具时，它拿到的权限模式是 `["*"]`，不经过 `.env` 等敏感路径规则，也没有任何提示。
- DSH：`ToolDefinition` 逐工具携带这些信息（`packages/core/tools/src/contracts.ts:27-128`，包括超时、`isConcurrencySafe(args)`、输出结构和内容投影）。守卫是独立的、只能拒绝的对象。
- 改法：
  1. `ToolInfo` 增加可选字段 `permission_subjects(args)`、`interaction`、`persisted_metadata`、`needs_nested_runtime`，以及暴露类别、是否列入提示词、伴随工具。后三个供 Skill 的字面量使用。
  2. 按名字取目录改成按能力查询，例如「定义了 `discover` 的目录」。带作用域的目录用一个协议（`scope()`、`bind()`、`tool_ids`），Skill 和 MCP 的目录都实现它。
  3. 删除这些分支，顺带删掉只有一个工具在用的 `batch_serial_safe`。
  4. 提示词里「直接可用」的工具集合改为读取暴露计划给出的常驻原因，不再自己推一遍（`backend/agent/tools/prompt_visibility.py:111-114` 对比 `backend/agent/tools/exposure.py:429-440`）。
- 风险：权限主体与安全有关。现有的权限测试必须全绿，另加一条：带 `file_path` 参数却没有声明权限主体的工具注册失败。

**重构 13 · 暴露状态移出 `ToolContext`**

- 现状：`ToolContext` 有 53 个字段，其中 18 个只为 `capability_search` 和 `mcp_find_tool` 服务，嵌套调用时在 `backend/agent/hooks.py:664-683` 手工合并。`backend/tool/framework/tool.py:28-43` 还留着 7 个产品属性名到 `plugin_state` 键的映射，产品代码用属性名 78 次。
- DSH：本步的 `ResolvedToolSet` 是原生调用和嵌套调用共用的一个对象。
- 改法：一个 `ctx.exposure` 对象由 `StepCatalogue` 持有，装目录、发现 ID、计数器、揭示回调和原生计划，合并变成它的一个方法。产品改读自己的 `plugin_state` 键之后删除映射。无行为变化。同步更新[工具管线](../kernel-refactor/tool-pipeline.md)里的字段数。

**顺手清理。** 可以直接删除：`backend/tool/framework/invalid.py`，`doom_loop` 规则与 `is_doom_loop`（`backend/agent/tools/permission.py:339`），六个没人使用的别名，`todoread` 和 `todowrite` 规则（`backend/agent/agent.py:263-264`、`288-289`），只有测试在用的调度器（`backend/tool/framework/batch.py:179-296`）。平台加载器的去留见[待拍板](#待拍板)。

### 六、插件接口、分层与目录

这个领域没有复现出缺陷。下面四项是读代码时看到的疑点，每项还差一个检查，先写失败用例再决定修不修。

**缺陷 17 · 运行收尾把参与者抛出的 `KeyError` 当成「会话已删除」，其他异常则跳过租约收尾**（main 同样存在；未复核）

- 现象：`_close_run` 在 `try ... except LookupError: pass` 里调用 `finish_run`（`backend/agent/loop.py:2627-2648`），后者在自己的事务里执行每个 `RunParticipant.finished_locked`。`KeyError` 和 `IndexError` 都是 `LookupError`，任何参与者抛出一个就被吞掉，事务回滚，运行票据永远不结束。别的异常类型会跳过后面重置租约上下文并释放租约的那一段（`:2663-2702`），租约只能等过期。
- 改法：只捕获 `finish_run` 自己抛出的「会话不存在」，租约释放放进 `finally`。

**缺陷 18 · 通知在运行收尾的事务里失败，会把已完成的回合变成错误**（main 同样存在；未复核）

- 现象：`_finalize_run` 把 Inbox 结算为 `succeeded`（`backend/agent/loop.py:2423-2436`），随后 `finish_run`（`:2450`）调用通知插件。Light 制作会话会走到 `production_finished`（`backend/notifications/events.py:87-120`），里面有多次查询、解包和下标访问。任何一处抛错，`run_loop` 就把运行标成失败并发出「任务失败」，而这一轮的 Inbox 结果已经是成功。
- 改法：运行结束的通知改到提交之后发送，即[重构 15](#六插件接口分层与目录)的 `observe` 钩子。

**缺陷 19 · 预取上下文不遵守提供方声明的失败策略**（v2 新引入；未复核）

- 现象：`prefetch_context` 直接循环调用 `run.prefetch(turn)`，没有保护（`backend/agent/extensions/context.py:81-83`，调用点在 `backend/agent/loop.py:845-846`）。记忆在这里同步执行 `recall_ahead.recall_inputs`（`backend/memory/turn_context.py:111-132`），它抛错就让整轮失败。同一个提供方在 `gather_context` 里声明的是跳过或给出状态（`backend/agent/extensions/context.py:86-100`），`backend/agent/inbox.py:2108-2109` 对同样的预取是记录后跳过。
- 改法：预取套用与 `gather_context` 相同的失败策略。

**缺陷 20 · 两个脚本在没有安装注册表的情况下创建会话并执行付费工具**（v2 新引入；未复核，影响限于运维脚本）

- 现象：`backend/kernel_plugins.py:3-7` 写明，凡是运行 Agent 回合或模型调用的进程都要安装注册表，否则内核拒绝。`backend/scripts/light_samples.py:138` 创建会话，`:156-158` 和 `:188` 直接调用视频和图片的工具体，但没有安装注册表。`backend/scripts/gaode_flow_e2e.py` 同样创建会话。`require_installed` 只守六个入口，不含创建会话和直接调用工具体，于是这些脚本跑在空注册表上：没有会话创建参与者，没有交付记录。是否跳过了积分预留没有查。
- 改法：两个脚本安装注册表，`create_session` 加上 `require_installed`。

**重构 14 · 分层写成数据，检查所有方向**

- 现状：
  - 一个包属于哪一层，只写在一个测试里（`backend/tests/unit/test_kernel_import_direction.py` 的 `LAYERS`），而且这个测试只检查内核导入了什么。
  - 反方向没人看。非内核包导入内核模块共 578 条语句，其中只有 41 条（7%）经过 `agent.extensions`，88 条导入的是私有名字：`agent.driver._current_lease`（14 条，全部来自沙箱）、`agent.model.llm._get_provider_kwargs`（11 条，来自 Light、记忆、视频、语音）、`session.internal_parts._lock_fenced`、`question.runtime._after_commit` 等。
  - 基础层也在向上导入：`backend/db/base.py:141`、`299`、`663`，`backend/db/models/billing.py:8`，`backend/storage/storage.py:70-101`。
  - 35 对包互相依赖，最重的是 Light 与视频（112 条对 26 条）。函数内导入占生产导入的 65%，它们多数是为了躲开循环导入。
  - 名字本身有误导。`platforms/` 是产品，`tool/platform_loader/` 属于内核，「平台服务」又是一层。`tool/` 下面混着三层。`backend/core/model_tiers.py` 是放在基础层的视频产品逻辑。
- DSH：包之间只能通过 `ctx.<key>` 上声明的服务互访，私有文件跨包不可导入。`scripts/product-package-policy.ts` 和一组 `verify-*` 检查让越界的构建失败。依赖图是生成的（`docs/module-graph.zh.md`）。
- 改法：
  1. 层表从测试移到一个数据文件，由它生成一页分层与依赖说明，[内核架构](../architecture.md)链接过去。
  2. 现有测试增加反方向的棘轮。非内核包导入「公开列表」以外的内核模块，以及任何下划线开头的私有导入，全部进基线，只减不增。公开列表从用得最多的开始：`agent.extensions`、`tool.framework.tool`、`tool.framework.registry`、`session.session` 的读取与创建、`question.runtime` 的具名函数、`agent.inbox` 的受理函数、`agent.effect_ledger` 的公开函数。
  3. 四个最常用的私有名字转成公开接口：`current_lease`、`provider_kwargs`、`lock_fenced`、`after_commit`。约 40 个调用点，旧名字保留一个版本，因为测试在 patch 它。
  4. 基础层加入检查，8 条向上导入进基线或修掉。
  5. 在层表里写明 Light 与视频是一个产品，或者选定一个依赖方向。
- 规模：第 1、2、4 步约 150 行测试加两个基线文件，无行为变化，半天到一天。把基线烧到零是长尾，不需要排期。
- 目录的目标形状记在这里，供以后逐包迁移时对照，本稿不做：`kernel/`（agent、session、question、permission、command、snapshot，`tool/` 的 framework 与 platform_loader）、`runtime/`（sandbox、skill、mcp、lsp、tool/builtin）、`platform/`（memory、trajectory、billing、cron、auth、notifications、project、assets 等）、`products/`（light、assistant、video、voice、image、platforms、publish、trends、autopilot、store）、`foundation/`（core、db、cache、bus、blob、storage、models）。

**重构 15 · 接口表如实计数，同类接口合并成少数通用钩子**

- 现状：
  - `backend/agent/extensions/contracts.py`（1,369 行）定义了 46 个协议、161 个方法。登记在册的 35 个接口里，约 21 个只有一个包实现，`ToolFinisher` 没有实现者，`QuestionInteraction` 有 18 个方法、助理实现了其中 15 个。
  - 它们是旧调用点的镜像。文件自己写着，每个钩子都在内核原来调用产品的位置执行，同一个事务、同一把锁之后（`:413-414`）。名字是通用的，形状是照着一个产品长的。
  - 另有约 30 个成员是内核用 `getattr` 从插件对象上读的（`backend/agent/tools/catalogue_sources.py:34-63`、`backend/agent/tools/resolution.py:151-228`、`backend/agent/hooks.py:696-852`）。它们不在登记表里，156 的上限没有把它们算进去。
  - 各分发点的异常策略不一样，而且只写在代码里：有的失败后放行并记录，有的失败即关闭，有的向上传播并回滚调用方。
- DSH：主循环只分发四个带类型的事件（`packages/core/agent-loop/src/agent.ts:300` 的 `agent/pre-step`、`:392` 的 `agent/turn-stopping`、`:539` 的 `agent/request-error`、`:621` 的 `agent/request`），工具有 `tools/pre-execute`、`tools/execute`、`tools/post-execute`，提示词有 `system-prompt/assemble`。每个事件声明自己的分发方式，顺序和失败策略按事件定一次。二十来个事件名覆盖整个核心。
- 改法，按成本从低到高：
  1. 让登记表说实话，1 到 2 天，无行为变化。把 `getattr` 读的成员补进 `_INTERFACES`，上限从 156 调到实测值，之后只减不增。删除 `ToolFinisher`。每个分发点加一个 `failure=` 参数，由它生成[插件契约](../kernel-refactor/plugin-interfaces.md)里的失败策略表。`add_prompt_section` 和 `add_recovery_hook` 补上重名检查（`backend/agent/extensions/registry.py:146`、`156`）。必需插件的 `startup` 失败不能只记日志（`:419-427`）。「必需」改由注册时的标记推导，取代 `verify()` 里手写的 75 条。
  2. 合并工具阶段，中。`ToolGuard`、`ToolAdmission`、`ToolWrapper`、`ToolFinisher`、`ToolRestriction` 和 `HoldCheck` 的工具点合成有序的 `tool.before / around / after`。这五个接口都不在内核事务里执行。
  3. 合并记忆上下文，中。`ContextProvider`、`ContextRun`、`ContextIsolation`、`TransientOutput`、`HistoryProjection` 合成一个上下文来源契约。实现者只有记忆和 Skill 的投影。
  4. 其余可以合并的：`step.pre`（`AgentChoice`、`HoldCheck` 的步骤点、`ToolPack.admit`）、`request` 与 `request.error`（`OutcomeClassifier`、`CallWrapper` 的模型部分）、`turn.stopping`（`FollowThrough`）、`observe`（记录、计时，以及提问、审批、运行参与者里只做通知的那一半，改到提交之后触发）。
  5. 拆分交互接口，大，风险高，涉及 `backend/question/runtime.py` 的事务。等第二个产品需要卡片归属时再做。在此之前在插件契约里记一笔：这两个接口按决定保持为助理的镜像。
- 保留专用契约的：Inbox 的带类型事件和 `SettlementParticipant`、`RunParticipant`、`ModelMeter` 与 `FileDelivery`、带准入回执的 `TurnBudget`（[ADR 0001](../decisions/0001-budget-admission-receipt.md)）、`EffectAdapter`（原 `EffectReconciler`，#337 改名）、`ExecutionSpace`、`SessionKindPolicy`。它们在内核事务里执行、有锁顺序，或者涉及扣费。

**重构 16 · 产品的后台服务由各自的插件启动和停止**

- 现状：17 个插件里只有 3 个实现了生命周期钩子（轨迹、记忆清理、记忆）。其余产品的后台工作由 `backend/main.py` 的 lifespan 手工启动，约 10 项：定时任务、视频任务恢复、桌面激活、助理预热、素材描述、推送、Inbox 清理、计费定价规则等，配着一张保留名字表（`backend/main.py:84-87`）和 22 处函数内导入。从 `backend/kernel_plugins.py` 去掉一个插件，并不会停掉它的后台工作。所有插件对所有会话生效，适用性在插件内部判断：`backend/notifications/events.py:63-67` 先按会话类型过滤，再为其余每个会话的结束查一次 `AssistantTask`；`backend/assistant/plugin.py:228`、`300` 的挂起检查和释放回调在每个会话上都执行。
- DSH：产品由配置组合。插件的注册是带撤销函数的副作用，按 Agent 限定作用域，没加载某个插件的 Agent 不会调用到它。
- 改法：各产品的启动和停止从 `backend/main.py` 移进对应插件的 `startup`、`start_background`、`stop_background`，顺序由注册顺序保证，`backend/main.py` 只剩注册表调用和数据库、总线的初始化。约移动 250 行，风险在启动顺序：定时任务先于恢复，恢复先于 Inbox 唤醒。注册时可以声明适用的会话类型，由分发器过滤。DSH 那种按会话的注册表现在不值得做，一个部署只有一套产品。

**重构 17 · 清掉内核里剩余的产品分支**

- 现状：142 个内核文件里有 37 个出现产品词，共 500 处。最多的是 `backend/session/session.py` 84 处（读写会话行上的 8 个产品列）、`backend/agent/loop.py` 78 处、`backend/agent/inbox.py` 60 处（`video_model`、`video_resolution`、`voice_asset_id` 穿过受理函数，`:223-552`）、`backend/agent/agent.py` 42 处（`:174-210` 写死了产品工具 ID）。
- 改法，按收益排序。前三项各几十行，各减一条导入基线。
  1. `backend/agent/loop.py:601-625` 的桌面分配等待移到执行空间后面，见[重构 20](#七模型与执行空间)。
  2. `backend/agent/loop.py:2377` 的定时结果刷新，改由定时任务注册的运行参与者或 `turn.stopping` 钩子执行。
  3. `"assistant_isolated"` 的四处字符串比较（`backend/agent/loop.py:1451`，`backend/agent/plan_part.py:77`、`103`、`135`）改问 `ContextIsolation` 或 `SessionKindPolicy`。
  4. `backend/agent/inbox.py` 把三个产品字段改成一个不透明的选项映射，由注册的处理器校验。已入库的 Inbox 行保持原列，只改函数签名。中等，风险在上一个版本写入的排队行。
  5. `backend/agent/agent.py` 改由目录声明哪些工具只在 build 下可用，内核不再列工具名。
- 不动：会话行上的 8 个产品列。搬它们是一次没有行为收益的迁移。

**重构 18 · 清理兼容层和默认关闭的开关**

每一项写明删除条件。条件满足的进第 3 批，其余的先去确认条件。

| 项目 | 规模 | 还在用它的 | 删除条件 | 现在满足吗 |
|---|---|---|---|---|
| 模块级的副作用对账器（`backend/agent/effect_ledger.py:218-237`） | 20 行 | 两个测试 | 测试改经注册表注册 | 满足 |
| 结算参与者的第二个注册入口（`backend/agent/extensions/registry.py:247-263`） | 一个适配器 | 没有 | 无 | 满足 |
| `ToolFinisher` | 一个接口 | 没有实现者 | 无 | 满足 |
| `backend/agent/task_handoff.py` 及其恢复调用、模型和测试 | 899 行，另有 1,032 行测试 | 每次恢复扫描和尾部修复都在调用。11-29 之后不再产生交接行 | gw2 上非终态的 `task_handoffs` 行数为 0 | 待查 |
| `backend/question/legacy.py`（每次启动执行，`backend/main.py:233`） | 61 行 | 关闭早于持久提问的旧卡片 | 每个部署都在持久提问运行时上启动过一次 | 待确认 |
| `backend/session/abort.py:294-326` 的旧分支 | 约 30 行 | 租约行出现之前创建的内存运行 | 同上 | 待确认 |
| `session_surface_events` 表与 `backend/session/surface_log.py` | 一张表 | 仍是重试模型的唯一存储（`backend/session/session.py:2031-2035`） | 把这一个字段移进 `surface.messages_removed` 事件 | 要先改 |
| 模块别名：`backend/agent/__init__.py` 37 个、`backend/session/__init__.py` 1 个、`backend/tool/legacy_modules.py` 67 个 | 105 个 | 生产代码 0 条导入。测试有 925 条导入和 136 个 patch 字符串。8 个完全没人用 | [ADR 0002](../decisions/0002-kernel-module-compatibility.md)：确认插件调用方已经迁移 | `agent.*` 的 37 个在测试改完后可删。`tool.*` 的取决于[待拍板](#待拍板)第 5 项 |
| `AgentTuningConfig` 的 13 个开关（`backend/core/config.py:139-246`） | 13 个布尔值，全部默认关闭 | 两条路径都活着，回放只覆盖一条 | 开关在整个部署上开启 | 都不满足。逐个决定：评测后开启并删旧路径，或者删掉新路径 |
| 仍在解析的 5 个已退役开关名（`backend/core/config.py:224-225`） | 5 个名字 | 旧配置文件和环境变量 | 部署配置里不再出现 | 查 gw2 配置后删 |

### 七、模型与执行空间

固定模型的输出上限 32,000 和合作方会话的推理档位是 v2 落后 main 造成的，记在[第一节](#一对齐-main)，这里不重复编号。

**缺陷 21 · 托管缓存开启时，回退会删除从未进入快照的大文件**（main 同样存在；读代码，分领域在本地 Git 仓库上跑通了三条恢复命令）

- 触发与后果：`OPENBOX_MANAGED_CACHE` 开启。项目里有一个用户上周上传的 5 MB 的 `.csv`、`.pdf`、`.xlsx`、`.sqlite` 或 `.psd`。用户回退一条消息（`backend/api/sessions.py:1226`），这个文件被删除。为「撤销回退」拍的快照同样是有界的，所以撤销也找不回来。
- 原因：有界模式的快照脚本跳过所有超过 2 MiB 的文件（`backend/snapshot/storage.py:39`）。恢复时依次执行 `read-tree`、`checkout-index -a -f` 和 `clean -fd`（`backend/snapshot/snapshot.py:203-218`），`clean -fd` 删除未跟踪且未被忽略的文件。被跳过的大文件正是未跟踪的，除非它的扩展名在 `EXCLUDE` 里（`:32-41`）。所以探针里 3 MiB 的 `.png` 留下了，3 MiB 的 `.csv` 被删。开关关闭时 `add -A` 跟踪全部文件，不会发生。
- 改法：有界模式下，在 `clean` 之前把被跳过的路径写进快照仓库的排除列表。或者把 `clean` 限制在较新那个快照树新增的路径上。
- 未查：gw2 是否设置了这个开关，见[待拍板](#待拍板)。

**缺陷 22 · 流正常结束但没有结束标记时直接报错，同样输出的断连却会重放**（main 同样存在；未复核，分领域在单元层面复现）

- 触发与后果：网关或代理在输出了部分文本之后优雅地关闭 SSE 流，例如空闲超时或滚动重启。用户看到「模型回复传输中断…请重试」并丢掉这一轮。[内核架构](../architecture.md)写的是可以安全重放的流最多重放两次，`classify_model_error` 也已经把这种情况标成 `interrupted`。
- 原因：`incomplete_reply(None)` 抛出 `RuntimeError(TRANSPORT_INTERRUPTED)`（`backend/agent/model/adapter.py:329-333`）。`is_retryable`（`backend/agent/model/retry.py:126-159`）对它返回 `None`，`provider_events`（`backend/agent/model/provider_retry.py:127-128`）因此不抛 `InterruptedStream`。
- 改法：最小的修复是让 `interrupted` 可重放。完整的做法见[重构 21](#七模型与执行空间)，重试判断改读适配器给出的失败码。

**缺陷 23 · 沙箱客户端按工作区缓存，却带着第一个使用者的用户范围**（main 同样存在；未复核）

- 现象：`backend/sandbox/manager.py:211-212` 用会话所属的工作区做键，`:259-265` 只在没有缓存时才用 `user_scope_for(user_id)` 建客户端，`:274` 把它存回工作区键下。同一工作区的成员 A、B 在同一个后端进程上各跑一个会话时，B 复用 A 的客户端。`backend/skill/providers/sandbox.py:75-83` 比对范围后抛 `SkillScopeMismatch`，`backend/sandbox/resource_operation.py:100-105` 对 B 的桌面操作返回不可用，B 的每个请求都带着 A 的范围头。
- 改法：缓存键加上用户范围，或者范围随请求传入而不是固定在客户端上。先写一个两个成员共用工作区的失败用例。
- 未查：Skill 目录在这个异常下怎样降级，服务端是否读取范围头。

**缺陷 24 · 被取消的非流式命令继续在沙箱里运行**（main 同样存在；未复核）

- 现象：`ProcessRunner.execute` 没有取消。`/execute`（`container/action_server.py:707-760`）等待 `process.communicate()`，只在自己的超时到了才杀进程，对被取消的请求没有处理。`video_analyze` 的 ffmpeg（超时 300 秒）或 `computer` 批处理（120 秒）执行中按停止，本地等待被取消，工具结果显示已取消，远端命令继续跑到超时，可能在用户发出下一条消息之后还在写文件。`kill_command`（`backend/sandbox/client.py:935-942`）捕获所有异常，包括请求钩子抛出的 `RunRevoked`，所以撤销之后杀进程的请求发不出去。`bash` 走流式接口，不受影响。
- 改法：`/execute` 在请求断开时杀掉进程组，与 `/execute_stream` 的清理一致，需要发容器镜像。`kill_command` 改用不经过运行围栏的通道发送。

**缺陷 25 · bash 的空闲判断可能对每个安静的命令都回答「杀掉」**（main 同样存在；未复核，只是怀疑）

- 现象：`backend/tool/builtin/bash.py:210-250` 在固定的推理模型上调用 `metered_completion`，`max_tokens=10`，不设推理档位。对 `None` 内容调用 `.strip()` 会抛错，而任何异常和无法识别的回答都返回 `"kill"`。旁边的标题调用（`backend/agent/session_title.py:76-88`）传了推理档位，不限 token，看起来这个判断没有随推理模型更新。安静 60 秒的 `pip install -q` 或构建可能被杀。
- 核实方法：经网关发一次真实的判断调用，看 10 个输出 token 是否留下可见文本。

**重构 19 · 模型能力集中成一份档案，适配器按档案选择**

- 现状：
  - `backend/agent/model/capabilities.py`（510 行）里约有 73 个模型名字面量和 49 个按名字的分支。另有六处各自再按名字判断一次：`backend/agent/vision.py:25`、`backend/agent/prompts/system.py:1205-1215`、`backend/agent/tools/exposure.py:389`、`backend/agent/model/image_tokens.py:33-38`、`backend/agent/model/stream_deadline.py:30`、`backend/agent/model/resolve.py:36`。
  - 唯一声明数字的地方（`backend/core/config.py:681-686`）不被请求路径采用。`_get_max_output_tokens` 取内置启发值与配置值的较小者，输出上限 32,000 就是这么来的。
  - 没有声明的模型会静默得到：通道 `litellm`、窗口 200,000、输出 32,000、没有推理控制、默认支持视觉。
  - 适配器协议已经存在（`backend/agent/model/adapter.py:131-150`），但选择靠 `"gpt-5" in model_id`（`backend/agent/model/llm.py:948`、`backend/agent/model/capabilities.py:237`）。固定的 `openai/gpt-6.2-sol` 因此走的是 Chat Completions。
  - 工具方言在七处按名字重新推导。`metered_completion` 和五个产品文件直接调用 `litellm.acompletion`，拿不到按能力推导的参数、截止时间和重试。
- DSH：适配器负责回答。`resolveModelInfo()` 返回窗口和推理档位，核心代码不看模型名。`registerAdapter(providers[], adapter)` 按提供方路由。
- 改法：每个模型 ID 一个冻结的 `ModelProfile`，加载配置时由 `ModelConfig` 和档位元组生成，字段有 `channel`、`context_limit`、`max_output`、推理（档位、默认值、线上映射）、`vision`、`cache_mode`、`tool_dialect`、`prompt_family`、`prefers_patch`、`slow`、`image_token_rule`。按名字的启发式改成 `seed_profile(model_id)`，只补档案没写的字段，每个模型记一次日志。声明的字段永远优先。七个调用点改读 `profile.<字段>`。之后增加 `registry.add_model_adapter(channel, adapter)`，`stream_llm` 按 `profile.channel` 查找适配器；一个 `complete()` 辅助函数消费 `stream_llm`，取代 `metered_completion`。
- 规模与风险：新模块约 150 行，`backend/agent/model/capabilities.py` 减少约 300 行。风险在请求体漂移，以及提示词族变化带来的缓存前缀变化。用已部署模型 ID 的请求快照测试和回放钉住。

**重构 20 · 执行空间由提供方打开，内核不再导入沙箱**

- 现状：
  - `backend/agent/execution_space.py` 定义了 `FileSystem`（9 个方法）和 `ProcessRunner`（3 个方法），而 `SandboxClient` 有 53 个公开方法。注册的执行空间直接返回客户端本身（`backend/sandbox/plugin.py:30-40`），拿到它的人可以调用另外 41 个方法。
  - `sandbox/` 和测试之外，`ctx.sandbox` 有 75 处引用，分布在 25 个文件；`ctx.files` 与 `ctx.processes` 合计 25 处。检查（`backend/tests/unit/test_kernel_execution_space.py`）是按语法匹配的，看不到别名和接收客户端的辅助函数。
  - 内核仍然导入 `sandbox.*` 21 次，占导入基线 23 条里的 21 条：打开沙箱（`backend/agent/loop.py:596`）、三种拒绝异常（`:598-602`）、计划文件准备（`:1455`）、托管缓存（`:2439`、`:2840`）、附件投递（`backend/agent/inbox.py:1967`）、会话删除时释放（`backend/session/session.py:638`）、快照（`backend/snapshot/snapshot.py:124`、`184`、`241`、`326`）。
  - 无影的具体知识也在内核里：`backend/agent/loop.py:611-621`、`2817`，`backend/agent/inbox.py:1455-1523`。要加第二种沙箱，至少得改 6 个内核文件。
- DSH：每种能力一份服务契约，后端可以替换，策略是独立的插件。`ctx.fs` 有 `fs-local` 和 `fs-sandbox`，`ctx.shell` 有 `bash-local` 和 `bash-sandbox`，同一时刻只挂一个执行器，重复注册在加载时失败。工具只看到契约。
- 改法，按收益排序：
  1. 注册表上增加 `ExecutionSpaceProvider`：`open(session_id, user_id)` 返回执行空间，`release(session_id)` 释放，`refusal(exc)` 返回带类型的拒绝。内核对沙箱的导入从 21 条降到 5 条左右。
  2. 接口增加一个传输方法，承接 `deliver_asset_ids`。
  3. 计划文件准备和托管缓存挂到已有的钩子上：提示词段落、收尾钩子。
  4. `files()` 和 `processes()` 返回只暴露 9 个和 3 个方法的窄适配对象，让类型本身成为守卫。12 处 `ctx.sandbox.execute` 改成 `ctx.processes.execute`，缩短检查里的 `_LEGACY` 名单。
- 规模与风险：前三步量大但机械，第 4 步小。拒绝文案和围栏行为必须保持不变，由回放和两种开关组合的 `make check-kernel` 覆盖。

**重构 21 · 重试策略写在一处，按失败码判断**

- 现状：执行重试的只有一个循环，传输层的重试是零，这是对的。问题在策略。参数分散在四个文件：`backend/agent/loop.py:169` 的 `MAX_LLM_RETRIES`，`backend/agent/model/provider_retry.py:20`、`37`，`backend/agent/model/retry.py:12-18`。是否重试靠异常类型、状态码和对英文报错的正则（`backend/agent/model/retry.py:106-123`）。适配器已经产出失败码，重试判断没有用它，缺陷 22 由此而来。`backend/agent/model/responses.py:758-788` 在一次尝试内部发出第二个 HTTP 请求（原生工具搜索降级），不计入循环的预算。七个 `stream_llm` 调用方完全没有重试：建议、定时执行、素材视觉和 Light 的四个调用。
- DSH：一次适配器调用就是一次供应商尝试。一个重试插件监听 `agent/request-error`，读稳定的失败码和按提供方的策略，等待之前先写一条持久事件。
- 改法：一个 `RetryPolicy` 数据类（次数、重放数、窗口、间隔）传入 `run_provider_attempts`。`is_retryable` 接收适配器的失败码，正则移进适配器。`interrupted` 可重放。给那七个调用方一个小的 `stream_with_policy()`。删除没人用的 `MAX_RETRIES`。小到中，风险低。排在重构 19 之后。

### 八、会话、恢复与子 Agent

**缺陷 26 · 消除一个旧的失败回合之后，会话再也读不出来**（main 同样存在；持久层复跑，真实会话里的发生频率没有测）

- 触发与后果：第 N 轮失败，用户接着往下聊。之后的一次压缩把第 N 轮留在保留尾部的开头，提交的替换记录里 `tail_start_id` 是第 N 轮的用户消息。第 N 轮的错误卡片仍然显示着「消除」按钮（`frontend-v2/src/features/chat/components/meta/InlineErrorCard.tsx:92-104`），用户点了它。此后每次投影都抛 `AgentEventProjectionError("compaction replacement tail is invalid")`。运行循环和 API 层都不捕获它，之后的每次发送都失败，会话也无法再次压缩。
- 原因：`delete_failed_turn`（`backend/session/session.py:2054`、`2103-2115`）删除失败的回复和它的用户消息，不看替换记录。`backend/session/agent_event_log.py:1881-1894` 校验尾部起点时找不到它。
- 改法：`_apply_replacement_projection` 在尾部起点已被移除时，从旧起点到边界之间第一条存活的消息开始。或者在 `surface.messages_removed` 事件里记下新的尾部起点。修复后要能读出已经损坏的会话。探针作为测试入库。
- 频率：保留尾部默认是模型窗口的 16%（`backend/core/config.py:41`），需要那次失败正好落在边界上。

**缺陷 27 · 对压缩摘要执行「重新生成」之后，会话同样读不出来**（main 同样存在；持久层复跑）

- 触发与后果：`POST /session/{id}/regenerate/{message_id}`（`backend/api/sessions.py:938-1008`）把任何属于用户的消息 ID 交给 `delete_messages_from`（`backend/session/session.py:1906`）。传入一条已提交的摘要消息的 ID 时，摘要被删，它的边界用户消息留下，`model_surface()` 抛「partial compaction replacement Surface」（`backend/session/agent_event_log.py:1579-1582`）。再发一条新消息也不恢复，第二次压缩无法冻结。
- 触达面：Web 和移动端正常只发送非压缩消息的 ID，所以需要直接调用 API，或者客户端在边界和摘要之间翻页。概率低于缺陷 26，损害相同。
- 相关：同一个函数把最新的 `role == "user"` 行选作运行的触发消息（`backend/session/session.py:2022-2046`）。压缩之后的任何一次重新生成，都会把压缩边界绑成触发消息，而主循环自己的选择排除了 `agent == "compaction"`（`backend/agent/loop.py:468-469`）。对回合计数的影响没有追。
- 改法：目标是摘要时，把删除范围扩到它的边界，或者返回 409。选择存活的触发消息时排除 `agent == "compaction"`。

**缺陷 28 · 「始终允许」按用户全局保存，覆盖所有会话、项目和执行空间**（main 同样存在；读代码。算不算缺陷需要拍板）

- 现象：`backend/agent/tools/permission.py:219` 把 `always_patterns` 设为 `["*"]`，`_record_always_grant`（`backend/permission/permission.py:245-261`）在用户名下持久化 `Rule(permission=<工具>, pattern="*", action="allow")`。`PermissionRule.project_id` 字段存在，但从不写入。用户在一个本地沙箱项目里对 `bash` 点过一次「始终」，之后另一个项目、云桌面上的会话或子 Agent 执行任何 `bash` 命令都不再询问。对一次 `.env` 读取点「始终」，等于回答了之后所有敏感路径的 `read` 询问，包括 `.ssh` 和 `credentials`。受信任的或继承的 `deny` 仍然优先，所以它越不过策略，代码注释也把它称为用户偏好。但批准的范围远大于用户看到的那张卡片。
- 改法（如果决定收窄）：规则带上项目 ID 和执行空间类型，并按它们匹配。敏感路径的询问只记住具体模式，不记 `*`。
- 未查：确认卡片上对范围是怎么说的。

**缺陷 29 · 「撤销回退」依赖进程内的字典**（main 同样存在；读代码）

- 现象：`backend/session/revert.py:14` 用 `_revert_snapshots: dict[str, str]` 保存回退前的树 ID，`:110` 写入，`:135` 读取。后端重启或发布之后，或者撤销请求落到另一个进程，`unrevert` 返回 False，日志是「No revert to undo」，尽管那棵树还在快照仓库里。回退接口（`backend/api/sessions.py:1225-1249`）也不检查是否有运行在进行。
- 改法：把回退前的快照 ID 存到会话行上。

**缺陷 30 · 子 Agent 只限深度，不限数量**（读代码，只核对了深度检查和并发检查的调用点）

- 现象：派生子 Agent 时只检查深度（`backend/agent/subagent_runtime.py:257-274`，`MAX_SUBAGENT_DEPTH = 3` 在 `:39`）。每个父级、每棵根树、每个用户都没有子级数量的上限。`check_concurrent_agents` 只用在 HTTP 的发送和重新生成两个入口（`backend/api/sessions.py:293`、`973`）。一个模型步里并行发出 N 个 `task` 调用，三层下来最多 N³ 个子会话，每个都计费。
- DSH：按树记录 `SubagentCapacity { running, limit }`。
- 改法：`accept_spawn` 里按 `root_session_id` 统计活跃的描述符（父行此时已经加锁），超过配置上限就以明确的工具错误拒绝。半天。

**较小的问题**（均未复核）

- 提问等待期间做的用户分叉，子会话里可能留着一个无法回答的提问。`close_open_parts_locked`（`backend/session/agent_event_log.py:2412-2483`）只关闭 `pending` 和 `running` 的片段，不关 `waiting_input`。模型侧的投影是安全的。没有查子会话界面上这张卡片的表现。
- 副作用恢复扫描每次取最旧的 32 行（`backend/agent/effect_ledger.py:1786-1812`），对来源运行还活着的行直接返回、不改动它（`:1517-1520`）。32 行这样的记录会一直占住扫描的头部，直到它们的运行结束。
- 文档承诺结果未知时进入人工核对（[媒体](../media.md)、[内核架构](../architecture.md)），但没有任何 API、脚本或管理页面读取 `manual_review` 行。补一个管理端列表，或者在[部署手册](../DEPLOY.md)里给出查询语句。

**重构 22 · 会话记录只有一个写入口**

- 现状：`backend/session/agent_event_log.py` 的模块说明写着消息行和片段行是「可重建的读模型」，但生产里它们不是从事件生成的。14 个生产文件里有 47 个调用点先手写消息行或片段行，再手动追加事件。每一处各自拼四样东西：ORM 行、事件、轨迹事实、提交后的总线发布。`backend/session/event_range.py:744-746` 的注释承认，它得手工复现 `save_part` 会记录的内容。唯一的一致性检查（`verify_agent_event_parity`，`backend/session/agent_event_log.py:3363`）和唯一的重建函数（`:3211`）都没有生产调用方。界面读行，模型读日志，写漏一半就会出现用户看得到而模型看不到的记录，或者相反，没有任何东西能发现。缺陷 26、27 都是按行删除时不知道日志层的不变量。
- DSH：只有一份只追加的日志，消息由它推导，没有第二份存储要对齐。OpenBox 需要分页的 SQL 读取，行要保留，要改的是由谁来写。
- 改法：新增一个模块（例如 `backend/session/transcript_writer.py`），接口是 `append(db, session_row, event)`。它追加事件，执行与 `EventFold` 相同的一步折叠，按折叠的差量插入、更新或删除受影响的行，再记轨迹事实并安排发布。先迁 `backend/session/session.py` 的写入，再迁另外 13 个文件。删除也走这个接口，替换记录的不变量在知道日志的地方检查。写入方迁完之后，在生产里抽样运行一致性检查。
- 规模与风险：大，2 到 3 周，逐文件迁移。每一次会话记录的写入都经过它，所以每一步都要过现有回放和 `make check-kernel`。

**重构 23 · 拆分事件日志模块，折叠只写一遍**

- 现状：`backend/session/agent_event_log.py` 有 3,430 行、78 个顶层定义，管着七件事。私有状态的折叠写了三遍（`:1433-1478`、`:1909-2000`、`:3228-3285`），回合归属也推导了三遍（`:1480-1701`、`:2003-2194`，以及 `backend/session/event_range.py:191-348`）。`_repair_projected_tail_locked` 有 427 行（`backend/session/agent_event_log.py:2511`），把分类和写入混在一起，还带着助理专用的逻辑。`load_canonical_model_surface`（`backend/session/agent_event_log.py:2940`）名义上是读取，却会拿写围栏，并可能追加修复事件。约 410 行只有测试在用。
- DSH：修复逻辑是 211 行，`openTurnClosers(events, cause)` 是纯函数，返回用来关闭未结束回合的事件。整个核心会话包是 3,771 行、五个文件。
- 改法：拆成 `event_append.py`、`event_fold.py`、`fold_cache.py`、`tail_repair.py`、`request_checkpoint.py`，重建、一致性和诊断移到测试或工具脚本。修复分两步：`plan_tail_repair(fold)` 是纯函数，不需要数据库就能测；执行部分走重构 22 的写入口。`project_private_event_state` 和重建函数改为调用 `EventFold`，`event_range` 使用折叠给出的回合索引。
- 规模与风险：约一周，多数是机械移动。现有的对照测试（`backend/tests/unit/event_fold_oracle.py`）钉住行为。

**重构 24 · 存储格式要能演进，产品自己登记事件类型**

- 现状：三个格式版本号都是 1。折叠遇到版本不是 1 的载荷就抛错（`backend/session/agent_event_log.py:1288`），遇到不在列表里的事件类型也抛错（`:1431`）。非对话类型的列表（`:1091-1145`）是写死在内核里的集合，其中约 38 个是 `assistant.*`。没有迁移模块，没有读取时升级，也没有「可以跳过」的标记。
- 后果有三个。新增一个产品事件要改内核。回滚有风险：新版本一旦写入旧版本不认识的类型，回滚之后凡是含这种事件的会话都无法为模型加载，和缺陷 26 一样是永久失败。第一次升版本没有路径可走。
- DSH：已知事件类型是生成的列表。插件写的事件带一个持久化的 `ignorable` 标记，旧的或组合不同的读取方可以跳过它。格式版本每一步相邻的升级是一个独立的包。
- 改法：
  1. 产品在启动时通过注册表登记自己的证据类事件类型，内核只保留自己的。
  2. 追加证据类事件时在载荷里写 `ignorable: true`。折叠跳过带这个标记的未知类型，不带标记的未知类型照旧失败。
  3. 在第一次需要升版本之前写下规则：读取方接受 N 和 N−1，每一步有一个升级函数。
- 规模与风险：2 到 4 天，风险低。它要排在任何新增事件类型的改动之前，包括重构 6。

**重构 25 · 副作用账本和提问模块里的产品名移出内核**

- 现状：`backend/agent/effect_ledger.py:662`、`1001` 和 `backend/session/agent_event_log.py:3182` 导入 `assistant.resource_control`，都在导入基线里。`backend/agent/effect_ledger.py:1399-1401` 列着所有者可以确认的适配器名。`backend/question/question.py:30-55` 列了 13 个产品工具，而登记它们的接口就在下面几行。`backend/question/skip_gate.py` 写死了花钱的工具。权限请求放在进程内加 Redis，300 秒过期，提问却是持久的；助理通过导入内核的私有名字搭了自己的持久审批（`backend/assistant/permission_requests.py:261`）。
- DSH：审批是意图为 `approval` 的持久提问卡片，重启后的行为和提问一致。
- 改法：账本适配器在注册时提供 `validate_locked`、`owner_acknowledgeable` 和对账器，账本不再导入产品模块，3 到 4 天。13 个工具和跳过规则移到各产品的 `ContinuationHandler.tools` 或注册的门，1 天。持久审批作为一张提问卡片建模，约一周，放在最后一批，与重构 1 的第二步一起设计。
- 持久审批的设计：[权限审批改成持久的提问卡片](durable-approvals.md)（基于 `v2@67c07576`；其中核对了 DSH 的审批在重启后并不续跑）。D1 经 #366 合入 v2，D2 在发布后。
- 不迁移：视频和发布继续用自己的任务表，不进账本。它们有供应商的任务 ID 可以轮询。这一点在[媒体](../media.md)里写明。

### 待拍板

| 序号 | 问题 | 影响的条目 | 由谁或凭什么决定 |
|---|---|---|---|
| 1 | 是否在 v2 上记录一次 `git merge -s ours 8f22ffc2` | 第一节 | 负责人。前提是上一轮适配的验收已经完成。不接受就继续手工移植，每次重新比对全部差异 |
| 2 | 合作方会话的推理档位合同在 v2 是否保留 | 第一节 | 产品。main 的 `03ec1d45` 允许合作方选 `low` 到 `xhigh`，默认 `xhigh` |
| 3 | 「始终允许」收窄到什么粒度 | 缺陷 28 | 产品与安全。先核对确认卡片上的文案 |
| 4 | gw2 是否开启了 `OPENBOX_MANAGED_CACHE` | 缺陷 21 的优先级 | 看 gw2 的环境配置。开启了就留在第 1 批，没开启可以降到第 2 批 |
| 5 | 生产主机上是否装有外部的平台插件 | `backend/tool/platform_loader/`（1,353 行，每个后端进程每 5 秒轮询一次）和 67 个 `tool.*` 别名的去留 | 运维清点各主机的插件目录。仓库里没有清单 |
| 6 | 固定模型走 Chat Completions 是不是有意的 | `backend/agent/model/responses.py`（1,061 行）、`backend/agent/model/native_tool_search.py`（787 行）和 `unified_model_channel_rules` 开关 | 负责人。现在是一个子串判断在决定 |
| 7 | 13 个默认关闭的开关逐个定去留 | 缺陷 4，重构 5、9、18 | 24 题评测的结果。调研类题目不要占用生产的搜索额度 |
| 8 | gw2 上非终态的 `task_handoffs` 行数 | 删除 `backend/agent/task_handoff.py` | 一条计数查询 |
| 9 | 所有部署是否都已经在持久提问运行时上启动过 | 删除 `backend/question/legacy.py` 和 `backend/session/abort.py:294-326` | 负责人确认 |

2026-12-08 起按负责人「自主决定」的授权定下：

| 序号 | 决定 | 落地 |
|---|---|---|
| 1 | 核对手工移植后记录 `merge -s ours 8f22ffc2`。核对出的 9 处遗漏和 3 处差异在同一个 PR 里补齐 | PR #325 |
| 2 | 保留 main 的合作方推理档位合同 | PR #325 |
| 3 | 「始终允许」只对会话所在项目生效，敏感路径按确切目标记忆，并按执行空间区分（`permission_rules.execution_space_kind`，存量规则为空、对所有执行空间生效） | PR #320、#342 |
| 4 | 不看 gw2 配置，缺陷 21 照样留在第 1 批修 | PR #314 |
| 5 | 平台加载器和 `tool.*` 别名都保留。重启条件：运维清点出各主机的插件目录 | 已搁置 |
| 6 | 固定模型继续走 Chat Completions，改由 `ModelProfile.channel` 明示 | PR #330 |
| 7 | 评测过的 9 个开关改为常开并删去关闭路径。未评测的 `browser_prompt_on_demand`、`tool_output_overflow_in_sandbox`、`unified_model_channel_rules` 保留开关。`light_finecut` 属于产品开关 | PR #329 |
| 8 | main 自 `e8287205` 起不再调用 `create_task_handoff`，删除代码、保留表。发布时在 gw2 上数一下非终态行 | PR #329 |
| 9 | 持久提问运行时自 2026-09 起在用，删除 `question/legacy.py` | PR #329 |

## 验收

每个缺陷的修复都带一个修复前失败、修复后通过的定向测试。下表列出关键场景，测试名在实施时填入。

| 场景 | 起始条件与操作 | 可观察结果 | 定向测试或验证方法 |
|---|---|---|---|
| 对齐 main | 第 0 批合并之后的 v2 | `git merge-base origin/v2 origin/main` 等于合并时的 main 头。固定模型解析出的输出上限是 128,000。额度在一轮中途用尽时，这一轮照常跑完 | PostgreSQL 上从空库、main 头、v2 头三条路径升级到同一结构。计费、经销、水印、模板审核各自的定向测试。`make check-kernel` |
| 编辑不损坏文件 | 文件含一行 5,000 字符的内容，用 `edit` 改另一行 | 长行逐字节不变。旧镜像上返回明确的错误，文件不变 | 新增用例，桩文件系统按 Action Server 的格式输出。发镜像后在真实沙箱上跑一次 |
| 补丁对不上 | `apply_patch` 的 `-` 行与文件不符 | 返回错误，所有目标文件不变 | 新增用例 |
| 流式中途停止 | 普通会话和助理主会话各一次：第一段回复输出中按停止，再发一条消息 | 被停止那一代的 Inbox 行有终态，回复是 `aborted`。第二条消息被领取并得到回复。同步发送接口返回 | 新增用例，走真实的 Loop、Driver、Inbox。另验证存量卡住的行在一轮恢复扫描后结算 |
| 补充输入的附件失败 | Task 执行会话的第 2 步补充一条带附件的输入，分别让投递终态失败和暂时失败 | 回合继续。只有一个 `turn.finished`。Task 的结果指向回合真正的结果 | 新增两个用例 |
| 压缩不改变本轮 | 同一回合在开头压缩与不压缩各跑一次，分别带 `output_format` 和需要网页工具的请求 | 工具集合、`tool_choice`、输出格式、语言相同 | 每个读取点一条回归 |
| 摘要失败 | 请求在窗口的 80% 处，摘要返回工具调用 | 回合继续并给出回答 | 新增用例 |
| 前缀稳定 | 默认开关，两轮四个请求，第一轮中调用 `skill` | 四次的系统消息逐字节相同 | `make check-kernel` 里新增的回放断言 |
| 坏名字的桌面 Skill | 桌面上有 `name: tools/helper` 的包 | 其余桌面 Skill 仍然可以搜索和加载。有一条指向这个包的诊断 | 新增用例（注册表加假沙箱）。真实桌面上手工验证一次 |
| MCP 的权限与终态 | 整工具 `ask` 规则；服务器超时；调用过程中按停止 | 只弹一次确认。卡片显示失败。停止信号向上传播 | 新增三个用例 |
| 消除与重新生成 | 失败回合是压缩保留尾部的起点时点消除；对摘要 ID 调用重新生成 | 会话继续可读、可发送、可再次压缩。已经损坏的存量会话读得出来 | 两个探针入库 |
| 回退 | 托管缓存开启，工作区有一个 3 MiB 的 `.csv`，回退一条消息；重启后端后撤销回退 | 文件还在。撤销成功 | 新增用例，在本地的 Git 快照仓库上跑 |
| 子 Agent 上限 | 一个模型步并行发出超过上限的 `task` 调用 | 超出的调用得到明确的工具错误，不创建会话 | 新增用例 |
| 结构检查 | 第 3 批之后 | 反向导入和私有导入有基线，只减不增。接口成员数等于实测值。层表由数据文件生成 | `make check-kernel` |
| 行为不回退 | 第 4 批起，每个改变模型可见内容的 PR | 24 题三轮不低于现有的 68/72。回放的两种开关组合通过 | 评测与 `make check-kernel` |

## 交付与文档去向

**本稿的交付。** 本稿随一个只含文档的 PR 合入 v2。代码没有改动，没有部署。

**后续各批。** 每一批以独立的 PR 进 v2。开始实施时把本稿的状态改成「实施中」，并在本节按条目追加实际提交、验证环境和结果。全部完成后，按[仓库约定](../../AGENTS.md#文档归类与收尾)把仍然有效的内容并入模块手册。

**兼容与回退。** 随 v2 发布要做的迁移、镜像、客户端、计数和回退步骤汇总在[部署说明](../DEPLOY.md#一两套环境)的「发布 v2 前」一节。

- 第 0 批：迁移的合并修订只能前进。回退用合并前的 v2 头，前提是还没有在新结构上写入数据。
- 缺陷 1：修复之后 `_settle_orphaned_generation` 会结算存量的卡住行。上线后第一轮恢复扫描的结算数量是观察信号。
- 缺陷 11、24：后端和容器镜像可以分开发布。后端新、镜像旧时，编辑工具退到「发现截断就拒绝写入」。
- 缺陷 26、27：修复必须能读出已经损坏的会话，不写数据修补脚本。
- 重构 24 完成之前，任何新增事件类型的版本都不能安全回滚。
- 重构 5、9：改变模型可见的内容。每项先过评测，开关在部署上开启一段时间之后再删旧路径。

**需要同步更新的文档。**

| 文档 | 随哪一项更新 |
|---|---|
| [内核架构](../architecture.md) | 缺陷 1（停止路径的描述）、缺陷 22（流的重放）、重构 14（链接到生成的分层页）、重构 20 |
| [停止时把排队消息退回输入框](stop-returns-queued-input.md) | 缺陷 1 |
| [计划 4](agent-step-context-refactor.md) | 缺陷 4（缓存表）、重构 5（P2.4 与「稳定布局」） |
| [插件契约](../kernel-refactor/plugin-interfaces.md) | 重构 15（失败策略表、合并后的钩子）、重构 16 |
| [工具管线](../kernel-refactor/tool-pipeline.md) | 重构 11、12、13 |
| [Skill 提供方生命周期](../SKILL_PROVIDER_LIFECYCLE.md) | 重构 8、10 |
| [媒体](../media.md)、[部署手册](../DEPLOY.md) | 人工核对的读取入口、重构 25 |
| [计划状态索引](../README.md#计划状态) | 每一批合入后更新本稿的状态和下一步 |

**仍需跟踪。** [待拍板](#待拍板)的九项已经定下，其中第 5 项已搁置。12 项「未复核」的缺陷在实施前各补一个失败用例，复现不出来的就在本稿里划掉并写明原因。

### 实施记录

都合入 v2，没有部署。验证在本地 macOS 上进行：各 PR 的定向测试、`make check-kernel`、回放。改变模型可见内容的 PR 另跑评测。

| 批 | PR 与条目 |
|---|---|
| 0 | #325：对齐 `main@7120c55b`，并入一次迁移合并 |
| 1 | #314：缺陷 21、26、27、29。#315：缺陷 11、12。#316：缺陷 1、2、3 |
| 2 | #317：缺陷 22 至 25，重构 21。#318：缺陷 7 至 10。#319：缺陷 4、5（随重构 4）、6，重构 7 的第 1、3 步。#320：缺陷 17 至 20、28、30。#323：重构 11，缺陷 13 至 16。补漏：#321、#322 |
| 3 | #324：重构 14，重构 15 的第 1 步。#329：重构 18，开关去留 |
| 4 | #330：重构 19。#333：重构 5 的第 3、4 步，重构 7。#337：重构 24，重构 25 除持久审批以外的部分。#338、#341：重构 5 的第 2 步和评测。#342：重构 12、13，缺陷 28 的执行空间区分；#343 是它的跟进。#345：重构 15 的第 2 至 4 步。#347：重构 8、10，重构 9 第 2 步里 Light 示例门改读正文摘要的部分。#353：重构 3、16，重构 17 的第 2 至 5 步，计划模式成为插件，产品的后台服务随各自的插件启动和停止。#355：重构 9 第 2 步的其余部分，用 `/名称` 选中的 Skill 记成一次已完成的 `skill` 调用 |
| 5 | #344：重构 23。#348：重构 6，新表 `model_request_contents`（迁移 `mr6d2b9e4a17`）。#351：重构 22，会话记录只由 `session/transcript_writer.py` 写入，被拒绝的重新生成和忽略返回 409。#357：重构 20 和重构 17 的第 1 步，内核不再导入 `sandbox`。#367：重构 20 的第 4 步，工具拿到的 `ctx.files`、`ctx.processes` 是只有协议方法的窄适配对象（`SpaceFiles`、`SpaceProcesses`），围栏和安全检查改为比较适配对象背后的执行空间（`space_of`）；`_LEGACY` 没有缩小，#357 已迁走 `ctx.sandbox.execute`，剩下两项各写明了原因。#362：重构 2，`_Run` 槽位 73 → 40，`process_step` 参数 27 → 20，工具调用准备拆成解析、授权、执行三段，回放逐字节不变 |
| 6 | 两份设计由 #328 合入，待拍板各项由 #336 定稿。重构 1 第二步即[一个运行只有一个租约](run-single-lease.md)：#359 是步骤 1（迁移 `rl7c4e1a9d35`，Driver 行记下运行服务的回合与进展），#363 是步骤 2 至 4（活性只看 Driver 行，Driver 的监视协程是唯一续期者，结束回合并入租约的释放，死亡只由 Driver 恢复处理；每回合语句与提交数下降，见该稿），步骤 5 已搁置；#363 留下的四个缺口由 #369 修复（死在运行阶段之前的运行也有终态、运行终态排在它的步骤事实之后、cron 注入只锁一次 Session、`test_full_history` 不再偶发失败），见该稿[已知缺口与修复](run-single-lease.md#已知缺口与修复)。重构 25 的[持久审批](durable-approvals.md)：#360 先行加入未知续跑类型稍后重试、Web 的 `ApprovalDetail` 和 App 的 `approval` 渲染器；#366 是后端切换（D1）：审批是 `continuation.kind = "approval"` 的提问卡片，进程重启（包括正常关闭）后照样等待回答，删除进程内与 Redis 的等待、`ApprovalInteraction`、助理的私有副本和两端的权限卡片，含独立审查的 7 项修复；D2（删除旧接口和关闭扫描）在发布后。重构 15 的第 5 步随单租约步骤 5 搁置 |

批次之外的修补：#326（Web 测试）、#327（Action Server 版本号）、#331（7 个过时测试和 SQLite 迁移）、#334（测试依赖 psutil）、#335（合作方会话视频理解的积分）、#336（本稿的决定和实施记录）、#346（4 个过时或依赖执行顺序的测试）、#349（本稿的实施记录）、#350（语音 WebSocket 测试的过时替身）、#352（worker 指标测试）、#354（进程内执行迁移时保留已有的日志器）、#356（测试夹具不再请求 `monkeypatch`，修复 #351 引入的拆卸错误）、#358（本稿的实施记录）、#361（`AUTH_REGISTRATION_DISABLED` 补上 Web 与 App 三种语言的文案；main 的 `98c30e79` 引入这个错误码时没有文案，main 上同样缺）、#364（本稿的实施记录）、#365（把 `main@2630678e` 合入 v2：固定模板的必需工具、创作团队免扣、Android 发布格式等 9 个提交，迁移合并 `mg09c4e7a2b1`；main 上还开着的 #340 不在内）、#368（就绪检查用例的数据库结构补上 `creative_team_workspaces`：#365 带入了这项检查，用例没跟上，27 项失败，main 上同样失败）。

已合入但留有尾巴的一项（另一项重构 20 第 4 步已由 #367 补上）：

- 重构 3 把计划模式的提醒改成每个计划回合注入、不入库的片段。定向评测（3 个任务各跑 4 次）中整任务通过 4/4，基线 1/4（基线的构建回合 4 次里拒绝了 3 次）。代价是计划回合之后第一个请求的缓存命中从 86.7% 降到 39.8%，约多 5k 个未缓存 token，整回合降 2.9 个百分点。可以改用 `project` 钩子渲染切换文案来收回，改之前要重跑同一组评测。
