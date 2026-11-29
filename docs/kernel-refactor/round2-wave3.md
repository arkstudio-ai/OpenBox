# 第二轮第三波：助理搬出内核的三个分支的合并（2026-11-29）

分支 `kernel-refactor/round2-wave3`，从 `main@a71883bf` 开出。三个分支各自的说明见同目录的 `assistant-outcomes.md`（结局）、`assistant-interaction.md`（交互）、`assistant-session-kind.md`（会话类型）；这里只记合并本身、两个分支都定义了的 `RunParticipant` 怎样并成一个，以及合并后的三处改动。没有推送，没有部署，没有改数据库结构，没有加开关。

## 合并了什么

按顺序，每个分支一个 `--no-ff` 合并提交：

| 顺序 | 分支 | 合并提交 | 内容 |
|---|---|---|---|
| 1 | `worktree-agent-a010bd51974bac0b8` | `7e08f3cf` | 结局：`Outcome`（ABORT / END_TURN / FAIL_TURN / FAIL_STEP）、`OutcomeClassifier`、`Refusal`、`StepRefused`；十个 `HoldPoint` 上的 `HoldCheck`（在调用方事务里的三个：`reserve_run`、`reserve_recovered_run`、请求检查点）；`reserve_run(claims=…)` 取代 `assistant_resume_command_id` / `require_unlinked`，驱动的预留、接管、释放有 `RunParticipant`；`AgentChoice`、`FollowThrough`；`agent/resource_fence.py` |
| 2 | `worktree-agent-a9bd23f0b2b4995e0` | `f931c2f4` | 交互：`QuestionInteraction`、`AnswerExtra`、`RunParticipant`（汇报运行的停止、运行结束通知）、`ApprovalInteraction`；`assistant/interaction.py`、`notifications/plugin.py`（注册在最后）；`question/`、`permission/` 对上层的 import 归零；`test_durable_questions` 的 teardown 死锁修复；13 个锁竞争测试 |
| 3 | `worktree-agent-a5f70a2915cf2c71c` | `810a282e` | 会话类型：`SessionKindPolicy` / `add_session_kind` / `session_kind()` / `PLAIN_SESSION_KIND`、`SessionCreation`、`ToolRestriction`、`AuxiliaryContext`、`PromptSection.required`；`assistant/session_kind.py`；33 处 `kind == "assistant"` 去掉 29 处；`checkpoint_model_request(kind_context=)`、`_to_llm_messages(projected_kind=)` 两处改名 |

## 冲突和处理

### 合并 2（交互）

| 文件 | 处理 |
|---|---|
| `backend/agent/extensions.py` | 见下一节 `RunParticipant`。其余取并集：注册槽按结局（`outcome_classifiers`、`hold_checks`、`run_participants`、`agent_choices`、`follow_throughs`）在前、交互（`question_interactions`、`answer_extras`、`approval_interactions`）在后；`add_*` 同样；调用点两节都保留，结局一节在前 |
| `backend/assistant/plugin.py` | `register()` 末尾两块都留，各有注释：先结局一块（分类器、挂起检查、`TaskRunParticipant`、选 agent、再走一步），再交互一块（`register_interaction`） |
| `backend/AGENTS.md` | "还没覆盖"那段取两边删掉的并集（带类型的结局、claims、提问和审批的截获都不再列）；表里交互那行去掉 `RunParticipant`，运行参与者那行写全五个方法 |
| `docs/kernel-refactor/plugin-interfaces.md` | 两节都留，结局一节在前；结局那节的 `RunParticipant` 代码块写全五个方法，表里补上两个停止/结束的调用点；交互那节注明是同一个接口 |
| `backend/tests/unit/kernel_import_baseline.txt` | 不手工合并：取合并前的版本，`scripts/kernel_import_baseline.py --write` 重新生成（162 → 130） |

### 合并 3（会话类型）

| 文件 | 处理 |
|---|---|
| `backend/agent/extensions.py` | 五处都是取并集：接口类（结局、交互之后接会话类型的 `SessionDefaults`、`KindStep`、`SessionKindPolicy`、`PlainSessionKind`、`SessionCreation`、`ToolRestriction`、`AuxiliaryContext`）；注册槽；`add_*`；调用点（会话类型的查询函数一节放在最后） |
| `backend/assistant/plugin.py` | 三块都留，各有注释，顺序：结局、交互、会话类型（`_register_session_kind`）。三块注册进不同的槽，唯一共用的是 `run_participants`，而两个助理参与者定义的是不同的方法，所以顺序不改变任何调用点；和今天各分支自己的注册结果相同 |
| `backend/agent/loop.py` | `_Run.__slots__`：结局删了 `task_hold`，会话类型加了 `kind_policy`（它那边还留着 `task_hold`）。合并为 `"session", "kind_policy", "inherited_authority", "run_fence", "sandbox_manager"`；全文件再没有 `task_hold` |
| `backend/agent/attachment_delivery.py` | `deliver_unclaimed_attachments`：参数用会话类型的新名 `references_only`，挂起判断用结局的 `outcome_of(...) is Outcome.ABORT`（不再 import `TaskSchedulingHeld`） |
| `backend/AGENTS.md` | "还没覆盖"那段：在事务里的已覆盖项写全（Inbox 结算、挂起检查、运行参与者、提问挂点、建会话、会话类型的三个 `_locked`）；会话类型分支那段里"带类型的异常结局""提问和审批的截获"两项前两次合并已删，不再出现 |
| `docs/kernel-refactor/plugin-interfaces.md` | 三节都留：结局、交互、会话类型 |
| `kernel_import_baseline.txt` | 同上，重新生成（130 → 99） |

自动合并但要看语义的地方，逐个核对过（结局和会话类型重叠最多：`loop.py`、`processor.py`、`compaction.py`、`api/sessions.py`、`session/agent_event_log.py`、`attachment_delivery.py`）：

- `loop._admit_assistant_request`：结局把拒绝换成 `StepRefused("ASSISTANT_CONTEXT_MODE_CHANGED", …)`，会话类型把重读视图换成 `kind_policy.step_view(KindStep(…))`，两处在同一函数的不同行，合并后两者都在。
- `loop._resolve_step_agent`：回合预算的判断是 `kind_policy.turn_budget`（会话类型），预算启动失败那一支（`AssistantError`、`ASSISTANT_BUDGET_INPUT`）两边都没动；选 agent 走 `choose_agent`（结局），标题判断是 `kind_policy.auto_title`。
- `loop._prepare_provider_attempt` / `checkpoint_model_request`：调用方传 `kind_context=`（会话类型），检查点开头的挂起检查是 `require_unheld_locked(db, session_row, HoldPoint.CHECKPOINT)`（结局）；全仓库没有 `assistant_context=`、`assistant_projection_verified` 的调用方了（`assistant/projection.py` 里同名的是 `ToolContext` 上的私有键，不是参数）。
- `loop._record_step_reply` 的 `StoppedReply(view=r.assistant_view)`：`assistant_view` 这个名字会话类型分支有意没改，值现在由 `kind_policy.step_view` 给出。
- `processor._prepare_tool_call`：结局改的是异常处理，会话类型把修复、恢复两段换成 `ToolRestriction` 循环；结局说明里"留下的 `review_repair`、`task_recovery` 两条"被会话类型去掉了，合并后 `processor.py` 对 `assistant` 的 import 是 0。
- `api/sessions.py`：`_reserve_prompt_run` 的 `claims=(UNLINKED,)`（结局）和删除、PATCH 的策略判断（会话类型）不在一处。
- 全仓库（含测试、脚本）不再有 `require_unlinked=`（除 `api/sessions._reserve_prompt_run` 自己的接口层参数）、`assistant_resume_command_id`、`r.task_hold`、`_on_plan_review_changed`（`test_assistant_outcomes` 里两个名字都试的那一处除外）。

合并后为了让各分支钉住现状的测试照旧成立，改了三处测试（都不改被测行为）：

- `test_kernel_outcomes.py::test_the_assistant_registers_one_of_each_in_the_production_registry` 和 `test_question_interaction.py::test_the_entry_point_the_tests_and_the_eval_register_the_same_interactions`：生产注册表里的 `run_participants` 现在是 `["assistant.control", "assistant.report_stop", "notifications.runs"]`，两边原来各只写了自己那部分。
- `test_assistant_turn_policy.py` 的 `_agent_run()`：手工搭的 `_Run` 加上 `kind_policy`（会话类型以后 `_start_run` 会设，`_resolve_step_agent` 读它）。

## 两个 `RunParticipant` 并成一个

两个分支都在 `agent/extensions.py` 里定义了 `RunParticipant`，名字、注册槽 `run_participants`、`add_run_participant` 完全同名，用途不同：

| 来源 | 方法 | 调用点 | 事务 |
|---|---|---|---|
| 结局 | `reserved_locked(db, session, state, claims)` | `driver.reserve_run`，驱动状态 flush 之后 | 预留的事务 |
| 结局 | `recovered_locked(db, session, state, record)` | `driver.reserve_recovered_run`，`reserved` 时追加 `turn.recovered` 之后 | 接管的事务 |
| 结局 | `released_locked(db, session, ending_run)` | `RunLease.release`，释放这一代之后、写会话状态之前 | 释放的事务 |
| 交互 | `cancel_requested_locked(db, session, *, expected_run_id)` | `question.runtime.cancel_session` 带 `expected_run_id` 时，记录取消之前 | 取消的事务 |
| 交互 | `finished_locked(db, session, ticket, *, failed)` | `question.runtime.finish_run` 出错或空闲结束、`_recover_expired_run` 租约丢失出错时 | 各自的事务 |

并成一个接口，五个方法都在（`agent/extensions.py` 里结局那一组接口之后，`Claim` 之后定义，因为 `reserved_locked` 的注解要用它）：

- **每个方法都可选。** 用交互那边的规则：调用点按注册顺序只调用定义了这个方法的参与者，Protocol 自己的空方法不算（`_defining` / `_INTERACTION_STUBS`）。结局原来的三个调用点是"每个参与者都调"，并进来之后通知插件的 `RunNotices` 只有 `finished_locked`，照旧调会 `AttributeError`，所以三个调用点也改成 `_defining`。对已注册的实现结果不变：`TaskRunParticipant` 三个方法都定义了，照常被调。
- **五个调用点函数放在一起**（`run_reserved_locked`、`run_recovered_locked`、`run_released_locked`、`run_cancel_requested_locked`、`run_finished_locked`），在交互那一节，紧挨着 `_defining`。
- **每个调用的位置和事务都没动**：驱动的三处调用还是结局分支写的那一行，提问运行时的两处还是交互分支写的那一行。
- **实现没有合并。** 助理有两个参与者：`assistant.plugin.TaskRunParticipant`（`assistant.control`，预留、接管、释放）和 `assistant.interaction.AssistantRuns`（`assistant.report_stop`，停止）；通知插件有 `RunNotices`（`notifications.runs`，结束）。它们定义的方法互不重叠，所以注册顺序不影响任何调用点。生产注册表里的顺序是 `assistant.control`、`assistant.report_stop`、`notifications.runs`。
- 新测试 `test_kernel_outcomes.py::test_a_run_participant_defines_only_the_methods_it_needs`：一个只定义 `finished_locked` 的参与者和一个继承 Protocol、只覆盖 `released_locked` 的参与者，五个调用点只调到各自定义了的那两个。

后来改动 b 把驱动的停止也接到 `cancel_requested_locked` 上，并给它加了返回值（见下）。

## 合并后的改动

每项一个提交，每次都跑了 `make check-kernel`（25 项通过）和直接相关的测试。

| 项 | 提交 | 改了什么 |
|---|---|---|
| a | `e965567e` | 应用答案前的挂起改走 `HoldCheck` 的 `HoldPoint.ANSWER_APPLY` |
| b | `31373b85` | `driver.request_abort` 的汇报停止改走 `RunParticipant.cancel_requested_locked` |
| c | `5f70df23` | 剩下的 `kind == "assistant"`：只剩 Inbox 一处，不改，加注释说明 |

### a. 应用答案前的挂起

交互分支留下的是 `QuestionInteraction.defer_answers_locked`，返回布尔值；助理的实现是 `held_task_locked(db, session, lock=True)`，状态是 `paused` / `resuming` 就返回 True。

改成 `apply_answers` 在同一行问 `hold_locked(db, session, HoldPoint.ANSWER_APPLY, lock=True)`，不是 None 就把答案全部留着。助理的 `TaskHoldCheck.held_locked` 做的是同一个调用（没有 claims 时 `resume_command_id` 是 None，和原来不传一样），只在 `ANSWER_APPLY` 这个点按状态过滤：`paused` / `resuming`（新常量 `ANSWER_DEFERRING_STATES`）才返回挂起，其余（`canceled`、`unavailable`、`continuation_expired`）返回 None，答案照常应用，和原来一样（之后的工作照旧由别的挂起点拦住）。

- 事务：同一个 `runtime.transaction` 的 `db`。
- 位置：锁住会话行之后、读任何提问行之前（`test_question_interaction` 里记录的顺序是"挂起检查、复核、应用后"，挂起检查拿到的 `db` 在事务里，`lock=True`）。
- 加锁顺序和 SQL：同一个函数、同样的参数，所以 `AssistantTask … FOR UPDATE` 还是在会话行之后、提问行之前。锁竞争测试里"应用和暂停"的两种先后在 PostgreSQL 上都过（见下）。
- 删掉了 `QuestionInteraction.defer_answers_locked`、`answers_deferred_locked` 和助理那边的实现；"暂缓"仍然不是 `HoldCheck` 的字段：结局分支说过只有这一处要暂缓，现在由 `HoldPoint.ANSWER_APPLY` 的约定表达（"在这里只返回会让答案暂缓的挂起"），状态名留在助理里。
- 测试：`test_question_interaction.py` 的两个用例改成注册一个记录用的挂起检查；新加 `test_the_assistant_holds_saved_answers_only_while_its_task_is_paused`（五种状态）。

### b. 驱动的汇报停止

`driver.request_abort(reason="user_stop")` 写完停止请求后，原来在 `kind == "assistant"` 分支里自己找运行 id（没给 `expected_run_id` 时读一次 `agent_driver_states.run_id`）、调 `assistant.report_stop.stop_report_locked`，返回 True 才作废提问、撤销运行、会话置空闲。

现在同一位置调 `run_cancel_requested_locked(db, stopped_session, expected_run_id=expected_run_id)`。为了让驱动知道"参与者是否自己收掉了这次运行"、收的是哪一次，`cancel_requested_locked` 改为返回它收掉的运行 id（否则 None），`expected_run_id` 可以是 None（交互式停止：会话当前的那次运行）。`run_cancel_requested_locked` 照旧调用每个定义了它的参与者，返回第一个非 None。

- 助理的 `AssistantRuns.cancel_requested_locked`：先判断会话类型（不是助理就返回 None，不发任何语句），再用和驱动原来一样的表达式补上运行 id（`expected_run_id or` 读一次 `agent_driver_states.run_id`），调 `stop_report_locked`，收掉了才返回那个 id。所以助理会话上语句和顺序完全一样，普通会话上也没有多出语句。
- `question.runtime.cancel_session` 不看返回值（它无论如何都作废并置空闲），和原来一样。
- 事务位置不变：停止的事务里、会话行 `FOR UPDATE` 之后、驱动状态的 UPDATE 之后。
- 内核对 `assistant` 的 import 少 1（`agent/driver.py` → `assistant.report_stop`）。驱动里再没有 `kind == "assistant"`。
- 测试：`test_question_interaction.py` 加了驱动停止的调用点（在事务里、停止请求已写、`expected_run_id` 是 None；返回 id 时撤销运行并置空闲，返回 None 时都不做）和助理实现的四种情况（不是助理不发语句；交互式停止读一次运行 id；精确停止不读）。`test_assistant_report_stop_{crash,fence,settlement,acceptance}`、`test_assistant_reporting`、`test_turn_abort`、`test_agent_driver`、`test_run_fencing_execution`、`test_prompt_singleflight` 都过。

### c. 剩下的会话类型分支

任务里列的三处，合并后的状态：

| 位置 | 状态 |
|---|---|
| `question/runtime.py` ~767（取消会话时结算汇报） | 合并 2 已经挪进助理：`AssistantRuns.cancel_requested_locked` 里判断 `session.kind`。内核里没有了 |
| `question/continuation.py` ~161（主会话的答复经 Inbox 续跑） | 合并 2 已经挪进助理：`AssistantQuestions.resumes_through_inbox`。内核里没有了 |
| `agent/inbox.py` ~504（现在 510：关联了 Task 的普通会话只能经任务输入，否则 `ASSISTANT_LINK_CHANGED`） | **没改**，加了一段注释（`5f70df23`） |

Inbox 那一处不改的理由：它判断的不是助理这个类型怎样，而是助理对**其他所有类型**的会话的一条受理规则（被 Task 关联了的会话只收这个 Task 的输入）。条件里那句 `owner.kind != "assistant"` 只是把助理主会话自己排除在外。

- 做成会话类型策略，只能在内核默认的 `PlainSessionKind` 上加一个"可以被 Task 关联"的属性，规则本身（查 `assistant_tasks` 和 `task_link` 命令、`origin_ref.task_id` 豁免、`system_recovery` 豁免、抛 `AssistantError`）还得留在内核里。行为能一样，但只是把比较换了个写法，import 一条不少，还让内核的默认策略带上一条助理的规则。
- 合适的接口是受理输入时在事务里的准入检查（试探 (i) 的 `LockedAdmissionGuard`；和结局的 `UNLINKED` 令牌在 `reserve_run` 里做的事相近，但查询和豁免都不同），也就是一个新的 `HoldPoint` / 调用点，属于新的重构，这一波不做。

合并后内核里 `kind == "assistant"` / `!= "assistant"` 只剩这 1 处（`main@a71883bf` 是 33 处）。`question/continuation.py:132` 的 `answered_by.kind == "assistant"` 是答复来源的类型，不是 `Session.kind`；`api/sessions.py` 里助理自己的界面字段 `assistant_managed` 那 2 处留在接口层（会话类型分支的决定）。

## 数字

**内核对上层的 import**（每次合并后重新生成基线，只降不升）：

| 时点 | 总数 | assistant | sandbox | tool | light | project | notifications | skill | assets | cron |
|---|---|---|---|---|---|---|---|---|---|---|
| `main@a71883bf` | 192 | 131 | 24 | 9 | 8 | 7 | 7 | 4 | 1 | 1 |
| 合并 1（结局，`7e08f3cf`） | 162 | 101 | 24 | 9 | 8 | 7 | 7 | 4 | 1 | 1 |
| 合并 2（交互，`f931c2f4`） | 130 | 76 | 24 | 9 | 8 | 7 | 0 | 4 | 1 | 1 |
| 合并 3（会话类型，`810a282e`） | 99 | 47 | 24 | 9 | 6 | 7 | 0 | 4 | 1 | 1 |
| 改动 a（`e965567e`） | 99 | 47 | 同上 | | | | | | | |
| 改动 b（`31373b85`） | 98 | 46 | 24 | 9 | 6 | 7 | 0 | 4 | 1 | 1 |
| 最终（c 只加注释） | 98 | 46 | 24 | 9 | 6 | 7 | 0 | 4 | 1 | 1 |

和各分支自己记的一致：结局 −30（全是 assistant），交互 −32（assistant 25、notifications 7），会话类型 −31（assistant 29、light 2）。三个分支去掉的互不重叠，合起来 −93；改动 b 再 −1。按层：`main` 是 exec+ext 36、platform-services 16、products 140；最终是 exec+ext 36、platform-services 9、products 53，全部跨包，`tool/` 内部 0。

内核里还 import `assistant` 的 46 条按文件：`agent/inbox.py` 18、`agent/loop.py` 11、`agent/recovery_service.py` 7、`agent/attachment_delivery.py` 3、`agent/hooks.py` 2、`agent/effect_ledger.py` 2、`session/agent_event_log.py` 1、`agent/recovery.py` 1、`agent/compaction.py` 1。`question/`、`permission/`、`session/session.py`、`agent/driver.py`、`agent/processor.py`、`agent/llm.py`、`agent/agent.py` 都是 0。

**`kind == "assistant"` 分支**：内核 33 → 1（`agent/inbox.py:510`，见改动 c）；`api/` 8 → 2。

**行数**：

| 文件 | `main@a71883bf` | 现在 |
|---|---|---|
| `agent/loop.py` | 3,464 | 3,425 |
| `agent/extensions.py` | 1,296 | 2,399 |
| `agent/inbox.py` | 2,408 | 2,415 |
| `agent/driver.py` | 1,536 | 1,541 |
| `question/continuation.py` | 456 | 423 |
| `question/runtime.py` | 828 | 822 |
| `permission/permission.py` | 829 | 822 |

和 `main@a71883bf` 比，`backend/` 不含 `tests/` 37 个文件，加 2,440 行、删 558 行；测试 23 个文件，加 2,332 行、删 78 行。

**每轮的 SQL 和提交**（`test_kernel_turn_sql_budget.py`，`-s` 量的预热两轮后的第 3 轮）：四个场景都正好等于 `BUDGET`，和 `main@a71883bf` 一样：现状纯文本 216 / 54，现状带一次工具 341 / 93，生产配置纯文本 255 / 62，生产配置带一次工具 381 / 102。三个分支都说自己条数不变，合并和三处改动之后也没有变，`BUDGET` 没动。

**`make check-kernel`**：每次合并、每个改动之后都是 25 项通过（依赖方向、SQL 门槛、`tests/replay` 逐字节相同；没有重录回放）。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree（`agent.__file__`、`assistant.__file__` 核对过；主干导出那边核对过解析到导出），`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、Docker、Redis。对照的是 `main@a71883bf` 的整棵树导出（`git archive`，含 `container/`、`deploy/`、`frontend-v2/`、`docs/` 等），放在临时目录。这一次机器上没有别的代理在跑测试，PostgreSQL 也只有这一组在用。

**合并和改动过程中的定向测试**：每次合并后跑三个分支钉住现状的测试（异常→结局的表 `test_assistant_outcomes`、挂起点的事务位置 `test_assistant_hold_sites`、选 agent 和再走一步 `test_assistant_turn_policy`、`test_kernel_outcomes`、交互挂点的调用位置 `test_question_interaction`、锁竞争 `test_interaction_lock_contention`、会话类型和旧判断的对照 `test_session_kind_policy`），加上 `test_prompt_structure`、`test_chat_identity`、`test_light_assistant_awareness`、`test_assistant_compaction`、`test_assistant_attachment_recovery`、`test_billing_plugin`、`test_tool_pipeline`、`test_memory_plugin` 和 `test_durable_questions` 等；合并 3 之后 409 个里只有 `test_assistant_turn_policy` 的 2 个因为手工 `_Run` 缺 `kind_policy` 失败，补上后全过。改动 a 之后另跑了调用 `apply_answers` 的 20 个文件（344 个全过），改动 b 之后跑了汇报停止、驱动、停止相关的 11 个文件（115 个全过）。

### 内核相关的那一批（SQLite）

`baseline-tools/` 的选法选出依赖内核的文件：本分支 401 个（主干 394 个，加 7 个新文件），再加上 import 了 `main`、`assistant`、`api`、`light`、`notifications` 而不 import 内核的、或文件名带 `assistant` 的 94 个，本分支 495 个、主干 488 个。一个文件一个 pytest 进程，600 秒上限，两棵树各 4 批、共 8 批并行，实际 21 分钟（09:36–09:57），各文件耗时合计本分支 4,835 秒、主干 4,867 秒。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 | 超时 |
|---|---|---|---|---|---|---|---|
| 本分支，原有的、依赖内核的 | 394 | 5,652 | 5,612 | 1 | 0 | 39 | 0 |
| 主干，同样的 394 个 | 394 | 5,644 | 5,604 | 1 | 0 | 39 | 0 |
| 本分支，新文件 7 个 | 7 | 195 | 195 | 0 | 0 | 0 | 0 |
| 本分支，另加的 | 94 | 1,138 | 1,068 | 1 | 63 | 6 | 0 |
| 主干，同样的 94 个 | 94 | 1,138 | 1,068 | 1 | 63 | 6 | 0 |
| 本分支合计 | 495 | 6,985 | 6,875 | 2 | 63 | 45 | 0 |
| 主干合计 | 488 | 6,782 | 6,672 | 2 | 63 | 45 | 0 |

逐文件、逐用例比对，两边失败和出错的用例完全相同，没有新失败，也没有修好的：

- `test_browser_action.py::test_whole_sequence_deadline_stops_work_before_lease_expiration`：已知不稳定，两边都失败。
- `test_assistant_intro.py::test_choosing_the_default_is_a_decision_and_a_profile_from_before_keeps_its_choices`：主干上本来就失败。
- `test_skill_install_safety.py` 63 个出错：共享的 `.venv` 里没有 `psutil`，两边一样；没有装。
- 已知只给 2 秒的 `test_assistant_submission_receipts`、`test_assistant_budget::test_deadline_during_tool…` 和 `test_run_fencing_delegation` 的撤销用例这次两边都过。
- 跳过的 45 个都要 PostgreSQL（记忆授权的 postgres 参数 19 个、计费 5 个、推送 3 个、轨迹管道 2 个，其余是助理和提问的并发、MVCC、行锁用例）。

共有文件里用例数不同的只有两个，都是结局分支给现有文件加的参数化用例：`test_assistant_attachment_recovery` 15 → 18、`test_assistant_compaction` 8 → 13。新文件：`test_kernel_outcomes` 15（分支 14 加合并时的 1）、`test_assistant_outcomes` 103、`test_assistant_hold_sites` 11、`test_assistant_turn_policy` 26、`test_question_interaction` 18（分支 7，改动 a 改了 2 个、加 5 个，改动 b 加 6 个）、`test_interaction_lock_contention` 13、`test_session_kind_policy` 9，全过。

### 要 PostgreSQL 的测试

本机 PostgreSQL 18，当前系统用户、本地连接不要密码。每组每棵树新建一个库，名字都以 `_w3int` 结尾（满足各夹具的前缀要求，例如 `openbox_questions_main_w3int`、`openbox_assistant_test_branch_w3int`），推送那组的库事先用各自那棵代码树的 `Base.metadata.create_all` 建表；一个文件一个进程，900 秒上限；先把主干导出的所有组跑完（09:58–10:11），再跑本分支（10:11–10:25），两边从不同时跑。跑完只删了这 18 个 `_w3int` 库，本机原来只有 `postgres` 和两个模板库，现在也是。锁竞争测试文件原样复制进了主干导出（和交互分支的做法一样，文件在合并后没有改过）。

| 组（环境变量） | 文件 | `main@a71883bf` | 本分支 |
|---|---|---|---|
| 持久化问题（`OBX_QUESTION_TEST_DATABASE_URL`）：`test_durable_questions` 和 import 它夹具的文件，去掉强制 SQLite 的 SQL 门槛、回放、基准 | 主干 36 / 本分支 37 | 430 个：427 通过，3 跳过 | 共有的 36 个：430 个，426 通过，1 失败（见下），3 跳过；新的 `test_question_interaction` 18 个全过 |
| 助理（`ASSISTANT_TEST_DATABASE_URL`）：用 `assistant_database` 夹具、带"要 PostgreSQL"判断或读这个变量的文件（全部 166 个已知不是 PostgreSQL 干净的，只跑这一部分） | 主干 28 / 本分支 29 | 452 个：448 通过，3 失败，1 跳过 | 共有的 28 个：同左，逐个用例相同；`test_assistant_hold_sites` 11 个全过（含每处 `FOR UPDATE` 的断言） |
| 推送（`PUSH_TEST_DATABASE_URL`）：`test_mobile_push_postgres`、`test_mobile_notification_events` | 2 | 21 个全过 | 同左 |
| 计费（`BILLING_TEST_POSTGRES_URL`）：`test_billing_postgres`、`test_admin_billing_postgres` | 2 | 7 个全过 | 同左 |
| 记忆授权（`MEMORY_TEST_POSTGRES_URL`）：`test_memory_authority_v2` 和用它夹具的 12 个文件 | 13 | 244 个：243 通过，1 跳过 | 同左 |
| 锁竞争（`ASSISTANT_TEST_DATABASE_URL`）：`test_interaction_lock_contention` × 5（助理那组里 1 次，另外 4 次各用一个新库） | 1 | 13 通过 × 5 | 13 通过 × 5 |

- 助理组两边相同的 3 个失败：`test_assistant_memory_v2::test_the_reply_records_which_memories_its_message_brought_up`（要模型密钥，基线里的环境类）、`test_assistant_report_stop_acceptance` 的两个参数（`queued_stop`、`running_stop`，共用一个库不清理造成的计数断言，交互分支记过同一个文件）。
- 本分支提问组唯一的失败：`test_dispatch_freshness.py::test_combined_tool_boundary_keeps_both_fences_fresh[deleted]`，`assert len(statements) == 1` 得到 2：这个用例在整个引擎上数语句，参数分支之前的那段对所有参数都一样，多出的一条是同一时刻别的连接上的语句（租约监视之类）。在同一个库上两边交替各重跑整个文件 5 次：主干 18 × 5、本分支 18 × 5 全过。判为原有的时序不稳定。
- 跳过的都不是缺库：提问组 3 个、记忆组 1 个、助理组 1 个两边相同。
- `test_durable_questions` 的 teardown 死锁这次两边都没出现（主干导出没有交互分支的夹具修复，这个问题本来就是偶发的）。

没跑的要 PostgreSQL 的组：记忆 wiki、记忆管道、轨迹存储和 worker、视频、管理端 Skill、主干对等。这一波没有改它们测的代码。

### 行为评测的假模型跑法

`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，开关全关，同一条命令在本分支和 `main@a71883bf` 的导出上各跑一次（评测的插件名单在交互分支加了通知插件）。

| | 本分支 | `main@a71883bf` | 前几波记的 |
|---|---|---|---|
| 次数 / 完成 | 24 次，20/20 完成，4 个等人工 | 同左 | 同左 |
| 每次步数 | 2.92 | 2.92 | 2.92 |
| 每次 token | 20,314 | 20,314 | 20,314 |

逐次比对（规整掉 ULID、时间戳和耗时之后）：24 次的完成判定、指标、工具序列、工具轨迹、最终回复、卡片、结束原因全部相同，汇总里只有墙钟不同（6.97 秒对 7.02 秒）。

## 没做的

- 三个分支各自"留下的"事项都没动（`inbox.py` 的 18 条、`recovery_service.py` 的 7 个恢复函数、回合预算的 `RunGuard`、资源控制、`r.assistant_view` 这个名字等），只做了要求的 a、b、c，并在 `assistant-outcomes.md`、`assistant-interaction.md`、`assistant-session-kind.md` 里对应的行标了"合并时已改"。
- 改动 c 没有做 Inbox 受理时的准入接口（理由见上）。
- 真实模型评测：本地没有模型密钥，也不在这一波的范围里。
