# 交互插件：提问、审批和运行收尾的挂点（第三波，2026-11-29）

分支 `worktree-agent-a9bd23f0b2b4995e0`，从 `main@a71883bf` 开出。依据：`assistant-probe.md` 第 (iii) 节（35 个提问和审批的挂点）和第 (i) 节里"应用答案前在调用方事务里带锁的挂起检查"，`tool-pipeline.md` 第 4 节末尾列的 `question/` 剩下的上层依赖。没有推送，没有部署，没有改数据库结构，没有加开关：行为不变。

## 结果

- `question/` 对上层的 import：24 → 0。`permission/` 对上层的 import：8 → 0（审批和提问是同一组挂点，顺手一起做了）。
- 内核对上层的 import 总数：192 → 160（assistant 131 → 106，notifications 7 → 0）。
- 每个挂点都在原来调用助理或通知的那一行被调用：同一个事务、同样的加锁顺序、同样的 SQL。`make check-kernel` 每个提交之后都是 25 项通过（SQL 门槛条数不变，回放逐字节相同）。
- 新加的 PostgreSQL 锁竞争测试 13 个，在 `main@a71883bf` 和本分支上都通过。

| 提交 | 内容 |
|---|---|
| `07e138df` | `agent/extensions.py` 加四个接口、注册槽和调用点函数（只加不改） |
| `424ee192` | `question/` 改走接口；`assistant/interaction.py`、`notifications/plugin.py`；入口、测试、评测的插件名单；基线 192 → 168 |
| `a625dc7b` | `permission/` 改走 `ApprovalInteraction`；基线 168 → 160 |
| `0c55b4f2` | 两个新测试文件（调用点、锁竞争） |
| `d6860738` | `test_durable_questions` 的 teardown 死锁（只改测试，见下） |

## 接口

都在 `agent/extensions.py`，每个方法都可选：内核在每个调用点按注册顺序调用定义了这个方法的那些实现（Protocol 自己的空方法不算）。名字以 `_locked` 结尾的在内核锁住会话行的事务里运行，规则和 `SettlementParticipant` 一样：只通过传进来的 `db` 写，不提交，不另开会话，只锁插件自己的行，而且在会话行之后；抛出的异常原样到调用方，整个事务回滚。插件在提问行上的数据放在 `row.continuation` 里自己的键下，由内核合并它返回的键。

### `QuestionInteraction`（`question/`）

| 方法 | 调用点 | 事务 | 已注册的 |
|---|---|---|---|
| `bind_locked` | `ask`：插入提问行并 flush 之后、记录 `question.asked` 之前。返回的键并入 `row.continuation`；抛出即拒绝提问 | `ask` 的事务（会话行已锁） | 助理：绑定当前运行和版本摘要，没有当前运行就 409（`requests.bind_question`，现在返回 `{"assistant_request": ...}`，不再自己写行） |
| `waiting_locked` | `ask` 事务的末尾，卡片已显示、会话状态已设 | 同上 | 通知：`question_waiting` |
| `deadline_changed` | `fold`/`expire_folded` 把截止时间提前之后（同步） | `fold` 的事务；`expire_folded` 的行锁事务 | 助理：重算版本摘要 |
| `changed_locked` | `record_checkpoint` 开头（`question.asked`/`resolved`/`draft_saved`/`cancelled`），应用失败之后（`question.apply_failed`） | 各自的事务 | 助理：`emit_question_change` |
| `check_read` | 详情读、答复（都在加锁之前）、存草稿（锁里） | 读事务 / 存草稿的事务 | 助理：`validate_question_read` |
| `visible` | 待答列表，逐行 | 列表自己的读事务 | 助理：`validate_question_read`，`AssistantError`/`QuestionGone` 记为不可见 |
| `take_reply` | `_resolve` 里答复闸门之后、内核加任何锁之前。返回回执即接管 | 插件自己开事务，回调内核的 `resolve_locked` | 助理：`maybe_reply` |
| `owns_reply_locked` | 内核自己的答复事务里，锁住会话之后：True 即 `QuestionConflict` | 内核的答复事务 | 助理：`question_task(...) is not None` |
| `resolved_locked` | `resolve_locked` 记下结果之后、续跑之前 | 答复事务 | 通知：`cancel_event` |
| `detachable` / `finish_detached_locked` | `resolve_locked`：脱离了代际的行只在有插件留着它时还能答；答了由它应用 | 答复事务 | 助理：`pending.detachable` / `finish_locked` |
| `superseded_locked` | `invalidate_locked`（新回合）：True 即插件留下了这一行，内核不动它 | 接受新消息的那个事务 | 助理：准备卡和确认卡脱离代际（`detach_locked` / `finish_locked`） |
| `invalidated_locked` | `invalidate_locked`：内核改状态之前 | 同上 | 通知：`cancel_event` |
| ~~`defer_answers_locked`~~（合并时已改：`HoldCheck` 在 `HoldPoint.ANSWER_APPLY`，见 `round2-wave3.md`） | `apply_answers`：锁住会话之后、读任何行之前。挂起即全部答案留着不应用 | 应用事务 | 助理：`TaskHoldCheck.held_locked`，`held_task_locked(lock=True)` 是 `paused`/`resuming` 时才返回挂起 |
| `verify_locked` | `apply_answers`：每行应用之前复核决定，返回 `RecordedDecision` 或 None；抛 `QuestionGone` 即作废 | 应用事务 | 助理：`apply_guard`（`AssistantError` 换成 `QuestionGone`） |
| `apply_failed_locked` | 作废之后、`_resume_candidate` 的续跑失败之后：把插件的决定标为失败 | 应用事务 / 失败后的事务 | 助理：`decision_for` + `finish_decision(failed)` |
| `applied_locked` | 每行应用之后，交还同一个插件复核过的决定 | 应用事务 | 助理：`finish_decision(applied)` + `emit_question_change(question.applied)` |
| `resumes_through_inbox` / `queue_resume_locked` | `resume_main_through_inbox`：锁住会话后先问"这类会话是不是经 Inbox 续跑"；是的话内核写自己的 `SessionExecution` 字段，再让插件排一条输入；提交后内核唤醒 Inbox | 续跑事务 | 助理：主会话（`kind == "assistant"`），语音回合沿用语音模型（`voice_turn` 从 `question/continuation.py` 搬到 `assistant/interaction.py`） |

`RecordedDecision(command_id, reply_id, origin, record)`：内核只读前三个字段写进工具结果的 `reply_ref`（原来直接读 `AssistantCommand` 的 `id`、`idempotency_key`、`source_ref["kind"]`），`record` 原样交还给插件，也作为 `AnsweredQuestion.command` 交给续跑处理器（和原来一样是那条 `AssistantCommand`）。

### `AnswerExtra`

答复除了答案还能带一个有名字的值：`question.reply(..., <name>=value)`，None 表示没给。`_resolve` 把注册过的名字从关键字参数里取出来，其余照旧交给 `take_reply`。四个方法按原来的位置执行：`check`（答复闸门之前），`prepare`（`resolve_locked` 里校验完答案之后），`same`（这一行已经答过时比较，不同即冲突），`continuation`（和答案一起写进 `row.continuation`）。唯一的使用者是助理的 `placement_project_name`（新建项目的名字），原来是 `question.py` 里 import `assistant.placement`、`assistant.project_tools` 的那几行。`resolve_locked` 的参数 `placement_project_name=` 换成了 `extras={...}`，唯一的调用方 `assistant/pending.py` 一起改了；`reply(..., placement_project_name=...)` 的外部写法不变。

### `RunParticipant`（`question/runtime.py`）

| 方法 | 调用点 | 已注册的 |
|---|---|---|
| `cancel_requested_locked` | `cancel_session` 带 `expected_run_id` 时，记录取消和作废回合之前；合并后也在 `driver.request_abort(reason="user_stop")` 写完停止请求之后（`round2-wave3.md`） | 助理：主会话的汇报运行被明确停止时在同一事务里收尾（`stop_report_locked`）；会话类型判断从内核挪进了插件 |
| `finished_locked` | `finish_run` 出错或正常结束空闲时；`_recover_expired_run` 租约丢失出错时 | 通知：`task_finished` |

### `ApprovalInteraction`（`permission/permission.py`）

都不在内核事务里，每个自己开事务，和原来一样。

| 方法 | 调用点 | 已注册的 |
|---|---|---|
| `register` | `ask` 发布请求之前；返回要等的那个请求 | 助理：Task 绑定的请求冻结截止时间（`permission_requests.register`） |
| `waiting` / `resolved` | `_push_waiting` / `_push_resolved`，失败记日志 | 通知：`permission_waiting` / `permission_resolved` |
| `take_reply` | `reply` 开头 | 助理：`permission_requests.maybe_reply` |
| `refuse_reply` | 没被接管的答复，读完本进程和 Redis 的副本之后 | 助理：链接了 Task 的会话、或绑定过的请求的旧式答复，410 |
| `consume` / `application_failed` | 绑定的请求在 `_wait_linked` 里轮询 | 助理：`consume`（`AssistantError` 换成 `PermissionUnavailableError`）/ `application_failed` |
| `close` | 绑定的请求等待结束而没有决定 | 助理：`permission_requests.close` |

### 注册

- `AssistantPlugin.register` 末尾单独一段调用 `assistant.interaction.register_interaction`（四个实现：`AssistantQuestions`、`PlacementProjectName`、`AssistantRuns`、`AssistantApprovals`）。每个方法在调用时才取助理的函数，所以打补丁的测试照样打得到。
- 新插件 `notifications/plugin.py` 的 `NotificationsPlugin`：`QuestionNotices`、`RunNotices`、`ApprovalNotices`。注册在最后（`project` 之后）；`main.py`、`tests/conftest.py`、`tests/manual/agent_behavior_eval.py` 三处名单一致（`test_question_interaction.py` 比对）。助理和通知没有定义同一个方法，所以两者的先后不影响任何调用点。

## 加锁顺序

搬动之前和之后完全一样，因为每个挂点都在原来那一行：

- 内核事务里的挂点：会话行（`lock_owned_session`，`FOR UPDATE`）→ `SessionExecution`（不加行锁，靠会话行串行）→ 插件自己的行（`AssistantTask FOR UPDATE`、`AgentDriverState FOR UPDATE`、通知的 advisory 锁）。
- 助理接管的答复（`maybe_reply`）和审批答复：在插件自己的事务里按"操作者（`FOR KEY SHARE`）→ 主会话（语言答复时）→ 执行会话 → Task"加锁，再回调内核的 `resolve_locked`。暂停（`accept_control_command`）也是"操作者 → 主会话 → 执行会话 → Task → 驱动状态"。所以各条路径在执行会话和 Task 之间的先后一致。

## 锁竞争测试

`tests/unit/test_interaction_lock_contention.py`，13 个用例。每个竞争先让一边进到事务里、拿了头几把锁后停住，再让另一边开始，等 0.4 秒确认它在等锁（没等就算失败），然后放开第一边；两种先后都跑。加锁顺序一旦相反，PostgreSQL 会报死锁，或者超过 30 秒的时限。用 `ASSISTANT_TEST_DATABASE_URL` 跑在 PostgreSQL 上时，把进程内的会话锁换成空操作，只剩数据库行锁，等于两个 API worker。

| 用例 | 两边 |
|---|---|
| Task 提问的两个答复（2） | 两个设备各答一次：恰好一个回执，另一个 `QuestionConflict`，只有一条命令 |
| 普通提问的答复和跳过（2） | 内核自己的答复路径：先进锁的生效，另一个冲突 |
| 答复和取消（2） | 答复先：命令被随后的取消标成失败（`QUESTION_GONE`）；取消先：答复得到 `QuestionGone`，没有命令。两种结果卡片都是 cancelled、没有续跑 |
| 答复和暂停（2） | 暂停先：答复被 Task 挂起拒绝；答复先：命令已接受。两种情况应用都被挂起检查拦住，答案不应用 |
| 应用和暂停（2） | 应用先：答案应用、命令 applied；暂停先：答案留着，命令仍是 accepted |
| 两个 worker 应用同一个答案（1） | 只应用一次，只有一条 `question.applied` 事件 |
| Task 审批的两个答复（2） | 恰好一个回执，另一个 409，只有一条命令 |

结果（本机 PostgreSQL 18.6，库都是新建的、以 `_w3interaction` 结尾，跑完删掉）。同一个测试文件原样放进 `main@a71883bf` 的导出里跑：

| | `main@a71883bf` | 本分支 |
|---|---|---|
| SQLite | 13 通过（单独 1 次，批量里 1 次） | 13 通过（同左） |
| PostgreSQL | 13 通过 × 5 次（单独 4 次，助理那组里 1 次） | 13 通过 × 5 次（同左） |

测试能发现顺序问题：临时把 `assistant/commands.task_locked` 改成先锁 Task 再锁会话（不提交），PostgreSQL 上"应用先、暂停后"那个用例立刻报 `DeadlockDetectedError`。

`tests/unit/test_question_interaction.py`（7 个，SQLite 和 PostgreSQL 都过）钉住普通提问上每个挂点的调用位置和先后（提问、读、答复、应用、新回合、取消）、挂起检查、不注册任何插件时内核自己能问能答能应用，以及三处注册名单一致。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree（核对过 `question.__file__`），`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`。对照的是 `main@a71883bf` 的导出（`backend/`、`container/`、`deploy/`、`k8s/`、`frontend-v2/`、`mobile/`、`docs/` 等整棵树，放在临时目录）。这段时间机器上还有另外两个包的测试在跑，PostgreSQL 服务器也是共用的，所以下面有不少负载造成的超时和"out of shared memory"，两边都有，都单独重跑过。

**改动过程中的定向测试**：问题、续跑、助理请求/审批/放置/暂停/汇报停止/语音卡片等 31 个文件 502 通过、1 跳过；权限相关 6 个文件 72 通过、1 跳过；import 了 `permission` 的另外 14 个文件 223 通过。

**`make check-kernel`**：每个提交之后 25 项通过。

**内核相关的那一批（SQLite）**：`baseline-tools/` 选出依赖内核的 396 个文件（本分支多 `test_question_interaction.py`；`test_interaction_lock_contention.py` 两边都有），加上 import 了 `main`、`assistant`、`notifications`、`memory`、`billing`、`project`、`voice` 而不 import 内核的 123 个，本分支 519 个、主干 518 个。一个文件一个进程，600 秒上限，两棵树各 4 批、共 8 批并行，47 分钟。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 |
|---|---|---|---|---|---|---|
| 本分支，共有的 518 个 | 518 | 7,503 | 7,371 | 4 | 0 | 128 |
| 主干，共有的 518 个 | 518 | 7,478 | 7,345 | 3 | 2 | 128 |
| 本分支新加的 `test_question_interaction.py` | 1 | 7 | 7 | 0 | 0 | 0 |

主干少的 25 个用例和 2 个出错是导出起初没带 `container/`，两个文件收集失败（`test_assistant_attachment_recovery`、`test_assistant_plan_preparation`）；补上之后单独重跑，两边都是 15、10 个全过。失败逐个看过：

- `test_assistant_budget::test_deadline_during_tool_preserves_the_effect_without_repeating_it`：只有本分支批量里失败。它的截止时间是 2 秒，重负载下工具来不及提交；单独重跑本分支 1 过 1 失败、再跑通过，主干 3 次里失败 1 次。负载引起的不稳定。
- `test_run_fencing_delegation::test_parent_revoked_by_another_worker_stops_its_subagent_within_the_bound`：批量里两边都失败，重跑两边都过。
- `test_browser_action::test_whole_sequence_deadline_stops_work_before_lease_expiration`（已知不稳定）、`test_assistant_intro::test_choosing_the_default_...`（原有失败，见 `round2-wave2.md`）：两边都失败，重跑仍一样。

所以没有新失败，也没有修好的。

**要 PostgreSQL 的测试**（每组每棵树新建库，跑完只删这些库）：

| 组（环境变量） | 文件 | `main@a71883bf` | 本分支 |
|---|---|---|---|
| 持久化问题（`OBX_QUESTION_TEST_DATABASE_URL`）：`test_durable_questions` 和 import 它夹具的文件，去掉强制 SQLite 的 SQL 门槛、回放、基准 | 主干 36 / 本分支 37 | 431 个：427 通过，3 跳过，1 出错（teardown 死锁，见下） | 437 个：434 通过，3 跳过（含新文件 7 个） |
| 助理（`ASSISTANT_TEST_DATABASE_URL`）：用 `assistant_database` 夹具的全部 166 个文件 | 166 | 2,271 个：2,155 通过，102 失败，13 出错，1 跳过 | 2,271 个：2,154 通过，103 失败，13 出错，1 跳过 |
| 其中带"要 PostgreSQL"判断的 28 个（含锁竞争测试） | 28 | 452 个：449 通过，2 失败，1 跳过 | 同左 |
| 推送（`PUSH_TEST_DATABASE_URL`）：`test_mobile_push_postgres`、`test_mobile_notification_events` | 2 | 21 个全过 | 同左 |

数字是第一次全量加上对两边结果不同的文件单独重跑之后的（问题组 11 个、助理组 9 个文件；重跑时负载小些）。第一次全量里两边各有十几个"out of shared memory"（共用服务器的锁表被建删 schema 用满）和负载超时，分布在不同的用例上，重跑都过了。

- 助理组 166 个文件里有 29 个文件、115 个用例两边失败得一模一样：这些文件没有为 PostgreSQL 写过（共用一个库不清理，计数断言 `assert 2186 == 0`、唯一键冲突、建表出错之类），以前的几波只跑带判断的那 14–28 个。唯一的差别是 `test_assistant_steering::test_real_loop_consumes_busy_steer_on_next_step_without_new_run` 的事件对账：第一次全量里主干失败、本分支通过，重跑时本分支失败、主干通过，同一个断言，所以是原有的不稳定。
- 带判断的 28 个里两边都失败的 2 个：`test_assistant_memory_v2`（要模型密钥，基线里的环境类）、`test_assistant_report_stop_acceptance`（基线第 1 类）。

**`test_durable_questions` 的 teardown 死锁，查清了，修了（只改测试）。** 原因不是 Inbox 唤醒（`settle_inbox_wakes` 夹具），teardown 时那里没有待完成的任务。留着没完的是 `agent.loop._background_tasks` 里续跑那一轮结束时起的建议生成（`run_auxiliary("suggestions", ...)`）：`state` 夹具 `engine.dispose()` 之后马上 `DROP SCHEMA ... CASCADE`，这个任务还在这个 schema 里持有行锁、又要新锁，和 DROP 要的 AccessExclusiveLock 互等。和这次的改动无关。`state` 的 `finally` 先等这些后台任务（最多 10 秒，实测 2–4 秒结束）再删 schema。同样负载下这一个用例各跑 8 次：主干 3 次出错（更早一次重负载下 6 次），改后 0 次；整个文件改后 SQLite 和 PostgreSQL 都是 42 个全过。

## 剩下的，和原因

- **`agent/inbox.py` 对上层的 27 条 import 没有动。** 经 Inbox 续跑走的是内核的公开函数 `accept_inbox_item_locked` / `schedule_inbox_wake`，这条路径本身已经不碰助理。inbox 里剩下的是另外几类挂点：受理输入时的语音绑定、审稿基线绑定、链接改变的拒绝（`accept_inbox_item_locked`）；认领时的引导过期、Task 挂起检查、主会话的选轮和认领记录（`_claim_inbox_boundary_once`、`_has_waking_input`）；结算、取消、投递失败时的助理命令和结果记录。它们是"受理/认领/结算/取消的事务参与者"和 `kind == "assistant"` 分支，属于另外两个包的范围（见"重叠"）。
- **内核里还按名字认识助理的几处字符串**，不是 import：`QuestionRequest.assistant` 读 `continuation["assistant_request"]`、`PermissionRequest.assistant` 字段（都是 API 的形状，前端在读）；`_apply` 里"由个人助理代答"那段（`answered_by.kind == "assistant"`，可以挪成一个 order 900 的 `AnswerInterpreter`，要改 `test_question_continuations` 里钉住的名单，这次没做）；`QUESTION_TOOL_CONTINUATIONS` 里助理工具的名字。
- **`agent/driver.py:1321` 的 `stop_report_locked`**：驱动自己的停止路径，和 `cancel_session` 用的是同一个助理函数，但在 `agent/` 里，不在这次范围。可以改调 `run_cancel_requested_locked`。（合并时已改，见 `round2-wave3.md`。）
- **探针提议的形状没有全照搬**：插件数据还是放在 `row.continuation` 的助理键下，没有新的 `plugin_data[name]` 列（要改结构）；回复接管还是插件直接调内核的 `resolve_locked`、`runtime.execution_locked`、`_check_pending`（没有单独的 `LockedInteractionOps` 对象），这几个名字原来就是助理在 import 的。脱离代际时助理还是直接设 `row.detached`（`pending.detach_locked` 原来就这样）。
- **真实模型评测没跑**（本地没有模型密钥）。假模型评测（`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，评测的插件名单加了通知插件）两边一样：24 次，20/20 完成，4 个等人工，每次 2.92 步，20,314 token。

## 重叠

- **结局（outcomes）**：`apply_answers` 的挂起检查（探针第 (i) 节的 `ANSWER_APPLY`）这次落在 `QuestionInteraction.defer_answers_locked`，返回布尔值，没有用"带结局的 Hold"。如果那边加了通用的在事务内准入守卫，合并时可以把它改成那个守卫的一个调用点。`TaskSchedulingHeld` 在 `maybe_reply` 里照旧由助理抛出，异常类型没动。
- **会话类型（session-kind）**：`question/` 里的两处 `kind == "assistant"`（`cancel_session` 的汇报收尾、`resume_main_through_inbox`）挪进了插件；`agent/inbox.py` 里 `owner.kind == "assistant"` 的几处和 `agent/driver.py` 的停止路径没动。
- **`assistant/plugin.py`**：这次只在 `register` 末尾加了一段，前后有注释隔开。
- **`backend/AGENTS.md`、`plugin-interfaces.md`**：各改了一小段（"还没覆盖"里去掉提问和审批的截获、表里加一行；文末加一节），合并时可能和别的分支在同一段落相邻。
