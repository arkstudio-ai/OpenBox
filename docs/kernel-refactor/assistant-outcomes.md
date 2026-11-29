# 助理搬出内核（三）：带类型的结局、Task 挂起检查、选 agent 和再走一步（2026-11-29）

依据：`docs/kernel-refactor/assistant-probe.md` 第 (i)、(ii) 节和"对接口清单的建议"第 1、2、3 条；`docs/KERNEL_DSH_COMPARISON_20261128.md` 9.1（助理那一行：32 个异常类型、2 个替内核做选择的名字、8 个共享类型）和第 16 节；`docs/PERSONAL_ASSISTANT_DESIGN.md` 5.2（暂停要拦住所有自动执行的入口）、8.5（先锁执行会话再锁任务）、9.2（锁竞争要在 PostgreSQL 上验证）。

分支 `worktree-agent-a010bd51974bac0b8`，从 `main@a71883bf` 开出。和另外两个代理并行：提问与审批（`question/**`、Inbox 的续跑路径）和会话类型（`kind == "assistant"` 的分支）。没有推送，没有部署，没有改数据库结构，没有新增 `agent_tuning` 开关（这一组改动不打算改变任何行为）。

## 结果

- 内核对 `assistant` 的 import：131 条 → 101 条；内核对上层的 import：192 → 162，少的 30 条全是 `assistant`。逐文件见文末。
- 这一组负责的文件里不再出现助理的异常类型，只剩 `loop._resolve_step_agent` 里回合预算启动的那一支（`kind == "assistant"`，会话类型那一组）。内核里其余的都在另外两组的文件里：`agent/inbox.py` 3 处（受理时抛 `ASSISTANT_LINK_CHANGED`、续跑路径两处判断 `TaskSchedulingHeld`），`question/question.py`、`question/continuation.py`、`permission/permission.py` 各 1–2 处。改法都是第 1 节的 `refused` / `outcome_of`。
- 挂起检查的七个内核调用点（加上一轮已改的工具体）都经注册的 `HoldCheck`；在调用方事务里的三个点，`db`、加锁顺序和豁免的恢复命令都和原来一样，PostgreSQL 上用 `FOR UPDATE` 核对过。
- `reserve_run` 的 `assistant_resume_command_id`、`require_unlinked` 两个助理专用参数换成了透传的 `claims`。
- 选 agent（`assistant.plans.agent_for_turn`）和再走一步（`assistant.follow_through`）成了注册的策略。
- `ResourceFence` 搬进内核（`agent/resource_fence.py`），助理原样再导出。
- `make check-kernel` 每个提交后都是 25 项通过：依赖方向、SQL 门槛（`BUDGET` 没动）、回放逐字节相同。

## 提交

| 提交 | 内容 |
|---|---|
| `f4237541` | 先钉住现状：每个捕获助理异常的内核调用点、在事务里的挂起检查的事务和语句顺序、释放时的参与者、选 agent 和再走一步。这些测试在改动前的代码上全部通过 |
| `a4ee00a6` | `agent/extensions.py` 加五个接口和调用入口；`AssistantPlugin` 各注册一个。内核还没有调用它们 |
| `930b1501` | 异常的调用点改问分类器 |
| `7c6a52fe` | 挂起检查改走 `HoldCheck`；`reserve_run(claims=...)`；预留、接管、释放的参与者 |
| `37dffbae` | 选 agent 和再走一步改问注册的策略 |
| `b11bf5ba` | `ResourceFence` 搬进内核 |
| `7b28325b` | 挂起点的测试也能在 PostgreSQL 上跑，并核对行锁 |
| `028408c8`、`424e9909` | 先钉住、再改工具执行前的两处"作为工具结果还给模型" |
| `9ca92416` | 新入口的 import 挪到 `loop`、`driver`、`processor` 的顶部（不改行为） |
| 最后一个 | 本说明，`plugin-interfaces.md` 一节，`backend/AGENTS.md` 四行 |

## 1. 结局

### 词汇

```python
class Outcome(StrEnum):
    ABORT = "abort"          # 工作被挂起（Task 暂停、取消、不可用）：停止派发，进行中的按中止收尾，留待恢复
    END_TURN = "end_turn"    # 本轮的上限用完（回合预算、截止时间）：立刻停，由循环把这一轮结算为失败
    FAIL_TURN = "fail_turn"  # 本轮的输入已经无效（审过的计划变了）：把这一轮关成失败，恢复不重试
    FAIL_STEP = "fail_step"  # 这次请求或调用被拒：调用点用拒绝的代码和消息收掉它手上的事

REFUSALS = {ABORT, FAIL_TURN, FAIL_STEP}   # "在自己这里收尾"的调用点一视同仁处理的三种；END_TURN 永远交给循环
```

`Refusal(outcome, code, message, plugin, title, not_started, started)` 是内核读到的一个异常。`title`、`not_started`、`started` 只给被拦下的工具调用用：卡片标题，以及工具体没开始、已开始时的错误文字（默认都是 `message`）。

内核自己拒绝一次请求时抛 `StepRefused(code, message)`，结局固定是 `FAIL_STEP`，不经任何插件。原来内核在两处直接抛助理的 `AssistantError`：请求上下文在压缩后仍然超限（`COMPACTION_FAILED`），助理执行模式在派发前变了（`ASSISTANT_CONTEXT_MODE_CHANGED`）。两处都只在单候选请求时抛，抛出后被同一函数的 `except` 收成 `candidate_error`，所以换成内核类型后结果不变。

`OutcomeClassifier.classify(error) -> Refusal | None`：注册顺序，第一个非 None 生效；不抛异常、不做 I/O（它在异常处理里运行）。调用点用三个函数：`refusal_of`（完整的 `Refusal`）、`outcome_of`（只要结局）、`refused`（只在结局属于 `REFUSALS` 时返回）。

### 助理的异常是什么结局

| 异常 | 结局 | 代码 | 工具卡 |
|---|---|---|---|
| `TaskSchedulingHeld` | ABORT | `ASSISTANT_TASK_HELD` | 标题 `Task scheduling held`；没开始 `Task paused before dispatch.`；已开始 `Task paused during this tool; verify its outcome.` |
| `AssistantBudgetExceeded` | END_TURN | `ASSISTANT_TURN_BUDGET` | 标题 `Assistant budget exhausted`；错误就是消息 |
| `PlanReviewChanged` | FAIL_TURN | `ASSISTANT_PLAN_CHANGED` | — |
| 其他 `AssistantError`（含 `sandbox.privacy.PrivateRuntimeUnavailable`） | FAIL_STEP | 异常的 `code` | — |
| 内核的 `StepRefused` | FAIL_STEP | 抛出时给的 | — |
| 其他异常 | 无 | — | — |

### 每个调用点怎样落实每种结局

这张表就是 `tests/unit/test_assistant_outcomes.py`（以及 `test_assistant_compaction.py`、`test_assistant_attachment_recovery.py` 新加的用例）钉住的东西；每个用例对五种异常（挂起、预算、计划变了、其他拒绝、非插件异常）各跑一次。"抛出"指异常原样往上走。

| # | 调用点 | ABORT | END_TURN | FAIL_TURN | FAIL_STEP | 无结局 |
|---|---|---|---|---|---|---|
| 1 | `loop._run_provider_attempts`（`provider_retry.run_provider_attempts` 的 `stop_for`） | 置 abort，步骤结果 (CONTINUE, aborted) | 步骤结果 (ERROR, 消息) | 抛出 | 抛出 | 抛出 |
| 2 | `processor.process_step` | 置 abort，finish 记 aborted，步骤照常收尾 | `_on_step_error` | 同左 | 同左 | 同左（撤销、失去租约、上下文溢出另有处理） |
| 3 | `processor._prepare_tool_call`（`prepare_execute`） | 卡片关闭，`not_started`，置 abort | 同左，预算的文字 | 抛出（变成步骤错误） | 同左 | 同左 |
| 4 | `processor` 的分派（`dispatch_execute`） | 卡片关闭，工具体开始过就是 `unknown`，置 abort | 同左 | 分派前：抛出；工具体里：由 `hooks` 变成这次工具的报错 | 同左 | 同左 |
| 5 | `loop.run_loop` | `_on_run_error`（留给恢复） | 同左 | `_on_turn_failed`：补一个失败步骤，Inbox 记 error，会话置 ERROR，不留给恢复 | `_on_run_error` | 同左 |
| 6 | `loop._before_provider_attempt`（请求计入回合预算） | 单候选：`candidate_error`；否则抛出 | 抛出（随后在第 1 行变成 ERROR） | 同 ABORT | 同 ABORT | 抛出 |
| 7 | `loop._prepare_provider_attempt`（冻结请求） | 同第 6 行 | 同第 6 行 | 同第 6 行 | 同第 6 行 | 抛出 |
| 8 | `loop._report_candidate_identity` | None（不复用请求字节） | 抛出 | None | None | 抛出 |
| 9 | `loop._start_run`（准备沙箱） | 无沙箱，`RESOURCE_PREPARATION_UNAVAILABLE`，对话照常 | 抛出 | 同 ABORT | 同 ABORT（`PrivateRuntimeUnavailable` 在前面单独处理） | `EffectLedgerError` 同 ABORT，其余抛出 |
| 10 | `loop._record_step_reply`（提交结束状态前最后查一次预算） | 抛出 | 吞掉（错误已记在 `main_budget.error`，紧接着读） | 抛出 | 抛出 | 抛出 |
| 11 | `compaction._summary_stream`（摘要请求计入回合预算） | 抛出 | `CompactionInterrupted` | 抛出 | 抛出 | 抛出 |
| 12 | `compaction` 提交替换 | 摘要被拒，历史不变，返回 stop | 抛出 | 同 ABORT | 同 ABORT | 区间漂移、不够紧凑同 ABORT，其余抛出 |
| 13 | `recovery.resume_reserved_prompts` | 记为无效，留给尾部修复 | 抛出 | 抛出 | 抛出 | `LookupError` 同 ABORT，其余抛出 |
| 14 | `recovery.resume_claimable_subagent_activations` | 放弃认领，等过期恢复 | 抛出 | 抛出 | 抛出 | busy、待恢复、`LookupError` 同 ABORT |
| 15 | `recovery.resume_unbound_task_children` | 跳过 | 抛出 | 抛出 | 抛出 | busy、`LookupError` 同 ABORT |
| 16 | `attachment_delivery.deliver_unclaimed_attachments` | 抛出，不花投递次数 | 记一次投递失败 | 同左 | 同左 | 同左 |
| 17 | `hooks.ToolHooks._admit_call`（`authorize_assistant_tool`） | 工具结果 `Assistant action unavailable`，`error_code` 是代码 | 抛出 | 同 ABORT | 同 ABORT | 抛出 |
| 18 | `hooks` 的桌面准备（`prepare_desktop_tool`） | 工具结果 `Desktop operation unavailable` | 抛出 | 同 ABORT | 同 ABORT | `EffectLedgerError` 同 ABORT；`ValidationError` 跳过；其余抛出 |
| 19 | `tool/batch.py`、`hooks` 的两处通用捕获 | 上一轮已改用注册的类型（`ToolGuard.propagates` → `tool_control_exceptions()`），这一轮没动 | | | | |

### 为什么这样定

- **结局按异常类型声明，按调用点落实。** 试探的提议是"抛出的一方在抛出时说明结局"，改成抛内核的 `KernelRefusal`。但助理的这几个类型在内核外还有十几处使用者：`main.py` 把 `TaskSchedulingHeld` 映射成 409，`api/sessions.py`、`sandbox/assets.py`、`sandbox/runtime_operation.py` 都按它分支，11 个测试文件 `pytest.raises(TaskSchedulingHeld)`。换类型就要改这些地方，还改了异常的继承关系。所以保留插件自己的类型，由插件注册的分类器声明每个类型的结局；内核按调用点维护上面那张表。
- **没有 `TOOL_RESULT` 这个结局，多了 `FAIL_TURN`。** 同一个 `AssistantError` 在请求准入时是"关闭这一步"，在 `authorize_assistant_tool` 时是"作为工具结果还给模型"（试探第 (ii) 节）。不改助理代码，抛出方说不出这个区别，区别在调用点：第 17、18 行就是工具执行前的调用点落实 `REFUSALS` 的方式。反过来，`PlanReviewChanged` 和回合预算虽然都"结束这一轮"，在第 1、5 行以及所有"在自己这里收尾"的调用点（第 6–9、12、17、18 行）处理都不一样：预算要一直传到循环去结算，计划变了在局部被当作拒绝。合成一个结局就得改行为，所以分成两个。
- **`REFUSALS` 不含 `END_TURN`。** 原来的捕获写的是 `except AssistantError`，回合预算的异常不是它的子类，所以从没被这些地方吞掉。现在把这条写成规则：在自己这里收尾的调用点从不吸收 END_TURN。
- **`except` 写成 `except Exception` 加一次判断。** 不是结局里的异常在判断后原样 `raise`，和原来没被捕获一样。原来排在前面的 `except` 子句（撤销、失去租约、上下文溢出、`QuestionSuspended`、`ValidationError` 等）位置不变，所以先后顺序不变。

## 2. Task 挂起检查

### 接口

`HoldPoint` 列出内核问"这个会话的自动工作是否被挂起"的十个点；`HoldCheck` 有四个方法：在调用方事务里的 `held_locked`（返回挂起对象）、`require_locked`（挂起就抛插件自己的异常），自开事务的 `held`、`require`（先置 `abort` 再抛）。`*_locked` 只在内核锁住 Session 行之后被调用，只许读、锁插件自己的行，不提交。内核的入口是 `hold_locked`、`require_unheld_locked`、`hold_of`、`require_unheld`。

助理的 `TaskHoldCheck` 每个方法都在调用时解析 `assistant.scheduling` 里原来那个函数（`held_task_locked`、`require_runnable_locked`、`task_hold`、`observe_task_hold`、`require_runnable`），参数相同，所以 SQL 逐条相同，替换这些函数的测试照样生效。

试探提议里的 `disposition: refuse | defer`（拒绝还是暂缓）没有做成字段：现在只有提问应用答案那一处要"暂缓"，它属于提问那一组，按挂起对象的 `state` 判断就够（`HoldPoint.ANSWER_APPLY` 已经定义好）。

### 调用点：改前和改后

| 调用点 | HoldPoint | 事务 | 改前 | 改后 |
|---|---|---|---|---|
| `driver.reserve_run` | `RUN_RESERVE` | 调用方事务：锁 Session 行之后、锁驱动状态之前；`lock=True`；豁免的恢复命令 | `assistant.scheduling.require_runnable_locked(db, session, lock=True, resume_command_id=…)`，然后驱动自己查 `require_unlinked` | `require_unheld_locked(db, session, RUN_RESERVE, lock=True, claims=claims)`；助理在同一个 `db` 里调同一个函数，再查 unlinked（就是原来那条语句） |
| `driver.reserve_recovered_run` | `RUN_RECOVER` | 同上，没有豁免 | `require_runnable_locked(db, session, lock=True)` | `require_unheld_locked(db, session, RUN_RECOVER, lock=True)` |
| `session.agent_event_log.checkpoint_model_request` | `CHECKPOINT` | 调用方事务：`prepare_agent_event_write` 之后，`lock=False` | `require_runnable_locked(db, session_row)` | `require_unheld_locked(db, session_row, CHECKPOINT)` |
| `loop._start_run` | `RUN_START` | 自开 | `task_hold(...)`，挂起就置 abort | `hold_of(..., RUN_START)` |
| `loop._claim_step_inputs` | `STEP` | 自开，每一步 | `r.task_hold(...)`（`_Run.task_hold` 槽位删掉了） | `hold_of(..., STEP)` |
| `llm._assert_dispatch_allowed`（`ChannelDeps.dispatch_allowed`） | `MODEL_REQUEST` | 自开；开计量表之前一次，`begin_model_call` 之后、发出之前一次 | `require_runnable(...)` | `require_unheld(..., MODEL_REQUEST, abort=...)`；`test_billing_plugin.py` 钉住的顺序不变 |
| `driver.RunLease.abort_was_requested`（租约监视） | `HEARTBEAT` | 自开，只观察，只会请求取消 | `observe_task_hold(...)` | `hold_of(..., HEARTBEAT)` → `observe_task_hold` |
| 工具体 | — | 自开 | 上一轮已是 `ToolGuard`（`assistant.plugin.TaskHoldGuard`） | 没动 |
| `agent/inbox.py` 的两处认领、附件投递 | `INPUT_CLAIM`、`ATTACHMENTS` | 认领事务里 / 自开 | `held_task_locked`、`require_runnable` | **没改**：Inbox 的续跑路径归提问那一组；点已经定义好，改法是 `hold_locked(db, owner, HoldPoint.INPUT_CLAIM)`、`require_unheld(..., HoldPoint.ATTACHMENTS, abort=lease.abort)` |
| `question/continuation.py` 应用答案 | `ANSWER_APPLY` | 应用事务里 | `held_task_locked` | **合并时已改**：`hold_locked(db, session, ANSWER_APPLY, lock=True)`；只有 `paused`/`resuming` 返回挂起（`round2-wave3.md`） |

加锁顺序的证据：`tests/unit/test_assistant_hold_sites.py` 记录每条 SQL 和每次挂起检查，断言三个在事务里的点：检查拿到的就是那个事务的 `db`，在它之前最后一条读的是 `sessions`，之后第一条读的是 `agent_driver_states`；预留时恢复命令的认领在驱动状态 flush 之后、同一个 `db`；接管时 rebind 在追加 `turn.recovered` 之后；`finalizing` 的预留不检查。同一个文件设了 `ASSISTANT_TEST_DATABASE_URL` 时在 PostgreSQL 上跑，另外断言前后那两条读都带 `FOR UPDATE`。

### `reserve_run(claims=...)` 和运行参与者

`Claim(plugin, kind, id)` 是插件发、插件认的令牌，内核只透传。助理有两种：

- `resume_claim(command_id)`：这次预留应用的 Task 恢复命令。挂起检查把它当豁免（这个任务自己的 `resuming` 不算挂起）；预留写完驱动状态后，助理的运行参与者认领它（`claim_resume_locked`）。原来的参数是 `assistant_resume_command_id`，调用方 `assistant/control.py` 跟着改了。
- `UNLINKED`：普通会话的提示入口（`api/sessions.py._reserve_prompt_run`）要求这个会话没有被 Task 接管。原来是 `require_unlinked=True`，检查写在驱动里，抛 `AssistantError(409, "ASSISTANT_LINK_CHANGED")`；现在由助理的挂起检查在同一位置、用同一条语句检查并抛同一个异常。

内核只加了一条通用规则：带令牌的预留必须从 `reserved` 开始。原来只对恢复命令有这条；unlinked 的唯一调用方用的就是默认的 `reserved`，所以没有调用方受影响。

`RunParticipant` 在驱动的三个事务里、内核自己的写之后被调用：

| 方法 | 位置 | 助理做什么（原来写在驱动里） |
|---|---|---|
| `reserved_locked(db, session, state, claims)` | `reserve_run`，驱动状态 flush 之后 | 有恢复令牌就 `claim_resume_locked` |
| `recovered_locked(db, session, state, record)` | `reserve_recovered_run`，`reserved` 时追加 `turn.recovered` 之后 | `rebind_resume_locked` |
| `released_locked(db, session, ending_run)` | `RunLease.release`，确实释放了这一代之后、写会话状态之前 | `expire_task_steers_locked`，然后 `converge_session_locked` |

和试探提议的一处差别：试探说"插件改内核字段只能通过返回值"。`claim_resume_locked` 直接写 `state.trigger_message_id`，再追加两条事件。改成返回值会改变这个事务里 UPDATE 和 INSERT 的先后（flush 时机变了），所以保留原样，在接口说明里把它限定为"只有恢复认领可以改 `trigger_message_id`"。

## 3. 选 agent 和再走一步

| 接口 | 内核调用点 | 助理注册的 |
|---|---|---|
| `AgentChoice.agent_for_turn(session, user_message_id)` | `loop._resolve_step_agent`，`resolve_agent_name` 之后、同步到会话之前；第一个非 None 生效 | `PlanAgentChoice`：`assistant.plans.agent_for_turn`（应用了的计划决定切换模式，不另造一个人类回合） |
| `FollowThrough.reminder(StoppedReply)` | `loop._record_step_reply`；第一个提醒生效 | `FollowThroughReminders`：原来写在循环里的五个检查，顺序不变（普通模式下先查未完成的修改、未完成的批次，然后未核实的发布、交接失败、承诺了以后再做） |

"要不要考虑再走一步"的门槛留在内核：回复以 stop 结束且有文字、不是结构化输出或引导动作的完成、没中止、本轮还没提醒过、还有步数、回合预算还有请求次数。`StoppedReply` 带上 `ctx`、会话类型、会话和用户、回复文字、本轮的消息 id（循环自己的那个集合，不拷贝），以及会话类型的运行视图 `view`（助理的 `assistant_view`，对内核不透明）。

`tests/unit/test_assistant_turn_policy.py` 钉住：选出的 agent 写回会话、换掉 agent 定义；五个检查的调用次序、参数和"第一个要求再走一步的生效"，三种模式（普通会话、助理的 ordinary、report_only）；六种不会去问的情况。

## 4. 共享类型

`ResourceFence`（资源控制的一代：资源、纪元、持有者）是效果账本当作普通值存取的类型。原样搬到 `agent/resource_fence.py`，`assistant.resource_control` 从那里 import 并再导出，所以 `controls.ResourceFence` 和账本里的是同一个类。

试探数的 8 个"共享类型和为预算回执写的证明"里，其余的不是我这一组的：回执证明（`_assistant_admission_only`、`_report_candidate_identity` 用到的 `command_digest`、`bound_report_locked`、`source_snapshot`）属于回合预算，会话类型那一组的常量（`ASSISTANT_TOOLS`、`COORDINATION_TOOLS`、`ASSISTANT_PROMPT` 等）在 `kind == "assistant"` 的分支里。挂起对象（`TaskHold`）内核只判断是不是 None，没有搬。

## 不注册插件时

没有异常有结局（内核的 `StepRefused` 除外），所以 Task 挂起、预算和计划变化都按普通错误走；没有挂起；预留、接管、释放没有参与者，带令牌的预留不做任何事；agent 由用户消息决定；不会多走一步。`tests/unit/test_kernel_outcomes.py` 覆盖这些，以及注册顺序、第一个回答生效、名字唯一和封口。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree（`agent.__file__` 核对过），`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`。

这一轮机器上同时有另外两个代理在跑批量和 PostgreSQL 测试，负载一直在 10–20（10 核）。几个只给 2 秒墙钟或 1 秒等待的用例因此会超时，PostgreSQL 服务器也出过 `out of shared memory`（`max_locks_per_transaction`，几组测试同时建删 schema）。下面凡是这类失败都在负载低一些的时候、同一时间段里把主干和本分支各重跑一次对照。

**新测试**（4 个新文件，154 个用例，全部通过）：`test_assistant_outcomes` 103（十个调用点 × 五种异常）、`test_assistant_hold_sites` 11、`test_assistant_turn_policy` 26、`test_kernel_outcomes` 14；`test_assistant_compaction`、`test_assistant_attachment_recovery` 各加了一组参数化用例（5、3 个）。钉住现状的那些在改动前的代码上（`f4237541`、`028408c8`）全部通过，改动后也全部通过。

**改了的测试**：`test_billing_plugin.py` 的 `_registry` 加上助理的挂起检查（这个文件自己搭的注册表原来不含助理，而内核的挂起检查现在要注册才有；它钉住的"先运行检查、再开表"的顺序和断言一字没改）；`test_assistant_control.py` 一处 `assistant_resume_command_id=` 改成 `claims=(resume_claim(...),)`。

**内核相关的那一批**：`baseline-tools/` 的选法选出 398 个依赖内核的文件（unit 392、integration 5、replay 1，含 4 个新文件），再加上 import 了 `assistant`、`api`、`main` 但不在选法里的 69 个文件，共 467 个。一个文件一个 pytest 进程，600 秒上限，四批并行，07:53–08:35。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 |
|---|---|---|---|---|---|---|
| 原有的、依赖内核的 | 394 | 5,652 | 5,611 | 2 | 0 | 39 |
| 新文件 | 4 | 154 | 154 | 0 | 0 | 0 |
| 另加的（`assistant`、`api`、`main`） | 69 | 927 | 860 | 1 | 63 | 3 |
| 合计 | 467 | 6,733 | 6,625 | 3 | 63 | 42 |

- `test_browser_action.py::test_whole_sequence_deadline_stops_work_before_lease_expiration`：已知不稳定。
- `test_assistant_submission_receipts.py::test_submitted_command_then_timed_out_reply_keeps_one_receipt`：回合墙钟只有 2 秒。单独各跑 3 次：本分支 1 次失败，主干导出 1 次失败，同一个用例。
- `test_assistant_intro.py::test_choosing_the_default…`：主干上本来就失败。
- 63 个出错全是 `test_skill_install_safety.py`：共享的 `.venv` 里现在没有 `psutil`，主干导出上同样 63 个出错。没有装（不在范围里，也不该改共享环境）。
- 跳过的 42 个都要 PostgreSQL。没有超时。
- 批量开跑之后又提交了两个代码改动（`424e9909` 改 `hooks`，`9ca92416` 挪 import）。08:12 之前开始的 120 个文件在最终代码上重跑了一遍：1,698 个通过，16 个跳过，没有失败。

**行为评测的假模型跑法**：`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，开关全关，本分支和主干导出各一次。都是 24 次、20/20 完成、4 个等人工、每次 2.92 步、20,314 token（和前几波记的一样）。逐次比对：除墙钟外每次的全部字段相同；工具轨迹只差在 ULID、单元测试耗时和定时任务的下次运行时间。

**要 PostgreSQL 的测试**：本机的 PostgreSQL 18，本地连接不要密码。新建了四个库：`openbox_assistant_test_{main,branch}_w3outcomes`、`openbox_questions_{main,branch}_w3outcomes`，跑完只删了这四个，别的库（包括另外两个代理的）没碰。主干导出里要同时有 `container/`（真的 Action Server 测试要 `container/action_server.py`，第一次导出漏了，补上后重跑）。

| 组（环境变量） | 文件 | 主干 `a71883bf` | 本分支 |
|---|---|---|---|
| 助理（`ASSISTANT_TEST_DATABASE_URL`）：带"要 PostgreSQL"判断的 14 个文件，加上这一组改动直接相关的 10 个（`control`、`linking`、`session_control`、`attachment_recovery`、`compaction`、`plans`、`follow_through`、`budget`、`plan_preparation`、`continuation`），本分支另加 `test_assistant_hold_sites` | 主干 24 / 本分支 25 | 见下 | 见下 |
| 提问（`OBX_QUESTION_TEST_DATABASE_URL`）：`test_durable_questions` 和用它夹具的文件（SQL 门槛、回放、基准强制用 SQLite，不算） | 36 | 见下 | 见下 |

助理组：第一遍（负载 15–20）本分支 484 个用例 480 通过、3 失败、1 跳过；主干 440 个里 22 个失败、2 个出错，其中 19 个失败和 2 个出错是导出缺 `container/`，其余是 2 秒墙钟的超时。把两边出过问题的 6 个文件（`channel_install_attempt`、`attachment_recovery`、`plans`、`follow_through`、`plan_preparation`、`budget`）补上 `container/` 后、负载 10 时同时重跑：主干 147 个、本分支 150 个（多的 3 个是新加的参数化用例），两边都只剩同一个失败 `test_assistant_follow_through.py::test_revision_guard_does_not_revive_changed_or_unavailable_work[foreign]`——这个用例把提问行的 `user_id` 改成不存在的用户，PostgreSQL 的外键直接拒绝，只能在 SQLite 上跑。`test_assistant_hold_sites` 在 PostgreSQL 上 11 个全过，含每处 `FOR UPDATE` 的断言。

提问组：第一遍主干 424 个通过、1 个失败、8 个出错，本分支 420 个通过、6 个失败、11 个出错，两边各 3 个跳过；失败和出错全是 `out of shared memory` 或 `test_durable_questions` 的 `checkpoint` 辅助里 1 秒的 `wait_for` 超时。逐文件比对，两边的用例集合完全相同。把在任一边出过问题的 13 个文件（`billing_plugin`、`durable_question_failures`、`durable_questions`、`main_context_parity`、`main_feature_parity`、`run_fencing_boundaries`、`run_fencing_execution`、`trajectory_producers_fail_open`、`automatic_compaction`、`compaction_output_limit`、`context_budget`、`event_fold`、`interaction_reply_events`）在负载 9 时重跑：本分支 232 个全过；主干 232 个通过，另有 1 个 teardown 出错，就是已知的 `test_complete_loop_releases_wait_and_new_worker_continues_with_answer` 删 schema 时的死锁（`round2-wave2.md`）。

没跑的要 PostgreSQL 的组：计费、记忆授权、记忆 wiki、记忆管道、轨迹管道、推送、视频、管理端 Skill、主干对等。它们测的代码这一组没有改（计费插件的模型计量顺序在 `test_billing_plugin.py` 里，上面那组跑了）。

## 留下的，和原因

| 事项 | 原因 |
|---|---|
| `agent/inbox.py` 的 5 条 `assistant.scheduling`（两处认领时的挂起、附件投递前的挂起、`_reserve_and_claim` 和附件投递里对 `TaskSchedulingHeld` 的判断） | Inbox 的续跑路径归提问那一组。接口和点（`INPUT_CLAIM`、`ATTACHMENTS`，结局用 `outcome_of(exc) is Outcome.ABORT`）都已就绪，改法见第 2 节的表 |
| `question/continuation.py` 应用答案前的挂起（`ANSWER_APPLY`） | 合并时已改走 `HoldCheck`（`round2-wave3.md`）；"暂缓"按挂起对象的 `state` 判断，判断在助理的 `TaskHoldCheck` 里 |
| `loop._resolve_step_agent` 里回合预算启动失败的那一支（`AssistantError` 且代码是 `ASSISTANT_BUDGET_INPUT`） | 在 `kind == "assistant"` 的分支里，归会话类型那一组；回合预算本身（开始、每次请求和工具的准入、截止时间、结算时改写错误）是试探里的 `RunGuard`，这一轮没做 |
| `compaction._summary_stream` 对 `assistant.budget.current` 的 1 条 | 摘要请求计入回合预算，同属 `RunGuard`；异常的判断已经改走分类器 |
| `processor` 的 `review_repair`、`task_recovery` 两条，`loop` 里对应的两条 | 修复模式和任务恢复模式下的工具限制，是工具准入，不是异常或挂起；可以做成工具包的 `admit`/`before_call`，但两者在 `_prepare_tool_call` 里排在校验和重复调用检测之间，搬走会改变拒绝的先后 |
| `loop` 里 `assistant.continuation.terminal_decision`（协调模式下提前结束） | 不是那 2 个名字之一，属于回合收尾，而且在 `assistant_view["mode"]` 的分支里 |
| `driver.request_abort` 里的 `assistant.report_stop` | `kind == "assistant"` 的分支。**合并时已改**：走 `RunParticipant.cancel_requested_locked`（`round2-wave3.md`） |
| `loop._start_run` 里的 `assistant.control.resume_binding_locked`（恢复的续跑强制走第一步）、`recovery.py` 和 `attachment_delivery.py` 里的同一个函数 | 读恢复绑定，属于续跑；和"再走一步"相近，但它决定的是第一步要不要跳过终止判断，留给续跑那一组一起定 |
| `hooks.py` 剩下的 `authorize_assistant_tool`、`failure_metadata` | 工具准入和桌面诊断，异常的判断已经改走分类器 |

## 和另外两组重叠的文件

| 文件 | 改了什么 | 重叠的一组 |
|---|---|---|
| `agent/loop.py` | 只改异常和挂起的那些行（第 1 节第 1、5–10 行，第 2 节两处），`_resolve_step_agent` 里选 agent 的三行，`_record_step_reply` 里再走一步的那段；`_Run.__slots__` 删了 `task_hold`；`_on_plan_review_changed` 改名 `_on_turn_failed` | 会话类型（同一文件里的 `kind == "assistant"` 分支没动） |
| `agent/driver.py` | 挂起检查三处、claims、参与者三处、顶部一行 import | 会话类型（`request_abort` 的 `report_stop` 分支没动） |
| `session/agent_event_log.py` | 检查点的挂起检查两行 | 会话类型 |
| `api/sessions.py` | `_reserve_prompt_run` 一行：`require_unlinked` 换成 `claims=(UNLINKED,)`，加一行 import | 会话类型 |
| `agent/hooks.py` | 两处 `except AssistantError` 改问分类器 | 无（不在任何一组的列表里） |
| `backend/AGENTS.md` | "新行为放在哪里"加四行；"还没覆盖"那段去掉了"带类型的异常结局"和 claims | 提问（同一段还写着提问和审批的截获） |
| `docs/kernel-refactor/plugin-interfaces.md` | 末尾加一节 | 另外两组可能也在末尾加 |

## 内核对 `assistant` 的 import，逐文件

| 文件 | `main@a71883bf` | 现在 | 去掉的 |
|---|---|---|---|
| `agent/loop.py` | 36 | 25 | scheduling 2、policy 5、plans 2、follow_through 1、budget 1 |
| `agent/driver.py` | 9 | 1 | scheduling 3、control 3、steering 1、policy 1（剩 `report_stop`） |
| `agent/processor.py` | 5 | 2 | scheduling 1（顶部）、budget 2 |
| `agent/hooks.py` | 4 | 2 | policy 2 |
| `agent/compaction.py` | 2 | 1 | policy 1 |
| `agent/attachment_delivery.py` | 4 | 3 | scheduling 1 |
| `agent/effect_ledger.py` | 3 | 2 | resource_control 1（顶部，`ResourceFence`） |
| `agent/recovery.py` | 2 | 1 | scheduling 1（顶部） |
| `agent/llm.py` | 1 | 0 | scheduling 1 |
| `session/agent_event_log.py` | 2 | 1 | scheduling 1 |
| 其余（`inbox` 20、`recovery_service` 7、`question/*` 19、`permission` 6、`session/session.py` 5 等） | 63 | 63 | — |
| 合计 | 131 | 101 | 30 |

每个提交后的总数：192 →（`930b1501`）178 →（`7c6a52fe`）167 →（`37dffbae`）165 →（`b11bf5ba`）164 →（`424e9909`）162。别的包（`sandbox` 24、`tool` 9、`light` 8、`project` 7、`notifications` 7、`skill` 4、`assets` 1、`cron` 1）没动。
