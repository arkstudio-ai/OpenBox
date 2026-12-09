# 长期记忆第二、三段：记忆搬出内核（第二轮第二波，2026-11-29）

当前回合和摘要共用[过滤后的历史投影](../../backend/agent/context/history.py)。上下文贡献、隔离、临时输出与历史投影都是上下文来源 `ContextSource`（`add_context_source`）的可选方法，由[上下文分发](../../backend/agent/extensions/context.py)接入；记忆实现和配置归[记忆插件](../../backend/memory/plugin.py)。以下记录保留 2026-11-29 的迁移依据与验证结果。

> 2026-12-08（[修复计划](../plans/v2-review-fixes.md)重构 15 第三步）：下表的上下文提供者、隔离策略、临时输出、历史投影合并为 `ContextSource`，表里各接口的方法、附带属性、调用点和失败策略原样成为它的 `context.run`、`context.isolate`、`context.transient`、`context.project` 钩子（[通用钩子](plugin-interfaces.md#通用钩子)）。`needs_refresh` 多收本步的 `ctx`，Skill 选择投影据此改用这一步投影时记下的结果，原来单独的 `request_needs_refresh` 删除。


> 2026-11-29 第二次审查之后的改动：空查询不再调用路由和搜索；`semantic_recall` 关的时候读取失败也会告诉模型；临时输出声明要写明覆盖哪些工具。细节见 `docs/KERNEL_DSH_COMPARISON_20261128.md` 第 29 节，本文其余部分是当时的记录。

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 9.1（迁移步骤第二、三段，"记忆的几条不能动的规则"），22.3，第 26 节；第一段见 `plugin-interfaces.md` 的"记忆第一段"。分支 `worktree-agent-a5ad7ef3fea3f6a7e`，从 `main@23d2ae4a` 开出，没有推送、没有部署、没有改数据库结构。

结果：内核对 `memory` 的 import 从 26 条降到 0；内核对上层的 import 总数 226 → 198（`products` 142 → 140，是循环里为 `voice_read_floor` 写的两处 `assistant.projection`，现在由记忆调用）。`main.py` 的装配没动，仍只在 `_build_kernel_extensions` 里注册 `MemoryCleanup`、`MemoryPlugin`。

## 新接口

都在 `agent/extensions.py`，用 `Protocol` 声明，注册表封口后不能再加。

| 接口 | 签名 | 内核调用点 | 失败策略 | 事务 | 谁注册 |
|---|---|---|---|---|---|
| 上下文提供者 `ContextProvider` | `name`、`failure`、`time_limit`；`open_run(session_id) -> ContextRun`；可选 `claimed(lease, batch)` | `claimed`：`agent/inbox.py` 的 `wake_inbox_session` 认领提交之后、起驱动任务之前（原来 `recall_ahead.start` 的位置）。`open_run`：`_open_run` 末尾 | 见下面"每一步怎么收集" | 不进内核事务，提供者自开事务（和原来一样） | `MemoryPlugin`：`memory.recall`（`memory/turn_context.py`） |
| 一次运行的状态 `ContextRun` | `prefetch(turn)`、`contribute(step)`、`unavailable(step, error)`、`close()`；可选 `step_finished(step, message_id)` | `prefetch`：`_claim_step_inputs` 末尾（终止判断之后）。`contribute`：步骤阶段 `_gather_step_context`（原 `_recall_step_memory`，位置不变）。`step_finished`：`_finish_step` 保存本步消息之后（计划模式的计划卡），按提供方的失败策略处理。`close`：`_close_run` | `prefetch` 的异常按提供方的失败策略处理：`skip`、`status` 记日志后继续，由 `contribute` 自己完成这项工作（失败时同一策略生效），`raise` 到调用方；`close` 的异常记日志，不影响别的提供者和运行自己的收尾 | 同上 | 同上 |
| 贡献 `Contribution` | 属性 `fragment`、`replaces_user_context`；`carries_settings()`、`read_scope()`、`render()`、`system(parts)`、`refresh()`、`verify(model_id=, step=, rebuild=)` | `render`：`_build_step_system`。`fragment`：`_build_projected_llm_messages` 里放到最新一条用户消息前面，压缩请求不放。`read_scope`：同一处，见"本轮读取范围"。`refresh` 和 `system`：`_prepare_provider_attempt`（`refresh_memory=False` 时只调 `system`）。`verify`：`_attempt_provider_step`，在临时证据重建之前，`rebuild` 就是本步绑定好参数的 `_prepare_provider_attempt` | 异常照原样到调用方（和原来一样） | 同上 | `memory.turn_context.MemoryContribution` |
| 本轮读取范围 `ReadScope` | `history: bool`、`reason: str`；`FULL_HISTORY`；`context_read_scope(contributions)` 取最窄的 | `loop._step_read_scope`，在 `_build_projected_llm_messages` 截历史的地方 | 硬门槛：有一个贡献不许带历史，这一步的每个请求都从最新的用户消息开始。读取失败时记忆给的是 `uncertain`，同样截断 | 无 | 记忆按 `read_policy` 给出 |
| 隔离策略 `ContextIsolation` | `name`、`withheld: frozenset[str]`、`isolated(session) -> bool`；`context_isolated(session)`、`withheld_tools(session)` | `_assemble_step_tools`：去掉这一步和提示词名单里的 `withheld`，`_activate_tool_catalog` 同样去掉；`PromptRequest.memory_isolated` 和 `_build_system_prompt(memory_isolated=)` 取 `context_isolated`；`agent/suggestions.py` 决定建议要不要带账号身份 | 异常照原样到调用方 | 无 | `MemoryCleanup`：`memory.isolation` |
| 临时输出 `TransientOutput` | `name`、`operation(tool, part)`（返回读取名或 None）、`guard(part, *, verified) -> dict`；`transient_operation`、`guard_transient_part` | `operation`：`session/event_append.py` 的 `strip_memory_text`（落库、读历史、SSE 都经过它）、`tool/batch.py` 和 `agent/nested_tool_runtime.py` 拒绝嵌套读取。`guard`：`loop._to_llm_messages` 的序列化守卫 | `operation` 抛异常按"是临时输出"处理（`"unknown"`，失败即关闭：剥离、拒绝）；`guard` 的异常照原样到调用方 | 无 | `MemoryCleanup`：`memory.transient_reads` |
| 历史投影 `HistoryProjection` | `name`、`project(messages, *, ctx=None, session_id=None, user_id=None, for_compaction=False)`、`needs_refresh(messages, *, ctx=None)`；`project_history`、`history_needs_refresh` | `project`：`_build_projected_llm_messages`（带本步的 `ctx`）、`agent/compaction.project_compaction_memory_view`（只带会话和用户）。`needs_refresh`：同一处，决定发送前要不要再重建一次。记忆投影只在请求带着本回合记忆工具读出的正文时要求重建；更早回合的结果只剩引用，一次运行只重读一次 | 异常照原样到调用方。没有注册时消息原样返回，上一行的守卫照样把未复核的临时正文换成标记 | 投影自开事务 | `MemoryPlugin`：`memory.tool_projection` |
| 事务参与者 `SettlementParticipant` | `name`、`settled_locked(db, settlement: Settlement)`；`Settlement` 有 `session`（已锁的会话行）、`lease`、`result_message_id`、`inbox_rows`、`outcome`、`turn_completed`、`now`；`settle_participants_locked` | `agent/inbox.py` 的 `settle_claimed_inbox_items`，在它自己的事务里：Inbox 行已结算、助理的执行结果已记录之后，提交之前（原来调用 `record_completion_locked` 的位置） | 异常照原样到调用方，整个结算回滚（和原来一样） | 在调用方的事务里，只经 `db` 写 | `MemoryCleanup`：`memory.extraction_receipt` |

`settle_claimed_inbox_items` 的关键字参数 `memory_success` 改名为 `turn_completed`（"一个完成了的逻辑回合"），内核的两处调用和三个测试文件跟着改。

### 每一步怎么收集（`gather_context`）

- 每个提供者的 `contribute` 并发调用；只有一个提供者时直接 `await`，不另起任务，所以调用栈、ContextVar 和 SQL 的先后和原来一样。结果按注册顺序，`None` 不算。
- `time_limit` 是秒数，到时间按失败处理；`None` 表示由提供者自己控制。记忆声明 `None`：路由和检索在记忆包里各有时限，内核再加一道会改变行为。
- 失败策略三种：`skip`（这一步没有它）、`status`（用它的 `unavailable(step, error)` 给的贡献，是一段要告诉用户的状态说明）、`raise`（异常到运行，这一轮失败）。记忆声明 `status`。9.1 表里的"关闭这一步"没有做，现在没有使用者。注册时策略写错直接报错。
- 记忆的 `contribute` 自己捕获准备过程中的异常，捕获的位置、日志和兜底都和原来的 `_recall_step_memory` 一样：开着语义召回时换成失败即关闭的记忆包（`read_policy` 为 `uncertain`，`status` 为 `unavailable`），所以历史被截断，记忆块里带着"本次没能查记忆，先告诉用户"的说明；旧路径由 orchestrator 自己给出降级状态。只有逃出 `contribute` 的异常才走内核的 `status` 策略，`unavailable` 给的是同一个兜底。

### 本轮读取范围

原来是 `loop.py` 里按 `memory_bundle["route"]["read_policy"]` 判断四个值。现在内核问每个贡献的 `read_scope()`，取最窄的，由内核截历史，并在每一步第一次判断、以后变化时写一行日志：截断时 `INFO Read scope session=… turn=… step=… history=current_turn reason=read_policy:no_history`，不截时是 DEBUG。

2026-12-08 起读取范围也写进事件日志（重构 6）：每个请求的 `model.requested` 带 `read_range`，`from` 是请求里第一条消息的 id，`history` 是 `full` 或 `current_turn`，`reason` 是截断的原因，例如 `read_policy:no_history`。压缩请求不带。同一个事件按顺序列出请求时才加的内容（`additions`），每项有名称、位置（`at`）、锚定的消息 id 和摘要。上下文来源的两类内容按来源的 `name` 记：

- 贡献的 `fragment`（`at` 为 `prepend`，名称取贡献的 `source`，记忆是 `memory.recall`）是 `agent.extensions.TransientText` 时不入库，只记摘要和来源（`memory:<id>@<revision>`）；系统提示里的 `<user_memory>`（旧路径）也是它，同样只记摘要和来源；账户设置里取自记忆的风格条目和计划（`assistant/profile.py`）让整段设置成为它，来源是那几条记忆。其余贡献的正文入库：计划模式的切换文字记为 `plan_mode`，修改请求的原方案记为 `plan_revision`。
- 历史投影改过的消息（`at` 为 `project`，例如 `memory.tool_projection` 重读的记忆工具结果）记下这条消息投影后的各个片段：没变的片段只记 id，改过或新加的片段整段记下。改过的片段里有临时读取（`transient_operation`，即记忆工具的结果）时整项只记摘要和被替换片段的 id（`part:<id>`），正文不入库。

`agent.context.request_messages.reconstruct_model_request` 用事件日志和 `model_request_contents` 表把请求逐字节重建出来，不入库的正文要由调用方提供，缺的摘要列在 `missing` 里。会话类型自己的历史视图（助理）不重放。轨迹还没有读这些字段。

范围在用到的时候按记忆当前的包算，`refresh` 之后也是。

## 规则逐条怎么守住

| 9.1 的规则 | 现在在哪里 | 核对 |
|---|---|---|
| 1 本轮读取范围是零失败的硬门槛 | 内核的 `ReadScope`，截断代码还在内核；失败时记忆给 `uncertain` | `test_memory_turn_context.py` 用真实循环跑：`no_history` 那一轮的请求里没有前文，下一轮 `allowed` 又有；路由抛异常的那一轮也没有前文。这三个用例在 `main@23d2ae4a` 的导出上也通过 |
| 2 召回是本轮的临时输入，不落成历史 | `Contribution.fragment` 只在组请求时放到最新的用户消息前面，压缩不放；历史里没有它 | 同一文件：三轮之后整个请求里只有一个 `<memory_context>`，在最新一条用户消息上；回放 `memory_recall` 逐字节相同 |
| 3 结算时在同一个事务里记下是否暂停了记忆 | `MemorySettlement`，在结算事务里调 `record_completion_locked` | `test_memory_settlement_participant.py`：后注册的参与者在同一个事务里看得到记忆写的凭证；参与者抛异常时凭证和结算一起回滚；暂停时记成 `memory_paused` 的取消任务，注册不注册功能插件都一样 |
| 4 确认记忆提议在调用方的事务里 | 第二轮第一波已经是续跑注册表（`memory/continuations.py`），这一波没动 | `test_question_continuations.py` |
| 5 读取失败要告诉用户 | 记忆的兜底包和 `status` 策略 | 失败那一轮的记忆块里有 "The memory lookup was unavailable for this reply"，`read_policy` 是 `uncertain` |
| 6 记忆正文不进共享的历史 | `MemoryTransientReads.operation`，`strip_memory_text` 经 `transient_operation` 调它 | `test_memory_plugin.py`、`test_memory_tool_projection.py`；声明本身抛异常时按临时输出剥离 |
| 7 插件不注册，清理义务不停 | 隔离、临时输出、结算凭证都由 `MemoryCleanup` 注册 | 不注册 `MemoryPlugin` 时：隔离会话照样拿不到记忆能力，记忆读取照样只留引用，暂停照样记下 |
| 8 遗忘不追溯，不联动轨迹 | 没有改 | — |

## 行为

开关保持现状时行为不变：

- `make check-kernel` 每个提交都通过（25 项）。SQL 门槛四个场景的条数和提交数不变（236/66、374/109、275/74、414/118）；用 `KERNEL_SQL_BUDGET_DUMP` 和 `main@23d2ae4a` 的导出比，语句的多重集合逐个场景相同。生产场景的语句先后在同一份代码的两次运行之间本来就会变（召回是并发的），在导出上连跑三次也是如此。
- 回放 12 个用例逐字节相同，其中 `memory_recall` 是生产开关（召回开、语义召回关）。
- 语义召回开的路径用 `test_memory_turn_context.py` 的三个真实循环用例覆盖，并在导出上对照过。

不注册 `MemoryPlugin` 时的变化（插件边界本来的意思，不是开关）：第一段之后循环仍然直接做召回，现在召回跟着功能插件走；同一回合内对记忆工具结果的重新读取也跟着走，这时序列化守卫把这些结果换成"需要重新读取"的标记。

### 哪些会话读记忆、哪些会话学（2026-12-10）

规则在 [session_policy.py](../../backend/memory/session_policy.py)：

- 读（召回、记忆工具、账号设置段）：`memory_isolated` 为假的会话，即标准记忆策略的会话；助理主会话按自己的范围读。隔离会话、助理执行会话和经 `/v1` 建的会话（`api_key_id`）不读。`/v1` 会话的输入由合作方的 API 调用方写，不是密钥所有人本人，所有人的个人记忆和设置不进那里（同[个人助理](../PERSONAL_ASSISTANT_DESIGN_V2.md) D4：个人记忆不自动进入别人看得到的会话）。
- 学（抽取）：`memory_extraction_eligible`，只有本人输入的顶层会话：标准会话和助理主会话。Task 子会话、定时任务会话（有 `parent_id`）和 `/v1` 会话不学，结算时不写凭证。
- "好的，我会记住"只在会学的会话里说：自动保存说明（提示词段落 410）只给顶层普通会话的 build、plan；`creator_context` 的 `write_memory` 在 Task 子会话和定时任务会话里回答"这里说的话不会存成记忆"（`status: not_saved`）。
- 还没覆盖：`/v1` 会话派生的 Task 子会话和定时任务会话沿用父会话的 `memory_policy`（标准），仍会召回密钥所有人的记忆；所有人自己的会话也还能经语义召回的历史目录（`memory/readers.py`）和任务状态读取（`memory/retrieval.py` 的 `read_task_state`）看到 `/v1` 会话。前者要 `/v1` 建会话时用隔离策略或按会话谱系判断，后者要这两处和 `memory/policy.py` 读取会话的条件排除 `api_key_id`，分别归 API 和记忆读取策略决定。

## 迁移和游标表

没有加游标表，也没有加迁移。按游标"至少一次"的那一档是给"回合观察者补排抽取任务"准备的。这一波结算登记用的是事务参与者，在内核的结算事务里写凭证，语义和原来完全一样；事后的补漏已经有按凭证（`MemoryTurnCompletion`）补建任务的恢复钩子（`memory.extraction_jobs`），记忆自己也已经有 `MemoryExtractionCursor`。记忆这次搬家用不到新的游标。

## 第三段做了的和没做的

做了：

- `agent/recall_ahead.py` 搬成 `memory/recall_ahead.py`，由 `MemoryRecall.claimed` 启动、`MemoryRecallRun` 收养；它不再 import `agent.loop`，改从定义处 `agent.request_messages` 取两个辅助函数。
- `ToolContext.memory_turn`、`memory_read_budget` 内核不再写：由记忆的贡献在 `contribute` 里写（第二轮第一波已经把它们挪进 `_plugin_state`）。
- `tool/batch.py`、`agent/nested_tool_runtime.py` 里对嵌套记忆读取的拒绝改经 `TransientOutput`。
- `agent/suggestions.py` 的隔离判断改经 `ContextIsolation`。

没做的，和原因：

| 事项 | 原因 |
|---|---|
| 删掉 `tool/tool.py` 的 `PLUGIN_FIELDS` 里 `memory_turn`、`memory_read_budget` 两个兼容属性 | 不是 import；`tool/tool.py` 这一波归别的改动；记忆、语音、助理和测试里有 128 处在用，要一起改成 `plugin_state`，单独做（2026-12-08 已删，见[工具管线](tool-pipeline.md#3-toolcontext-瘦身)第 3 节） |
| `_insert_reminders` 里用 `memory_policy != "assistant_isolated"` 判断助理委派会话 | 要一个独立的会话类型字段（改表、回填），归助理 |
| `PromptRequest.memory_isolated`、`include_user_memory`，`_build_system_prompt(memory_packet=)`，`strip_memory_text`、`memory_projection_verified` 这些名字 | 语义没变，值改由接口给出；改名要动的调用方和测试很多，不在这一波 |
| 记忆包对内核私有函数和内核表的直接访问 | 只改了 `recall_ahead` 这一处。记忆还读 `Session`、`AgentDriverState` 等内核表，还用 `agent.request_messages` 的两个私有函数 |
| 本轮读取范围写进事件日志 | 当时会改变回放和 SQL，要先和轨迹定事件类型（2026-12-08 已做：写在 `model.requested` 的 `read_range`，见[本轮读取范围](#本轮读取范围)） |
| 记忆对助理的 import 多了一处（`voice_read_floor`） | 它本来就是记忆读取契约的一部分（用的是 `memory.read_contract.narrowest`），放在记忆里比放在内核里对；方向上 9.1 建议以后反过来，由助理调记忆 |
| 失败策略"关闭这一步" | 没有使用者 |

## 测试

环境和 `4bb0d546:docs/kernel-refactor/test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到 worktree，`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、PostgreSQL、Redis。

- `make check-kernel`：四个提交每个都是 25 项通过。
- 依赖内核的那一批（`backend/tests/manual/kernel_baseline/select_kernel_tests.py` 选出 387 个文件），加上 import 或替换了记忆模块、或碰到这次改动的调用点的测试文件（按 import 和替换目标 grep，多出 53 个），合计 440 个文件，一个文件一个 pytest 进程，每个 600 秒上限，四批并行：6,339 个用例，0 失败，0 出错，0 超时，122 个跳过，都是要 PostgreSQL 的。没有失败，所以没有要拿到 `main@23d2ae4a` 的导出上对照的用例。
- 新加的两个文件都在里面：`test_memory_turn_context.py` 15 个，`test_memory_settlement_participant.py` 7 个。前者的三个真实循环用例另外在 `main@23d2ae4a` 的导出上跑过，也通过，说明它们钉住的是原有行为。

## 本波改到的别人范围里的文件

- `session/agent_event_log.py`：两行，import 换成 `agent.extensions.transient_operation`，`strip_memory_text` 里的调用跟着换。
- `tool/batch.py`：两行，同上。

## 怎么复核

- `make check-kernel`。
- `cd backend && .venv/bin/python -m pytest tests/unit/test_memory_turn_context.py tests/unit/test_memory_settlement_participant.py tests/unit/test_memory_plugin.py -q -p no:cacheprovider`。
- 依赖内核的那一批按 `4bb0d546:docs/kernel-refactor/test-baseline-a9da02c8.md` 的"评估点怎么对照"跑，结果见下。
