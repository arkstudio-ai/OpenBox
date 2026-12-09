# 一个运行只有一个租约

- 状态：实施中（步骤 1 到 4 已实现，未发布；步骤 5 已搁置，见[交付](#交付与文档去向)）
- 负责模块：Agent Driver（`backend/agent/driver.py`）、提问运行时（`backend/question/runtime.py`）、主循环（`backend/agent/loop.py`）、恢复（`backend/agent/recovery.py`、`backend/question/continuation.py`）
- 基于：`v2@67c07576` · 关联：[v2 审查修复](v2-review-fixes.md#二回合编排与停止)的重构 1 第二步，[实施顺序](v2-review-fixes.md#实施顺序)第 6 批。第一步（缺陷 1，`settle_stopped_generation`）已经由 PR #316 合入。PR #320 把 `_close_run` 拆成 `_close_run_ticket` 和 `_close_run_lease`。[持久审批](durable-approvals.md)跨重启等待时依赖本稿的单一租约。

## 现状与问题

### 一个运行持有两份所有权

每次 `run_loop` 都会先预约 Driver 租约，再开一张提问运行时的票据（[loop.py:436-533](../../backend/agent/loop.py#L436-L533)）。两者各有代际、期限和心跳。

| | Driver 租约 | 提问运行时票据 |
|---|---|---|
| 存储 | `agent_driver_states`，每会话一行（[模型](../../backend/db/models/agent_driver.py)） | `session_executions`，每会话一行（[question.py:10-34](../../backend/db/models/question.py#L10-L34)） |
| 代际 | `generation` 是防护令牌，每次预约加一，修复和停止结算这类维护代际也算（[reserve_run](../../backend/agent/driver.py#L949-L1079)） | `generation` 是回合计数，只在 `invalidate_locked` 里加一（[runtime.py:693-748](../../backend/question/runtime.py#L693-L748)），触发方是新消息、重新生成、删除、停止、助理修订和挂起控制 |
| 运行标识 | `run_id` | `run_id` 与 Driver 相同。`start_run` 只有一个生产调用方（[loop.py:465](../../backend/agent/loop.py#L465)），它总是传入 Driver 租约，所以 [runtime.py:576](../../backend/question/runtime.py#L576) 的 `uuid4` 分支只有测试会走到 |
| 期限 | `lease_expires_at`，60 秒，按数据库时钟（[driver.py:47-48](../../backend/agent/driver.py#L47-L48)、[`_database_now`](../../backend/agent/driver.py#L200)） | `lease_until`，60 秒，按应用时钟 `runtime.now()`（[runtime.py:29](../../backend/question/runtime.py#L29)） |
| 续期 | 监视协程每 10 秒在配额事务里续期，同时轮询停止标记（[driver.py:461-562](../../backend/agent/driver.py#L461-L562)） | `heartbeat` 每 20 秒（[runtime.py:604-635](../../backend/question/runtime.py#L604-L635)），由主循环单独起一个任务（[loop.py:507](../../backend/agent/loop.py#L507)） |
| 判定死亡并收尾 | 恢复服务每 15 秒：`recover_expired_driver_records` 把会话标成 `error`（[driver.py:1491-1565](../../backend/agent/driver.py#L1491-L1565)），再由 `repair_interrupted_session` 在维护代际下修尾部（[recovery.py:546](../../backend/agent/recovery.py#L546)） | 提问 worker 每 2 秒：`recover_expired_runs` 按 `waiting_status` 写会话状态，决定是否重投答案（[runtime.py:777-825](../../backend/question/runtime.py#L777-L825)） |

`RunTicket` 把两者拼起来：`generation` 取回合计数，`run_id` 取 Driver 的（[runtime.py:50](../../backend/question/runtime.py#L50)）。

已核实：两个 `generation` 是不同的计数器，含义也不同。`run_id` 只有一份。两份期限用两个时钟、两条心跳、两套恢复。

### `lease_until` 只是第二份活性判断

写入规则 `write_verdict` 只看回合计数和 `run_id`，不读 `lease_until`（[runtime.py:130-138](../../backend/question/runtime.py#L130-L138)）。读 `lease_until` 的地方都在判断「运行是否还活着」，而 Driver 行已经回答了这个问题：

| 用途 | 位置 |
|---|---|
| 启动规则：新的副作用需要活着的租约 | `start_verdict`、`_check_run`（[runtime.py:141-151](../../backend/question/runtime.py#L141-L151)、[210-244](../../backend/question/runtime.py#L210-L244)） |
| `is_live` 及其 8 个调用点 | [runtime.py:476-477](../../backend/question/runtime.py#L476-L477)；`start_run` 去重 557，`_recover_expired_run` 780，`apply_answers` 181，`expire_questions` 312，续跑候选复查 383（[continuation.py](../../backend/question/continuation.py)），`ask` 347 与 `resolve_locked` 527（[question.py](../../backend/question/question.py)），助理权限请求 [permission_requests.py:103](../../backend/assistant/permission_requests.py#L103) |
| 续跑候选查询 | [continuation.py:360](../../backend/question/continuation.py#L360) |
| 过期回收 | [runtime.py:816](../../backend/question/runtime.py#L816) |
| 通知守卫 | 审批通知 [events.py:269-270](../../backend/notifications/events.py#L269-L270)，平台授权过期 [events.py:213-214](../../backend/notifications/events.py#L213-L214) |
| 工具边界的联合语句 | [driver.py:641-644](../../backend/agent/driver.py#L641-L644) 读出后交给 `assert_observed_run` |

### 每个边界要查两次

| 边界 | 现在的检查 | 语句数 |
|---|---|---|
| 模型请求前 | `lease.assert_current()` 后接 `question_runtime.assert_current("request", progress=True)`，后者是一条 `UPDATE run_progress`（[loop.py:1792-1793](../../backend/agent/loop.py#L1792-L1793)） | 2 |
| 工具派发 | `ctx.assert_run_current()` 走联合语句（[hooks.py:441](../../backend/agent/hooks.py#L441)、[driver.py:595-608](../../backend/agent/driver.py#L595-L608)），随后 `assert_current("tool", progress=True)` 再写一次（[hooks.py:452](../../backend/agent/hooks.py#L452)） | 2 |
| 每个沙箱 HTTP 请求 | 先 `question.runtime.assert_current("tool")`，再 `current_lease().assert_current()`（[client.py:568-583](../../backend/sandbox/client.py#L568-L583)） | 2 |
| 会话记录写入 | `prepare_agent_event_write` 锁 Session，查 Driver 精确防护，绑定了票据时再查执行行（[event_append.py:294-332](../../backend/session/event_append.py#L294-L332)） | 同一事务内 2 至 3 次读取 |

每回合 SQL 预算目前是 `baseline/tool` 310 条语句、93 次提交（[test_kernel_turn_sql_budget.py:56-61](../../backend/tests/unit/test_kernel_turn_sql_budget.py#L56-L61)）。

### 收尾要对齐两份状态

`run_loop` 有 5 个退出处理和一个 `finally`（[loop.py:382-395](../../backend/agent/loop.py#L382-L395)）。PR #320 把收尾拆成两段：`_close_run_ticket` 取消提问心跳、在运行没有自己结算时调用 `finish_run`（[loop.py:2622-2672](../../backend/agent/loop.py#L2622-L2672)）；`_close_run_lease` 释放或保留 Driver 行（[loop.py:2675-2720](../../backend/agent/loop.py#L2675-L2720)）。`finish_run` 和 `release` 是两个事务。两者之间进程崩溃，执行行已清空而 Driver 行未释放，由 Driver 恢复补齐；`finish_run` 抛错时 `release` 照样执行，执行行留着 `run_id`，等 `lease_until` 过期后由提问恢复补齐。

运行死亡后会话状态有两个写入方。Driver 恢复先写 `error`，修尾部后按结果释放成 `idle` 或 `error`，不看待答卡片（[recovery.py:580](../../backend/agent/recovery.py#L580)、[671](../../backend/agent/recovery.py#L671)）。提问恢复按 `waiting_status` 写 `waiting_input`、`queued` 或 `error`（[runtime.py:638-641](../../backend/question/runtime.py#L638-L641)）。两者的先后取决于两条轮询谁先跑。没有测试固定「带待答提问的运行崩溃后」的最终状态，实施第一步先补这个用例（见[验收](#验收)），用它区分改动前后的行为。

### 调用点（grep，非测试的后端代码）

围栏相关：

| 名字 | 调用点 | 分布 |
|---|---|---|
| `current_lease()` | 16 | sandbox/managed_cache 3，runtime_operation 2，resource_operation 2，privacy 2，manager 2，client 2，plan_preparation 1，billing/gpt_quota 1，agent/driver 1 |
| `current_run_fence(` | 5 | sandbox/assets 2，tool/builtin/task 1，cron/injector 1，agent/driver 1 |
| `bind_current_lease` | 3 | agent/loop 544，api/sessions 1547-1558，agent/inbox 1888-1899 |
| `assert_run_fence_locked` | 18 处引用，9 个文件 | session/session，session/internal_parts，image/assets，assistant/request_reply，assistant/permission_requests，assistant/commands，agent/recovery，agent/effect_ledger，agent/driver |
| `_assert_owned_driver_fence_locked` | 6 | session/session 2，session/agent_event_log 2，agent/driver 2 |
| 两份私有的 `_assert_run_fence` | 2 份定义，9 个调用点 | 定义在 [session.py:27-57](../../backend/session/session.py#L27-L57) 和 [internal_parts.py:52-75](../../backend/session/internal_parts.py#L52-L75)；sandbox/assets 3，cron/injector 1，internal_parts 2，session/session 3 |
| `lock_fenced(` | 16 | session/internal_parts 5，light/production 2，assistant/control 2，voice/memory_capture，session/agent_event_log，assistant/results，assistant/events，assistant/delivery，question/continuation，assistant/commands 各 1 |
| `assert_current("…")` 字符串边界 | 13 | agent/loop 3（step 728，request 1793，flush 2375），agent/driver 2，agent/hooks 1，tool/framework/tool 1，sandbox/client 1，agent/model/llm 1，openai_images 1，video analyze 1，footage_analyze 1，trajectory/capture 1 |
| 租约上的 `.assert_current()` | 15 | agent/loop 8，agent/recovery 2，runtime_operation，managed_cache，sandbox/client，question/runtime，agent/driver 各 1 |
| `runtime.transaction(` | 18 | question/continuation 5，assistant/permission_requests 5，question/question 4，question/legacy，cron/injector，assistant/requests，assistant/pending 各 1 |
| `from question.runtime import …` 等导入 | 125 条语句，约 66 个文件 | agent/loop 13，session/session 7，agent/inbox 6，assistant/confirmations 5，tool/builtin/bash 4，session/abort 4，cron/injector 4，agent/processor 4，压缩 4 …… |

执行行字段：

| 字段 | 引用 | 说明 |
|---|---|---|
| `SessionExecution` | 156 | question/runtime 38，assistant/requests 9，assistant/control 9，voice/work 7，trajectory/producers 7，question/question 6，question/continuation 6，notifications/events 6，agent/driver 5 …… |
| 执行行的 `generation` | 58 | 回合纪元，本稿不改 |
| 执行行的 `run_id`，runtime 之外 | 19 处，14 个文件 | assistant/revisions:140，assistant/permission_requests:101，assistant/suspended_control:40，assistant/requests:65，video/job_recovery:556，agent/suggestions:83，agent/driver:642、1355，agent/inbox:2289，trajectory/jobs:65，question/legacy:35，sandbox/cache_recovery:54，notifications/events:149、213、216、269、272，session/internal_parts:1078，session/session:611 |
| `lease_until` | 16 | question/runtime 10，notifications/events 3，session/session 1，question/continuation 1，agent/driver 1 |
| `run_generation`、`run_progress`、`run_origin` | 只在 question/runtime | 加上模型和迁移 |

已核实（读代码并用 grep 计数）：上面的表、`run_id` 共享、`start_run` 唯一调用方、写入规则不读 `lease_until`、两套时钟。语音只按 `generation` 连接提问卡片（[work.py:168-182](../../backend/voice/work.py#L168-L182)、[decisions.py:76-80](../../backend/voice/decisions.py#L76-L80)），不读租约字段。

待验证：测试里约 102 次 `start_run(` 调用分布在 30 个文件，其中只有 28 次传了 `driver_lease`，其余在没有 Driver 行的情况下造票据，迁移时要改夹具。gw2 只有一个后端进程，两个 worker 都由 `main.py` 启动（[main.py:260-267](../../backend/main.py#L260-L267)）；轨迹 worker 容器不跑这两个 worker，这一点按代码推断，未在主机上核对。

## 目标与范围

完成后：

- Driver 行是一个运行唯一的租约和唯一的活性判断。只有它续期，只有它的过期触发恢复。
- `session_executions` 只记回合：回合纪元 `generation`、`trace_context`、`resume_pending`、`resume_error`、`next_attempt_at`。不再有 `run_id`、`run_generation`、`lease_until`、`run_origin`、`run_progress`，也没有心跳。
- 每个边界一条 SQL 语句。运行的结束在一个事务里提交。运行死亡后的会话状态只有一个写入方，并且看待答卡片。
- 用户看到的行为不变：提问可以跨重启等待；停止、抢占和删除照旧撤销运行；跨进程的竞争照旧被拒绝。

必须保留：

- 写入规则：运行结束后，它的分离写入者（标题、建议、视频收尾）仍可写到同一回合，回合换了就不能写（`test_auxiliary_ticket_may_outlive_its_run_but_never_its_turn`、`test_title_and_suggestions_may_follow_the_finished_run_but_never_a_new_turn`）。
- 锁顺序 Session → Driver（[driver.py:322-351](../../backend/agent/driver.py#L322-L351)）。
- 维护代际（修复、停止结算、恢复预约）不对应任何回合，照旧只用 Driver 防护。
- 进程内的撤销表 `_revoked` 作为快速路径保留（[runtime.py:108-126](../../backend/question/runtime.py#L108-L126)）。

本次不做：

- 不合并两张表。两张表都是一会话一行，合并只省一次主键查找，却要改 156 处 `SessionExecution` 引用。
- 不合并 `RunRevoked` 和 `LeaseLostError` 两种异常。它们给出不同的用户可见原因，`RunRevoked` 还在 `layers.toml` 的内核公开名单里。
- 不改提问卡片的数据格式，不改 `invalidate_locked` 的触发点。
- 审批持久化是[另一份设计](durable-approvals.md)，在本稿之后实施。

## 方案与取舍

### 数据模型

`agent_driver_states` 新增三列：

| 列 | 类型 | 含义 |
|---|---|---|
| `turn_epoch` | `INTEGER NULL` | 这个运行服务的回合，即开始时 `session_executions.generation` 的值。维护代际为 NULL |
| `run_origin` | `VARCHAR(16) NULL` | `prompt` 或 `question`，从执行行搬来 |
| `run_progress` | `BOOLEAN NOT NULL DEFAULT false` | 运行是否已经发出模型请求或派发过工具，从执行行搬来 |

`session_executions` 删去 `run_id`、`run_generation`、`lease_until`、`run_origin`、`run_progress`，删去索引 `ix_session_executions_lease`。索引 `ix_session_executions_resume (resume_pending, lease_until)` 换成 `(resume_pending, next_attempt_at)`。

`run_origin` 和 `run_progress` 是一次运行的属性，放在运行所在的行上；`run_progress` 搬过去以后，「检查租约」和「标记已有进展」可以合成一条 `UPDATE`。

### 回合纪元怎么得出

回合纪元不是新的计数器，它就是 `session_executions.generation`。`start_run` 在锁住 Session 的同一事务里做完准入检查后，读出 `execution.generation`，写到 Driver 行：

```
UPDATE agent_driver_states
   SET turn_epoch = :generation, run_origin = :origin, run_progress = false
 WHERE session_id = :sid AND user_id = :uid AND run_id = :run_id
   AND generation = :lease_generation AND owner_id = :owner AND phase <> 'idle'
   AND lease_expires_at > now()
```

匹配 0 行就当租约已失。`RunTicket` 的字段不变，取值改为 `(lease.session_id, lease.user_id, turn_epoch, lease.run_id)`。

不变式：Driver 行 `turn_epoch = E` 且未过期时，这个运行服务回合 E。执行行的 `generation` 不再等于 E 时，回合已被取代，运行的下一个边界得到 `RunRevoked("superseded")`。`invalidate_locked` 不再清 `execution.run_id`；它读 Driver 行（已持 Session 锁，再锁 Driver，顺序不变）来记被取代运行的 `run.interrupted`，然后加一。

### 两条规则改成什么

启动规则（模型请求、工具派发、沙箱请求、外部副作用）：

```
Driver 精确匹配 (session, user, run_id, generation, owner, phase <> 'idle', lease_expires_at > 数据库时钟)
AND session_executions.generation = agent_driver_states.turn_epoch
```

用一条语句完成。`RunLease.assert_current(question_ticket=...)` 已经在联合查询里 join 执行行（[driver.py:641-644](../../backend/agent/driver.py#L641-L644)），改为比较 `turn_epoch` 即可。需要标记进展的两个边界（模型请求、工具派发）用 `UPDATE agent_driver_states SET run_progress = true WHERE <同样条件>`，匹配 1 行即通过。沙箱请求只保留 `lease.assert_current()` 一次检查。

写入规则（会话记录、`lock_fenced`、`assert_run_fence_locked`）：

- 运行自己的写入：Driver 精确防护（`_assert_owned_driver_fence_locked`，已存在）加 `execution.generation == ticket.generation`。
- 分离写入者（`AuxiliaryTicket`、运行结束后的视频收尾）：`execution.generation == ticket.generation`，并且 Driver 行的 `run_id` 为空或等于票据的 `run_id`。这就是今天的 `write_verdict`，只把 `execution.run_id` 换成 Driver 的 `run_id`。Driver 释放时清空 `run_id`（[driver.py:805-809](../../backend/agent/driver.py#L805-L809)），语义与今天清空执行行一致。

两份私有的 `_assert_run_fence` 合并成 `agent.driver.assert_run_fence_locked` 一份，9 个调用点改过去。

### 谁判定运行死亡

删去 `question_runtime.heartbeat`、`_extend_lease`、`LEASE_SECONDS`、`recover_expired_runs`、`_recover_expired_run`，以及主循环的 `r.lease_task`。Driver 的监视协程是唯一的续期者，租约失去时它已经会设置 `abort`。

运行死亡只由 `recover_expired_driver_records` 发现。`_recover_expired_run` 的判断搬进 `repair_interrupted_session`，在它的维护代际事务里执行，条件是被恢复记录的 `turn_epoch` 等于执行行的 `generation`：

1. `run_origin == "question"` 且没有 `run_progress`：置 `resume_pending`，答案稍后重投。
2. 否则记 `run.interrupted`；若没有待答卡片，写 `resume_error`。
3. 释放时的会话状态用 `waiting_status(execution, fallback="error")`：有待答卡片就是 `waiting_input`，待续跑就是 `queued`。

`turn_epoch` 为 NULL（维护代际）或与执行行不等（回合已被取代）时，只修尾部，不碰回合状态。这样会话状态只有一个写入方。提问 worker 的 `tick` 去掉 `recover_expired_runs` 这一阶段。

### 运行怎么结束

`finish_run` 并进 Driver 的 `release`，一个事务：锁 Session，锁 Driver，按 `run_origin`/`run_progress` 结算 `resume_pending` 或 `resume_error`，用 `waiting_status` 算会话状态，记运行终态和 `turn.finished`，把 Driver 行置为 `idle`。提交后发布状态，调用 `run_finished`。`_close_run_ticket` 只剩本地清理（上下文、预算、轨迹、contextvar、建议任务），`_close_run_lease` 调这个合并后的释放，失败时照旧 `preserve_for_recovery`。`r.run_finished` 标记不再需要：释放匹配 0 行就是别人已经结束了它。

### 提问怎么跨重启继续

提问卡片的格式和语义不变：`QuestionCheckpoint.generation` 是回合纪元；运行以 `waiting_input` 结束后卡片仍挂在回合上；回答后 `resolve_locked` 置 `resume_pending`；续跑 worker 应用答案并以 `expected_generation` 开新运行。改动的只是「运行是否还活着」从哪里读：

| 地方 | 现在 | 改为 |
|---|---|---|
| 续跑候选（[continuation.py:358-362](../../backend/question/continuation.py#L358-L362)） | `resume_pending` 且 `lease_until` 为空或过期 | `resume_pending` 且 `next_attempt_at` 已到，且不存在活着的 Driver 行（`NOT EXISTS`，用 `_is_live` 同样的条件） |
| `apply_answers`、`expire_questions`、`ask`、`resolve_locked` | `runtime.is_live(execution)` | `driver_live_locked(db, session_id)`：在已持的 Session 锁下读 Driver 行，复用 [`_is_live`](../../backend/agent/driver.py#L193-L197) |
| `start_run` 的重复检查（[runtime.py:557](../../backend/question/runtime.py#L557)） | `is_live` 且代际相同 | 删除。`reserve_run` 已经对活着的 Driver 行抛 `DriverBusyError` |
| 通知守卫 | 执行行的 `run_id`/`lease_until` | Driver 行的 `run_id` 与是否活着；终态守卫改看 Driver `phase == "idle"` |

重启后的完整路径：进程死亡 → Driver 行过期 → 恢复服务修尾部并把会话置为 `waiting_input`（有待答卡片）→ 用户回答 → `resume_pending` → worker 看到没有活着的 Driver 行 → `apply_answers` → `run_loop(expected_generation=E)` 预约新的 Driver 行，`turn_epoch = E`。

### 执行行 `run_id` 的其他读取方

19 处读取都改读 Driver 行。driver:642 是工具边界的联合语句，见上节；其余分三类：

- 「是否有运行在进行」：assistant/revisions:140，assistant/suspended_control:40，video/job_recovery:556，agent/suggestions:83，agent/inbox:2289，sandbox/cache_recovery:54，question/legacy:35，notifications/events:213、272。改成 Driver `phase != "idle"`。今天执行行的 `run_id` 在运行死后、恢复前也非空，Driver 行同样在恢复前保持非空闲，语义一致。
- 「是不是这个运行」：assistant/requests:65，trajectory/jobs:65，notifications/events:149、216、269，agent/driver:1355，session/internal_parts:1078（揭示投影）。改成比较或读取 Driver 的 `run_id`。
- 清理：删除会话时先 `invalidate_locked`，再清执行行的 `run_id` 和 `lease_until`（[session.py:609-612](../../backend/session/session.py#L609-L612)）。后两行直接删去：回合纪元已经前进，被删会话上的运行在下一个边界被拒（`test_deleting_the_session_under_its_run_ends_the_run_as_an_abort`）。assistant/permission_requests:101 随[持久审批](durable-approvals.md)删除，在那之前先改读 Driver。

### 子 Agent、定时任务、语音和 /v1

- 子 Agent（`task`）：子会话有自己的 Driver 行和执行行（[task.py:275](../../backend/tool/builtin/task.py#L275)、[338](../../backend/tool/builtin/task.py#L338)），父运行用 `current_run_fence` 防护派生（[task.py:133-140](../../backend/tool/builtin/task.py#L133-L140)）。结构不变，子会话照旧不能直接提问（[question.py:281](../../backend/question/question.py#L281)）。
- 定时任务：`run_loop(temp_session_id, user_id)` 不带租约（[executor.py:582](../../backend/cron/executor.py#L582)），由 `_open_run` 预约（[loop.py:459](../../backend/agent/loop.py#L459)），路径与普通会话相同。注入器用 `runtime.transaction` 加私有的 `_assert_run_fence`（[injector.py:309-331](../../backend/cron/injector.py#L309-L331)），改用合并后的防护。
- 语音：只按 `generation` 连接卡片，不受影响。
- /v1：发送走 Inbox（[messages.py:196-214](../../backend/api/v1/messages.py#L196-L214)），回答走 `question.reply`。不受影响。

### 备选

| 备选 | 不选的原因 |
|---|---|
| 反过来让执行行成为唯一租约 | Driver 行承载防护令牌、所有者、阶段、停止标记、维护代际和配额续期；维护代际没有回合可挂。`agent.driver` 有 51 处反向导入，改动更大 |
| 两张表合成一行 | 见「本次不做」 |
| 保留两列，读时从 Driver 推导 `lease_until` | 概念仍是两份，读取方仍要知道哪份是真的 |

### 实施步骤

每一步单独成 PR，合入前 `make check-kernel`、`tests/replay` 和下面的围栏测试全绿。

| 步 | 内容 | 迁移 | 发布 |
|---|---|---|---|
| 1 | 迁移 A：Driver 加三列并回填（`phase <> 'idle'` 且 `driver.run_id = execution.run_id` 的行，从执行行抄 `run_generation`、`run_origin`、`run_progress`），加 `(resume_pending, next_attempt_at)` 索引。`start_run` 和两个进展边界同时写两边。`db/base.py` 的桌面 SQLite 增列表（[base.py:588](../../backend/db/base.py#L588)）和就绪表（[base.py:859](../../backend/db/base.py#L859)）同步加列。行为不变 | 加列、加索引 | A |
| 2 | 读取方改读 Driver：`driver_live_locked` 替换 `is_live`，续跑候选、通知守卫、上一节的 19 处读取、联合语句改比较 `turn_epoch`。执行行的旧列照写，不再读 | 无 | B |
| 3 | 删心跳：Driver 续期事务顺带把 `execution.lease_until` 写成 `lease_expires_at`、把 `run_id`/`run_generation` 写成当前值，释放时清空，只为让旧版本进程读到正确的活性（见下节）。删 `heartbeat`、`_extend_lease`、`r.lease_task` | 无 | B |
| 4 | 合并收尾与恢复：`finish_run` 并入 `release`，`_recover_expired_run` 并入 `repair_interrupted_session`，删 `recover_expired_runs`。合并两份 `_assert_run_fence`。沙箱请求只查一次。按实测降低 SQL 预算 | 无 | B |
| 5 | 停止镜像写入；迁移 C 删执行行五列和两个旧索引。就绪表在 B 中已去掉这五列 | 删列、删索引 | C，至少比 B 晚一个发布。蓝绿切换时删列要再晚一个发布，见下节 |

步骤 2 到 4 可以分 PR 合入 v2，一起随 B 发布。

### 新旧版本混用

gw2 现在是单实例停机切换，切换前要求活跃执行租约为 0（[部署说明](../DEPLOY.md#发布可用性要求)），所以通常不会有两个版本的进程同时运行。部署说明也写了将来改蓝绿切换，到那时会短暂重叠，所以每个发布都按可以重叠设计：

| 同时运行 | 情况 | 处理 |
|---|---|---|
| A 与上一版 | 上一版不知道新列，A 两边都写 | 无风险 |
| B 与 A 或上一版 | 旧进程用 `lease_until` 判断活性。若 B 不写它，旧进程会把 B 的活运行当成死的，`apply_answers` 会在活运行底下写答案 | 步骤 3 的镜像写入：B 在开始、续期、释放时维护旧列。旧进程的 `recover_expired_runs` 只会看到真过期的行 |
| B 恢复由上一版开始的运行 | 这种 Driver 行 `turn_epoch` 为空 | 迁移 A 回填了迁移时活着的运行；切换要求租约为 0。仍为空的非维护行按「回合已被取代」处理：只修尾部，不重投答案，用户看到中断提示 |
| C 与 B | B 不读旧列，但还在镜像写入；删列后 B 的写入会失败 | 停机切换时，C 的迁移在 B 停下之后才执行，可以同一个发布。蓝绿切换时先发「停止镜像写入」，下一个发布再删列 |

### 回退

- 回退信号：围栏测试或回放失败；线上出现同一会话两个运行的轨迹（同一 `turn_id` 下两个 `run.started` 而中间没有终态）；`waiting_input` 会话在回答后长期不续跑；`run.interrupted` 计数突增。
- B 退到 A：A 读旧列，B 一直在镜像写入，直接换镜像。
- C 退到 B：先用 C 的镜像执行 `alembic downgrade` 到迁移 C 之前，旧列以可空形式加回，值为空，等价于「没有运行」；因为切换时租约为 0，这是正确状态。再换回 B 的镜像。
- 退到迁移 A 之前：同样先用新镜像降级。旧镜像启动时执行 `alembic upgrade head`（[Dockerfile:45](../../backend/Dockerfile#L45)），遇到它不认识的版本号会报错退出，所以不能只改镜像标签。这一点按启动命令推断，没有实测。

## 验收

| 场景 | 起始条件与操作 | 可观察结果 | 定向测试或验证方法 |
|---|---|---|---|
| 两个后端争同一会话 | 两个进程同时对同一会话 `reserve_run`；或者一个进程的运行租约过期，另一个进程接管 | 只有一个运行开始；旧运行的下一个边界被拒绝，它的写入不落库 | 现有 `test_agent_driver.py::test_stale_release_cannot_clear_takeover_generation`、`test_fenced_sqlite_write_blocks_takeover_until_commit`、`test_durable_questions.py::test_two_workers_claim_one_resume_and_quota_keeps_answer_queued`。新增：两个进程的循环夹具里接管后，旧运行的模型请求和工具派发都在一条语句内被拒绝 |
| 步骤之间崩溃 | 在开始运行、提问提交、`release` 之前各杀一次进程 | 恢复后只有一个终态事实；有待答卡片时会话是 `waiting_input`，否则是 `error` 并带 `resume_error` | 现有 `test_kernel_process_death.py`、`test_run_finish_once.py`、`test_durable_questions.py::test_expired_pre_start_claim_redelivers_but_progress_is_not_replayed`（改为经 Driver 恢复）。新增：带待答提问的运行崩溃后，两条恢复路径合并后最终状态固定为 `waiting_input` |
| 重启后回答提问 | 运行以提问等待结束，重启进程，再回答 | 新运行以同一回合纪元开始，模型看到答案，没有第二张卡片 | 现有 `test_new_worker_recovers_committed_answer`、`test_complete_loop_releases_wait_and_new_worker_continues_with_answer`、回放 `question_round_trip.json`。新增：续跑候选查询在 Driver 行活着时跳过该会话 |
| 工具执行中按停止 | 工具正在执行时调用停止接口 | 回合纪元加一；工具后续写入被拒；停止维护代际按 `aborted` 结算领取；只有一个终态事实 | 现有 `test_run_fencing_execution.py::test_stop_then_lease_expiry_keeps_the_session_usable_and_every_sweep_running`、`test_stop_then_immediate_send_runs_the_new_turn_untouched_by_the_stopped_run`、`test_run_fencing_boundaries.py::test_revoked_run_ends_as_an_abort_with_its_tool_recorded_cancelled` |
| 子 Agent 树 | 父运行派生子 Agent 后被另一个进程撤销 | 子运行在界限内停止；父被取代后不再派生 | 现有 `test_run_fencing_delegation.py::test_parent_revoked_by_another_worker_stops_its_subagent_within_the_bound`、`test_parent_superseded_elsewhere_spawns_no_subagent` |
| 租约转移后的沙箱写入 | 运行 A 的租约被接管，A 的工具随后发沙箱请求 | 请求在发出前被拒绝；停止命令仍可发出 | 新增：`sandbox/client.py` 的 `_authorize_request` 在租约转移后抛 `LeaseLostError`，且只执行一条检查语句；`stops_command` 请求照旧放行 |
| 定时任务 | 定时执行超时、被撤销的运行冲刷结果 | 运行被中断并释放租约；被撤销的运行不消费定时结果 | 现有 `test_cron_timeout_interrupts_the_run_and_releases_its_lease`、`test_revoked_run_flush_consumes_no_cron_result`、`test_cron_injection_commits_messages_and_consumption_together_with_recording_off` |
| /v1 运行 | 合作方发消息、运行中提问、经 /v1 回答 | 与 Web 相同的续跑；问题部分照旧出现在 /v1 消息里 | 新增：/v1 发送 → 提问 → `POST /v1/sessions/{id}/questions/{qid}` 回答 → 续跑完成的端到端用例 |
| 分离写入者 | 运行结束后标题、建议、视频收尾写入；新回合开始后再写 | 前者成功，后者被拒 | 现有 `test_run_fencing_api.py::test_auxiliary_ticket_may_outlive_its_run_but_never_its_turn`、`test_run_fencing_boundaries.py::test_title_and_suggestions_may_follow_the_finished_run_but_never_a_new_turn`、`test_run_fencing_writes.py::test_detached_video_finalization_attaches_after_finish_but_not_after_supersession` |
| 单语句边界 | 一次模型请求、一次工具派发 | 各一条围栏语句 | 改写 `test_run_fencing_api.py::test_lease_check_is_one_statement_and_classifies_refusals`；删除 `test_heartbeat_extends_the_lease_and_stops_a_run_superseded_elsewhere`，改成 Driver 监视协程的同名场景 |
| 混用与迁移 | 迁移 A 前后各一个进程；回填后 B 恢复上一版开始的运行 | 上一版进程不把 B 的活运行当死；回填行正常恢复 | 新增：在 PostgreSQL 上跑迁移 A 的升级与降级；用镜像写入夹具验证旧版 `is_live` 的判断 |

全部通过 `make check-kernel`（含 `tests/replay`、进程死亡、SQL 预算、依赖方向）。全部 `tests/unit/test_run_fencing_*.py`、`test_durable_questions.py`、`test_durable_question_failures.py`、`test_agent_driver.py`、`test_agent_recovery*.py`、`test_run_finish_once.py`。按 SQL 预算测试的说明，把节省下的语句数写回 `BUDGET`。

## 交付与文档去向

- 迁移 A 和 C 分两个发布。C 的前提是 B 已在所有环境替换完毕。
- 交付时更新[内核架构](../architecture.md#事务与恢复)「事务与恢复」一节：运行只有 Driver 租约，执行行只记回合。更新[插件契约](../kernel-refactor/plugin-interfaces.md)里提到票据和租约的段落。
- `backend/layers.toml` 的内核公开名单里 `question.runtime` 仍导出 `RunRevoked`、`assert_current`、`after_commit`；`assert_current` 的实现改为委托 Driver。反向导入基线里 `question.runtime` 的 20 处随实现迁移重算。
- 实际提交、验证环境和结果在实施时填入本节。
- 步骤 1（迁移 A 与双写），基于 `v2@07d77519`，未发布：
  - 迁移 `rl7c4e1a9d35` 加三列和索引 `ix_session_executions_resume_due`，回填只取 `phase <> 'idle'` 且 `run_id`、`user_id` 都与执行行相同的行；降级删列删索引，执行行仍有全部值。桌面版在 `db/base.py` 的增列表加列，加列时做同样的回填；就绪表要求三列。
  - `start_run` 在准入事务里调用 `RunLease.bind_turn_locked`，按精确租约条件写 `turn_epoch`、`run_origin` 并清 `run_progress`，匹配 0 行抛 `LeaseLostError`，整个准入回滚。准入前原有的 `driver_lease.assert_current()` 保留，所以每回合多 1 条语句：SQL 预算从 189/298/228/338 调到 190/299/229/339，提交数不变。
  - 两个进展边界把紧挨着的那次 Driver 检查改成同条件的 `UPDATE ... SET run_progress = true`，语句数不变：模型请求是 `RunLease.assert_current(progress=True)`，工具派发是 `ToolContext.assert_run_current(progress=True)` 走的联合语句。联合语句把执行行的启动规则从外连接改成 `EXISTS`（`question.runtime.start_fence`），读和写用同一组条件；不匹配时照旧用 `runtime.assert_current("tool")` 区分撤销原因。监视协程不在时，续期顺带标记。三种预约和 `release` 把三列清空；`preserve_for_recovery` 与过期回收保留它们。
  - 验证：`tests/unit/test_run_lease_facts.py`（迁移往返与回填、就绪表、桌面加列、开始、两个边界经真实 `run_loop`、单语句、维护预约、释放）和验收一节列出的围栏测试，SQLite 与 PostgreSQL 16（`OBX_QUESTION_TEST_DATABASE_URL`）各跑一遍；PostgreSQL 16 上 `alembic upgrade heads`、降到 `mr6d2b9e4a17`、带一条活运行和一条维护代际再升级，回填只命中活运行。「带待答提问的运行崩溃后」的用例记录了现状：先跑 Driver 恢复停在 `waiting_input`，先跑提问恢复停在 `error`；步骤 4 之后两种顺序都应是 `waiting_input`，届时改这个用例的期望。
- 步骤 2（读取方改读 Driver），基于重构 2 的分支 `refactor/5r-step-phase-values@5c19c0fc`（含 `v2@86988ffe`），未发布：
  - `agent.driver` 新增 `DriverHold`、`driver_hold_locked`、`driver_live_locked` 和多会话语句用的 `live_driver`，条件与 `_is_live` 相同。写入规则和启动规则改读 Driver：`write_verdict(turn, serving_run_id, ticket)`、`start_verdict(turn, hold, ticket)`；`write_fence` 改为「没有服务回合的别的运行持有 Driver 行」。`is_live`、`owns`、`start_fence` 删除。
  - 工具边界的联合语句比较 `turn_epoch` 与执行行的 `generation`，并在同一条语句里带回当前回合，拒绝时不再开第二条语句区分原因。
  - `start_run` 必须带 Driver 租约，重复检查删除（`reserve_run` 对活着的 Driver 行已抛 `DriverBusyError`）。测试经 `tests/support/runs.py` 先预约租约再开始运行。
  - `finish_run` 用一条 `UPDATE agent_driver_states SET turn_epoch = NULL ... RETURNING run_origin, run_progress` 判定并取得运行事实，所以结束与释放之间的取代不会再记一次中断；租约被 `preserve_for_recovery` 保存、恢复尚未接手时，仍由运行自己结算。每回合多 1 条语句，SQL 预算 190/299/229/339 → 191/300/230/340，提交数不变，步骤 4 并入 `release` 后去掉。
  - 「是不是这个运行」的读取方同时比较 `turn_epoch` 与执行行 `generation`：被取代的运行停下之前仍持有 Driver 行（通知守卫、轨迹迟到结果）。
  - 执行行旧列照写（开始、心跳、两个进展边界、结束和取代时清空）。只剩 `_recover_expired_run` 读它们，Driver 行活着时跳过。
  - 验证：新增 `test_run_lease_facts.py::test_the_resume_sweep_skips_an_answered_session_while_its_driver_row_is_live`；改写 `test_run_fencing_api.py` 的规则表用例、`test_dispatch_freshness.py` 的联合边界用例（运行和过期改在 Driver 行上制造）。其余用例只改为经 Driver 租约开始运行。
- 步骤 3（删心跳），同一分支，合入 `v2@d426fb5e` 之后，未发布：
  - 删去 `question.runtime.heartbeat`、`_extend_lease`、`LEASE_SECONDS` 和主循环的 `r.lease_task`（`_Run` 槽位 40 → 39）。Driver 的监视协程是唯一的续期者。
  - 镜像写入：`bind_turn_locked` 返回租约到期时间，`start_run` 把它写进 `execution.lease_until`；`RunLease.renew` 在同一事务里把 `run_id`、`run_generation`、`lease_until`、`run_progress` 写到 `turn_epoch` 对应的执行行（`_mirror_turn_locked`）；结束与取代照旧清空。上一版进程据此判断活性，只会恢复真过期的行。`run_progress` 的镜像随续期更新，最多晚一个续期间隔（10 秒）。
  - 续期时执行行已不在 `turn_epoch` 这一回合，就撤销运行并设置 `abort`：另一个进程取代了回合时，运行不经过边界也在一个续期间隔内停下，这是原心跳承担的界限。
  - 验证：`test_heartbeat_extends_the_lease_and_stops_a_run_superseded_elsewhere` 改成 Driver 监视协程的同名场景 `test_driver_monitor_extends_the_lease_and_stops_a_run_superseded_elsewhere`，同时检查镜像；子 Agent 界限用例和续期失败用例改由监视协程驱动。SQL 预算不变（心跳的第一次续期在 20 秒后，预算场景里不出现）。
- 步骤 4（合并收尾与恢复），同一分支，未发布：
  - `finish_run` 并入 `RunLease.release(ending=RunEnd(...))`：一个事务锁 Session，再锁住并读出 Driver 行上这个运行的 `turn_epoch`、`run_origin`、`run_progress`，按精确租约条件释放；匹配 1 行时由 `question.runtime.settle_run_locked` 结算续跑或错误、会话状态、运行终态和 `turn.finished`，并清执行行的镜像。提交后发布写入的状态，结束的运行再告知 `RunFinished`。匹配 0 行就是别人已经结束了它，回合由新所有者或恢复结算。`preserve_for_recovery(ending=...)` 同样结算，并把标记上的 `turn_epoch` 清空，恢复只修尾部；不带 `ending` 的保存留下事实，由恢复结算。
  - 主循环：`_finalize_run`、撤销、出错、取消和拒绝输入各自用带 `ending` 的释放或保存结束运行；`_close_run_ticket` 只剩本地清理，`r.run_finished` 删除（`_Run` 槽位 39 → 38）；`_close_run_lease` 的兜底释放带同一个 `ending`，未撤销时按错误结算，释放失败照旧 `preserve_for_recovery`。
  - 恢复：`question.runtime.recover_turn_locked` 在 `repair_interrupted_session` 修尾部的事务里，按被接管记录的事实（`RecoveredDriver` 新增 `turn_epoch`、`run_origin`、`run_progress`，快照和 `DriverRecoveryRequiredError` 都带上）结算：答案还没被用过就置 `resume_pending`，否则记 `run.interrupted`、没有待答卡片时写 `resume_error`；维护代际按 `waiting_status(fallback="error")` 释放，提交后补发错误帧和 `RunFinished`。`turn_epoch` 为空或回合已被取代时只修尾部。删去 `recover_expired_runs`、`_recover_expired_run`、`_execution_lease_live`、`finish_run`、`still_current`、`_serves_turn`，提问 worker 的 `tick` 去掉 lease recovery 阶段（#360 的 `_retry_later` 保留）。
  - 两份私有 `_assert_run_fence`（`session/session.py`、`session/internal_parts.py`）并进 `agent.driver.assert_run_fence_locked(db, run_fence, *, user_id, session_id=None, session_locked=False)`，全部调用点（含 `event_append`、`cron/injector`、`sandbox/assets`）改过去。它加进 `layers.toml` 的内核公开名单，反向导入基线 551 → 544 条。
  - 边界：`question.runtime.assert_current` 委托运行自己的租约，同一条语句判租约和回合；`check_start` 只给不持这个租约的上下文。每步开始少一次租约检查，模型请求一条语句，沙箱请求只用 `lease.assert_tool_current()`，租约转移后抛 `LeaseLostError`。执行行的 `run_progress` 镜像不再由边界写，随续期更新，最多晚一个续期间隔（见步骤 3）。
  - SQL 预算 191/51、300/88、230/59、340/97 → 184/46、291/81、223/54、331/90（文本回合少 7 条语句、5 次提交，工具回合少 9 条、7 次）。
  - 验证：新增 `test_run_lease_facts.py::test_a_run_that_dies_waiting_on_its_question_rests_waiting_input`（两种恢复顺序都停在 `waiting_input`，替换步骤 1 记录现状的用例）、`test_run_fencing_api.py::test_a_takeover_refuses_the_old_runs_request_and_dispatch_in_one_statement_each`、`test_a_sandbox_request_after_the_lease_moved_makes_one_check_and_a_stop_still_goes`、`test_v1_routes.py::test_a_question_a_v1_turn_asks_is_answered_over_v1_and_its_turn_resumes`；`test_run_finish_once.py` 改为数 `settle_run_locked`，结算失败的用例改成「释放回滚、租约留作恢复标记、恢复结算回合」。续跑候选在 Driver 行活着时跳过的用例是步骤 2 的。`test_run_fencing_execution.py` 里「残留镜像由恢复释放」的用例改成 `test_a_poisoned_mirror_is_ignored_by_recovery_and_cleared_quietly_by_new_input`：本版没有读取方，残留的执行行镜像由下一次开始或新输入覆盖。验收一节列出的围栏测试，加上 `test_dispatch_freshness.py`、`test_kernel_process_death.py`、`test_v1_routes.py`，在 SQLite 和 PostgreSQL 16.14（`OBX_QUESTION_TEST_DATABASE_URL`）上各跑一遍，PostgreSQL 上 283 项通过；`make check-kernel` 通过。

已定（2026-12-08，按「自主决定」的授权）：

| 问题 | 决定 | 理由 |
|---|---|---|
| A 和 B 是否同一次发布 | 步骤 1 到 4 按上表分 PR 合入 v2。gw2 仍是停机切换且租约为 0 时，A 和 B 同次发布；届时若已改蓝绿，A 先发，B 至少晚一个发布 | 上一节已说明 A 与上一版、B 与 A 都能重叠运行，所以实施不必等运维先定切换方式 |
| `run_progress` 放 Driver 行还是留在执行行 | 放 Driver 行 | 进展检查和标记合成一条语句，每个进展边界少一次往返，也只剩一处写入方 |
| 迁移 C 等多久 | 第 6 批做到步骤 4。步骤 5（停止镜像写入、迁移 C）记为「已搁置」 | 删列要等所有环境（gw2、开发机、桌面版）都跑过 B，镜像写入也要留到那时，旧进程才能判断活性。重启条件：运维确认这一点后，单开一个 PR 做步骤 5 |

### 已知缺口与修复

步骤 2 到 4 合入 v2（#363）时留下四个缺口，在分支 `refactor/run-lease-gaps`（基于 `v2@32915e5f`，含 #366 的持久审批）逐个修复，经 PR #369 合入 v2，未发布：

1. **死在开始与运行阶段之间的运行没有终态。** 运行在 `start_run` 之后、进入 `running` 之前死去，标记停在 `reserved`，恢复重放提示词时接管清掉了它的事实，它的 `run.started` 再没有终态，「同一回合两次 `run.started` 之间没有终态」的回滚信号会误报。修复失败、结算死去运行已写下的回答时也一样。现在接管（`reserve_recovered_run`）清事实之前，在同一事务里由 `question.runtime.end_expired_run_locked` 记一次 `run.interrupted` 并清执行行镜像；`recover_turn_locked` 只结算回合，提交后仍撤销本地运行。修复失败时运行已结束，维护标记照旧留给下一轮。恢复路径上随运行结束的审批卡片，其 `permission.expired`、`question.cancelled` 因此排在 `run.interrupted` 之后。提交 `ea5b39f0`，用例 `test_run_lease_facts.py::test_a_run_that_dies_before_its_running_phase_ends_once_before_its_replay`；`test_run_fencing_execution.py::test_recovery_isolates_a_failing_candidate` 改为断言失败候选的运行已结束、标记仍在。
2. **出错路径上运行终态先于它自己的步骤事实。** 释放或保存在提交时记运行终态，主循环却在其后的 `_close_run_ticket` 里才给没结束的步骤记 `step.finished`。现在 `_run_end` 在交给释放或保存之前先记这些步骤，运行终态总在它的步骤和工具事实之后（工具调度器在错误到达运行前已收齐进行中的工具）。撤销路径上这类步骤的状态由 `failed` 变为 `cancelled`：以前记录时 `release` 已清掉 abort。提交 `51f6dc84`，用例 `test_run_fencing_execution.py::test_a_run_ended_by_an_error_records_its_end_after_its_step_and_tool_facts`（出错与取消两种）。
3. **cron 注入的围栏重复锁 Session。** `cron/injector.py` 在 `runtime.transaction` 已锁住 Session 的事务里调用 `assert_run_fence_locked` 时没有传 `session_locked=True`，又锁了一次。提交 `0284c788`，用例 `test_run_fencing_delegation.py::test_an_in_run_cron_flush_locks_the_session_once` 数注入事务里的 Session 读取，修复前 2 条、修复后 1 条。
4. **`test_full_history.py` 偶发失败。** 内存测试库的所有会话共用一个连接（`StaticPool`），租约监视协程的轮询事务在主循环 flush 还有语句未结束时提交，SQLite 拒绝提交，监视协程当作丢失租约，运行在模型请求前停下。生产不受影响（文件库用连接池，PostgreSQL 各有连接）。用例改用文件库并把轮询间隔调到 5 毫秒，让轮询每次都落进主循环的事务：共用连接时每次失败，文件库上每次通过。提交 `2e79c6e4`，只改测试。

回放语料没有变化，SQL 预算仍是 184/46、291/81、223/54、331/90。验证在合入 `v2@b20da76a` 之后的结果上：运行租约事实、运行只结束一次、进程死亡、持久提问与审批、运行围栏（api、execution、boundaries、delegation、writes、jobs）、cron、运行与步骤的轨迹生产者、`test_full_history.py` 和回放用例在 SQLite 上 656 项通过；验收一节的围栏测试加上 Driver、恢复、`test_dispatch_freshness.py`、`test_v1_routes.py` 在 PostgreSQL 16.14 上 287 项通过；`make check-kernel` 通过。
