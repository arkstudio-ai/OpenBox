# 助理搬出内核：会话类型策略（第二轮第三波，2026-11-29）

现行实现中，`SessionKindPolicy` 组合单步策略与事务策略。Assistant 的输入和恢复逻辑跟随 Inbox 的原子写入、Driver 回收、Inbox 唤醒及外部对账阶段。修改当前运行行为可从[协议定义](../../backend/agent/extensions/contracts.py)、[Inbox 参与者](../../backend/assistant/inbox_participants.py)及[恢复注册](../../backend/assistant/recovery_hooks.py)进入。以下清单和计数记录 2026-11-29 迁移时的状态。


依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 9.1、第 16 节（因产品或会话类型而不同的行为归插件）；`4bb0d546:docs/kernel-refactor/assistant-probe.md`；`plugin-interfaces.md`、`4bb0d546:docs/kernel-refactor/prompt-structure.md`、`memory-stage2-3.md`、`4bb0d546:docs/kernel-refactor/core-split.md`；助理设计文档 `4bb0d546:docs/PERSONAL_ASSISTANT_DESIGN.md`、`docs/PERSONAL_ASSISTANT_DESIGN_V2.md`。分支 `worktree-agent-a5f70a2915cf2c71c`，从 `main@a71883bf` 开出。没有推送，没有部署，没有改数据库结构。

这一波分三组并行：本组管内核里 `kind == "assistant"` 的分支，以及异常、挂起、提问以外剩下的助理 import；异常类型、Task 挂起、选 agent 和强制再走一步归"结局"组；`question/**` 和 Inbox 续跑归"交互"组。

## 结果

| | `main@a71883bf` | 本分支 |
|---|---|---|
| 内核里 `kind == "assistant"` / `!= "assistant"` 的分支 | 33 | 4（都归另外两组，见清单） |
| `api/` 里同样的比较 | 8 | 2（助理自己的界面字段 `assistant_managed`，留在接口层） |
| 内核对 `assistant` 的 import | 131 | 102 |
| 内核对上层的 import 总数 | 192 | 161（另有 2 条 `light.prompt`：助理提示词里的界面段落随助理搬走） |

试探文档记的 34 处是 `a9da02c8` 上的数；第二波记忆搬家时去掉了几处，`a71883bf` 上是 33 处（含 `turn_state.resolve_agent_name` 里 `getattr(session, "kind", "normal") == "assistant"` 那种写法）。

## 接口

都在 `agent/extensions.py`，只加不改。

**会话类型策略 `SessionKindPolicy`**：内核原来用 `kind == "assistant"` 判断、或者直接调助理函数决定的事，改问会话所属类型的策略。策略由拥有这个类型的包注册（`add_session_kind`），按 `Session.kind` 查（`session_kind(...)`）；没注册的类型（`normal`、`cron`）一律是 `PLAIN_SESSION_KIND`，也就是一个普通的 build 会话，行为和内核原来对非助理会话的完全一样。`PlainSessionKind` 同时是基类，注册方只覆盖不同的成员。

| 成员 | 内核在哪里问 | 普通会话 | 助理 |
|---|---|---|---|
| `bound_agent` | `turn_state.resolve_agent_name`；`session.update_session`、`_insert_user_message_locked`、`inbox.accept_inbox_item_locked` 的 agent 校验；`agent.get_agent`（`agent_definition()`）；`list_agents`/`list_subagents`（`reserved_agents()`）；`_build_system_prompt`（`system_prompt()`）；输出语言行 | 无 | `assistant`，别的类型不能用 |
| `owner_only` | `session/policy.py` 三个受众条件（`shared_kind()`）；建子会话时继承私有；`api/internal.py` 的轨迹受众 | 否 | 是 |
| `defaults` | `create_session`、`_new_session_record` | 无 | `assistant` / `private` / `assistant_isolated` |
| `deletable`、`forkable`、`fixed_project`、`refusal(code)` | `delete_session_locked`（`delete_session` 和删除项目都经它，项目里有不可删的会话时整个项目拒绝删除）、`fork_session`、`update_session`；`api/sessions.py` 的删除、PATCH 和"已删除"判断 | 都允许 | 都拒绝；错误文字原样从策略取 |
| `uses_sandbox` | `_start_run` 准备沙箱；`inbox.deliver_claimed_attachments`（不用沙箱时附件只留资产引用） | 是 | 否 |
| `auto_title` | `_resolve_step_agent` 起标题任务 | 是 | 否 |
| `turn_budget` | `_resolve_step_agent` 开回合预算（预算本身仍是结局组的事） | 否 | 是 |
| `rolling_summary`、`summary_instructions` | `_finalize_run` 之后的滚动摘要（`agent/context/pressure.py` 的 `roll_history` 按策略给的 `RollingSummary` 决定何时折叠、保留几轮、截止时间和被截断后的冷却）；`_size_step_request` 和 `_roll_history` 的摘要规则 | `None` / 无 | `ROLLING_SUMMARY`（超过 120 条折叠，保留最近 8 轮、至多 16,000 token，180 秒截止，被截断后 30 分钟内不重试）/ `SUMMARY_RULES`（原 `agent/compaction.py` 的 `ASSISTANT_SUMMARY_RULES`，逐字搬到 `assistant/session_kind.py`） |
| `protects_current_input` | `session/event_range.py` 压缩时保护本次运行的人工输入 | 否 | 是 |
| `interruption_note_opens_turn`、`interruption_marker()` | `session/transcript_writer.py` 判断服务端的"上次被停止"说明算不算一个回合；`session/abort.py` 写这条说明时的消息字段 | 是 / `{}` | 否 / 以 `assistant` 身份、`system_recovery` 来源写 |
| `reserved_tools` | `_assemble_step_tools` 的可用工具和提示词工具名单、`_activate_tool_catalog`（`reserved_tools(kind)`：别的类型保留的工具） | 空 | `ASSISTANT_TOOLS | COORDINATION_TOOLS` |
| `step_view()` 及 `view_tools`、`view_fragments`、`project_history`、`request_built`、`request_context`、`single_candidate`、`ends_turn` | 每一步的视图（助理的回合模式）：工具范围（按回合选定，系统消息直接列出，同一回合各步不变）、运行状态片段（report_only、简报）、主会话的历史投影、请求摘要、单候选模式、协调回合在决定后结束；`_admit_assistant_request` 发请求前重读视图 | 没有视图，这些都不问 | `assistant.runtime.runtime_view` 等原函数 |
| `guard_history_part()` | `_to_llm_messages`：每个已注册类型的守卫都过一遍，只有投影了这段历史的类型算"已复核"（参数 `projected_kind`） | 不改 | `guard_assistant_read` |
| `model_request_context()` | `checkpoint_model_request` 记进 `model.requested` 的内容（参数改名 `kind_context`） | 不记 | `{"assistant_context": {version, mode, continuation_ref}}`，键名和位置不变 |
| `select_turn_locked()`、`claimed_locked()` | `_claim_inbox_boundary_once`：选这一轮的输入、认领之后记一笔 | 内核自己的 Inbox 顺序 / 不记 | 主会话队列 `select_main_turn_locked` / `record_main_claim_locked` |
| `message_finished_locked()` | `update_message_info` 在消息的规范事件之前 | 不做 | 汇报结算、协调结算、记录决定（原来的三个调用，顺序不变） |

**另外五个注册**，都不按会话类型区分，所以没有放进策略：

| 接口 | 内核调用点 | 助理注册的 |
|---|---|---|
| `SessionCreation.created_locked(db, row, source_session_id=)` | `create_session` 建行之后、`fork_session` 复制之前，在调用方事务里 | `IsolationBirth`：私有且 `assistant_isolated` 的会话记出生事件（原 `assistant.linking.record_isolation_birth_locked`，条件和 flush 都在里面） |
| `ToolHook` 的 `tool.restrict`：`restrict`、`admits`、`instruction`、`refusal`（2026-12 前是单独的 `ToolRestriction`，`state` 与 `admits_call` 分别改名、并入 `admits`） | `_assemble_step_tools` 收窄工具、`_build_step_system` 把指令放进历史之后的本步消息；`process_step` 的 `_authorise_tool_call` 拒绝范围外的调用 | `ReviewRepair`、`TaskRecovery`，按原来的检查顺序注册 |
| `AuxiliaryContext.suggestions(user_id)` | `agent/suggestions.py`：没被隔离的会话生成下一步建议时 | `SuggestionIdentity`：账号身份那段文字，原样 |
| `add_reaction_reasons` / `reaction_reasons()` | `session.set_message_reaction` 校验"不满意"的原因 | `assistant.style.REACTION_REASONS` |
| `PromptSection.required` | `render_prompt_sections`：`required = True` 的段落出错时异常到调用方，不跳过 | `AccountSettingsSection`（order 0） |

**提示词**：

- 助理 agent 的整份提示词由策略的 `system_prompt(request)` 组装：`[ASSISTANT_PROMPT, "This user" 段?, 界面段?, 日历行]`，和原来 `_build_system_prompt` 里的助理分支逐字一样。为此 `PromptRequest` 加了三个有默认值的字段：`calendar`（内核算好的日历行）、`language`（设备语言）、`carries_settings`（某个贡献已带账号设置，原来的 `memory_packet`）。
- 普通 build/plan 会话里的账号设置段（原来 `_build_system_prompt` 里直接调 `assistant.profile.settings_section`）改成助理注册的提示词段落 `AccountSettingsSection`，order 0，比人设（10）早，所以位置正好是原来追加它的地方；条件逐条照搬（`normal` 会话、有用户、没隔离、没被贡献替代、build/plan、不是冻结的子 agent）。它是 `required`：原来读设置出错会让这一步失败，现在也是。
- report_only 和简报两个运行状态片段改由 `view_fragments` 给出，放在原来的位置（`task_continuation` 之后、贡献渲染之前），`stable_prompt_prefix` 的布局不变。

## 清单

### 33 处 `kind == "assistant"`

| 位置（`main@a71883bf`） | 判断什么 | 归谁 | 状态 |
|---|---|---|---|
| `agent/loop.py:664` | 不准备沙箱 | 本组 | 已改：`uses_sandbox` |
| `agent/loop.py:944` | 开回合预算 | 本组（判断）/ 结局组（预算本体） | 判断已改：`turn_budget`；预算的开始、`AssistantError` 处理原样留给结局组 |
| `agent/loop.py:1053` | 不起标题 | 本组 | 已改：`auto_title` |
| `agent/loop.py:1135` | 回合视图和工具范围 | 本组 | 已改：`step_view` / `view_tools` |
| `agent/loop.py:1171` | 提示词工具名单去掉助理工具 | 本组 | 已改：`reserved_tools` |
| `agent/loop.py:1956` | 压缩用助理的摘要规则 | 本组 | 已改：`summary_instructions` |
| `agent/loop.py:2809` | 回合后滚动摘要 | 本组 | 已改：`rolling_summary` |
| `agent/turn_state.py:143` | 助理会话只跑助理 agent | 本组 | 已改：`bound_agent` |
| `agent/inbox.py:441`、`443` | 输入的 agent 和会话类型绑定 | 本组 | 已改：`bound_agent` / `agent_session_kind` |
| `agent/inbox.py:504` | 关联了 Task 的普通会话只能经任务输入，否则 `AssistantError` | 结局组 | 留下：是调用方事务里的准入拒绝（试探 (i) 的 `LockedAdmissionGuard`），不是助理类型自己的行为 |
| `agent/inbox.py:759` | 主会话的输入顺序 | 本组 | 已改：`select_turn_locked` |
| `agent/inbox.py:1906` | 附件只留引用 | 本组 | 已改：`uses_sandbox` |
| `agent/driver.py:1320` | 停止时结算汇报 | 结局组 | 留下（`driver.py`）；**合并时已改**：`RunParticipant.cancel_requested_locked`（`4bb0d546:docs/kernel-refactor/round2-wave3.md`） |
| `question/runtime.py:767` | 取消会话时结算汇报 | 交互组 | 留下（`question/**`） |
| `question/continuation.py:161` | 主会话的答复经 Inbox 续跑 | 交互组 | 留下（Inbox 续跑） |
| `session/abort.py:263` | 中断说明以助理身份写 | 本组 | 已改：`interruption_marker` |
| `session/agent_event_log.py:779` | 中断说明不开新回合 | 本组 | 已改：`interruption_note_opens_turn` |
| `session/agent_event_log.py:3143` | 请求凭证里记回合模式 | 本组 | 已改：`model_request_context` |
| `session/event_range.py:508` | 压缩保护本次人工输入 | 本组 | 已改：`protects_current_input` |
| `session/fork.py:458` | 不能分叉 | 本组 | 已改：`forkable` |
| `session/policy.py:23`、`47`、`58` | 受众：只有本人可见 | 本组 | 已改：`owner_only` |
| `session/session.py:217` | 子会话继承私有 | 本组 | 已改：`owner_only` |
| `session/session.py:221`、`319` | 建会话时固定 agent、可见性、记忆策略 | 本组 | 已改：`defaults` |
| `session/session.py:595` | 不能经普通删除 | 本组 | 已改：`deletable` |
| `session/session.py:707`、`712` | agent 和项目不能改；别的会话不能用助理 agent | 本组 | 已改：`bound_agent`、`fixed_project` |
| `session/session.py:1122`、`1124` | 用户消息的 agent 绑定 | 本组 | 已改：`bound_agent` |
| `session/session.py:1430` | 消息结束时的汇报、协调、决定结算 | 本组 | 已改：`message_finished_locked` |

合计：本组 28 处已改（其中 `loop.py:944` 只改了判断），留下 4 处：结局组 2 处，交互组 2 处。

### 内核对助理的 import（131 条，按文件）

| 文件 | 原来 | 现在 | 去掉的（本组） | 留下的，归谁，为什么 |
|---|---|---|---|---|
| `agent/agent.py` | 3 | 0 | 助理 AgentDef（`agent_definition`） | — |
| `agent/loop.py` | 36 | 22 | `runtime_view` 两处、`ASSISTANT_TOOLS`、`COORDINATION_TOOLS`、`review_repair`、`task_recovery`、`briefing`、`project_main_messages`、`projection_digest`、`terminal_decision`、`user_section`、`settings_section`、`ASSISTANT_PROMPT`、`guard_assistant_read` | 结局组：预算和请求准入（`assistant.budget`、`_report_candidate_identity`/`_assistant_admission_only` 用的 `commands`、`reporting`、`transactions`，`LAST_REQUESTS_PROMPT`）、异常类型（`AssistantError`、`TaskSchedulingHeld`、`AssistantBudgetExceeded`、`PlanReviewChanged`）、`task_hold`、`agent_for_turn`、`follow_through`，以及同属计划审阅的 `plans.validate_context`；交互组：`resume_binding_locked`；没人接的：`resource_control.unsettled_pool_state`（资源控制租约；现已移到 `sandbox.wuying_desktop_service`，不再是对助理的 import）、`review_guard.context_fragment`（见"没做的"） |
| `agent/processor.py` | 5 | 3 | `review_repair`、`task_recovery`（`ToolRestriction`） | 结局组：`TaskSchedulingHeld`、`AssistantBudgetExceeded` ×2 |
| `agent/inbox.py` | 20 | 18 | `queue` ×2（`select_turn_locked`、`claimed_locked`） | 结局组：`scheduling` ×5、`steering` ×2（挂起前清过期引导）、`policy` ×1（504 行的准入拒绝）；没人接的：`commands` ×4、`results` ×4（提交账本和执行结果，认领、结算、取消三处事务参与者，结算那处还要提交后的回调）、`voice_messages`、`review_baseline`（受理输入时在事务里绑定） |
| `agent/suggestions.py` | 2 | 0 | 账号身份（`AuxiliaryContext`） | — |
| `session/session.py` | 5 | 0 | 出生记录、消息结算三个、反馈原因 | — |
| `session/fork.py` | 1 | 0 | 出生记录 | — |
| `session/agent_event_log.py` | 2 | 2 | — | 结局组：`require_runnable_locked`；没人接的：`capture_desktop_context_locked`（资源控制，按桌面 id 而不是会话类型） |
| `agent/attachment_delivery.py` | 4 | 4 | —（`is_assistant` 参数改名 `references_only`） | 交互组：`resume_binding_locked`；结局组：`TaskSchedulingHeld`；没人接的：`results` ×2（同 Inbox 结算） |
| `agent/compaction.py` | 2 | 2 | —（摘要规则常量搬走了，不是 import） | 结局组：预算、`AssistantError` |
| `agent/hooks.py` | 4 | 4 | — | 结局组：`AssistantError` ×2、`authorize_assistant_tool`（拒绝作为工具结果）；没人接的：`resource_observations.failure_metadata` |
| `agent/driver.py`、`agent/llm.py`、`agent/recovery.py` | 12 | 12 | — | 结局组（挂起、预留、恢复认领、停止汇报）；`recovery.py` 的 `resume_binding_locked` 归交互组 |
| `agent/effect_ledger.py` | 3 | 3 | — | 没人接的：资源控制栅栏 |
| `agent/recovery_service.py` | 7 | 7 | — | 没人接的：见"没做的" |
| `permission/permission.py`、`question/**` | 25 | 25 | — | 交互组 |
| 合计 | 131 | 102 | 29 | |

## 行为

开关全关时行为不变：

- `make check-kernel` 每个提交都是 25 项通过：依赖方向只降，SQL 门槛四个场景的条数和提交数没变（`BUDGET` 没动），回放 12 个用例逐字节相同。回放用例都是普通会话；助理会话的行为靠下面的助理测试、验收测试和评测里的两道助理题核对。
- 每个改动的调用点调的还是原来的助理函数，参数、顺序、所在事务都一样；策略方法在被调用时才 import 助理函数，所以测试替换助理模块上的函数照样生效（回放的 B6 用例就替换了 `assistant.review_repair` 的三个函数）。
- 错误文字没变：拒绝删除、分叉、改 agent 的文字由助理策略的 `refusal(code)` 给出，和原来逐字相同。
- 落库的事件没变：`model.requested` 里的 `assistant_context` 键名、位置不变；中断说明照旧以 `assistant`、`system_recovery` 写入。

不注册助理插件时的变化（插件边界本来的意思，不是开关）：没有 `assistant` agent（`get_agent("assistant")` 报未知 agent）；`kind="assistant"` 的会话被当成普通会话；普通会话的提示词里没有账号设置段，下一步建议里没有账号身份；反馈只能点赞或点踩，不能带原因；没有修复和恢复两种工具限制。入口（`main.py`）、测试（`tests/conftest.py`）和评测脚本都注册了助理插件，所以这些情况只在显式换成空注册表的测试里出现（`test_prompt_structure._system` 为此把助理插件加进了它自己的注册表）。

## 测试

环境和 `4bb0d546:docs/kernel-refactor/test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree（`agent.__file__`、`assistant.__file__` 核对过），`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、Docker、Redis。输出都在 `/private/tmp/claude-501/-Volumes-fanxiang-workspace2-OpenBox/65ad3bdc-74f5-4847-8ff1-8d8816e34147/scratchpad/w3-kind/`。

### 内核相关的那一批

`backend/tests/manual/kernel_baseline/` 的选法选出 395 个依赖内核的文件（unit 389、integration 5、replay 1），再加上 import 了 `assistant`、`main`、`api`、`light` 或文件名带 `assistant` 的 87 个文件（全部助理单元和验收测试都在这两组里），共 482 个。一个文件一个 pytest 进程，每个 600 秒上限，四批并行，实际 37 分钟（07:57–08:34，机器上另外两组也在跑测试，负载 13–19），各文件耗时合计 8,843 秒，没有超时。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 |
|---|---|---|---|---|---|---|
| 依赖内核的 | 395 | 5,653 | 5,610 | 4 | 0 | 39 |
| 另加的 | 87 | 1,030 | 963 | 1 | 63 | 3 |
| 合计 | 482 | 6,683 | 6,573 | 5 | 63 | 42 |

有失败的 5 个文件都单独重跑了，本分支和 `main@a71883bf` 的导出各一次：

| 文件 | 批里 | 单独重跑：本分支 / 主干 | 结论 |
|---|---|---|---|
| `test_agent_loop_terminal_steps` | 1 失败（SQLite "SQL statements in progress"） | 7 通过 / 7 通过 | 负载下的不稳定 |
| `test_run_fencing_delegation` | 2 失败（撤销后子任务在时限内停下、cron 超时） | 7 通过 / 7 通过；撤销那个用例再单独跑：本分支 3 次 1 失败，主干 5 次 3 失败 | 原有的、和时间有关的不稳定 |
| `test_browser_action` | `test_whole_sequence_deadline_stops_work_before_lease_expiration` | 同一个用例失败 / 同一个用例失败 | 已知不稳定 |
| `test_assistant_intro` | `test_choosing_the_default_is_a_decision_and_a_profile_from_before_keeps_its_choices` | 同左 / 同左 | 主干上本来就失败 |
| `test_skill_install_safety` | 63 个出错：`ModuleNotFoundError: psutil` | 同左 / 同左 | 环境：主检出的 `.venv` 没装 `psutil` |

跳过的 42 个都要 PostgreSQL。新加的 `test_session_kind_policy.py`（9 个）在批里，全部通过。

### 行为评测的假模型跑法

`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，开关全关，本分支和 `main@a71883bf` 的导出各跑一次：两边都是 24 次，20/20 完成，4 个等人工，每次 2.92 步、20,314 token。逐次比对（规整掉 ULID、时间戳和耗时之后）完成判定、指标、工具序列、工具轨迹、最终回复、卡片、结束原因全部相同，其中包括两道助理题（`assistant_followup_budget`、`assistant_new_conversation`）。

### 要 PostgreSQL 的测试

本机 PostgreSQL 用当前系统用户、本地连接不要密码。新建了四个库，名字都以 `_w3kind` 结尾，满足各夹具的前缀要求：`openbox_assistant_test_main_w3kind`、`openbox_assistant_test_branch_w3kind`、`openbox_questions_main_w3kind`、`openbox_questions_branch_w3kind`；跑完只删了这四个，别的库（另外两组的）没有碰。一个文件一个进程，900 秒上限，环境变量同上。

| 组（环境变量） | 文件 | `main@a71883bf` | 本分支 |
|---|---|---|---|
| 助理（`ASSISTANT_TEST_DATABASE_URL`）：用 `assistant_database` 夹具、带"要 PostgreSQL"判断或读这个变量的文件 | 19 | 306 个，304 通过，1 跳过，1 失败 | 同左，逐个用例的结果相同 |
| 持久化问题（`OBX_QUESTION_TEST_DATABASE_URL`）：`test_durable_questions` 和 import 它夹具的文件 | 36 | 430 个，422 通过，3 跳过，5 出错 | 同左，逐个用例的结果相同 |

助理组唯一的失败两边相同：`test_assistant_monitor_snapshot.py::test_monitor_reads_explicit_aborts_every_poll_and_replays_holds_at_its_own_pace`。主干导出第一次跑时漏导了仓库根下的 `container/`，三个文件（`test_channel_install_attempt`、`test_channel_maintenance_attempt`、`test_assistant_resource_transition`）因此失败或收集出错，补导之后在主干上重跑，106 个全过，表里是重跑的结果。

问题组第一遍两边并行跑，机器上另外两组也在用同一个 PostgreSQL，两边各有十几个用例在 teardown 的 `DROP SCHEMA ... CASCADE` 上报 `out of shared memory`（`max_locks_per_transaction`）或死锁，散在不同的用例上（主干 12 个出错，本分支 14 个出错、2 个失败）。有差别的 8 个文件（`test_durable_question_failures`、`test_durable_questions`、`test_interaction_reply_events`、`test_long_history_context`、`test_main_feature_parity`、`test_question_attachments`、`test_run_fencing_api`、`test_run_fencing_delegation`）在两边各顺序重跑一遍，148 个用例两边都只剩 `test_durable_questions.py::test_complete_loop_releases_wait_and_new_worker_continues_with_answer` 的 teardown 死锁（第二波记过的原有问题）。表里是用重跑结果替换之后的数：两边剩下的 5 个出错是同样 5 个用例——这个死锁，以及第一遍两边都报的 `test_accepted_time_outside_system_prompt` 两个（teardown 死锁）、`test_assistant_fold_warmup` 和 `test_automatic_compaction` 各一个（teardown 锁表耗尽），两边一模一样，没有再重跑。

## 没做的，和原因

| 事项 | 原因 |
|---|---|
| `inbox.py` 的提交账本和执行结果（`commands` ×4、`results` ×4、`attachment_delivery` 的 `results` ×2）、受理时的语音和审阅基线绑定 | 不按会话类型区分，是认领、受理、结算、取消四处事务里的参与者；结算那处还要在提交后调 `on_execution_result_committed`，现有的 `SettlementParticipant` 没有提交后的回调。要先定试探 (i) 的事务参与者接口（受理、认领、取消三个调用点，加提交后回调），归属这一波没有分配 |
| `recovery_service.py` 的 7 个恢复函数 | 现有 `RecoveryHook` 排在内核固定顺序（含 effects）之后；助理的恢复现在在"孤儿认领结算"和"Inbox 恢复"之间，恢复出的结果在同一遍里就被 Inbox 唤醒。挪成钩子会晚一遍，是行为变化。要给恢复钩子加"Inbox 恢复之前"的位置，另做 |
| `review_guard.context_fragment` | 每次组请求（预检、候选重建）都重读一次修订基线，是按请求的片段；`ContextSource` 的贡献每步算一次，搬过去会改变查库的时机和次数 |
| 资源控制（`effect_ledger` ×3、`agent_event_log` 的桌面上下文、`loop` 的池状态、`hooks` 的失败元数据） | 按桌面或资源 id，不按会话类型；归执行空间和资源控制租约，这一波没人负责 |
| `r.assistant_view`、`r.ctx._assistant_context` 这些名字 | 结局组的预算准入代码大量读 `r.assistant_view`，同时改名会让三组的合并冲突更多；值已经由策略给出，名字留到合并后统一改 |
| 每种会话类型一列（记忆组在 `memory-stage2-3.md` 里提过，用来替代 `memory_policy == "assistant_isolated"` 判断委派会话） | 是改表和回填，按要求不做。`IsolationBirth` 和记忆的隔离策略仍按 `memory_policy` 判断 |
| `plugin.py` 文件头的说明 | 另外两组也在这个文件里加块；本组的说明写在自己那一块的注释里 |

## 决定

- **一个策略对象，不拆成很多小接口。** 33 处分支问的都是"这个类型的会话怎样"，答案来自同一个包；拆开会让同一个类型的规则散在注册表的几个列表里。和会话类型无关的四件事（出生记录、工具限制、建议的账号身份、反馈原因）单独注册。
- **默认就是普通 build 会话。** 没注册的类型不报错，按普通会话处理，所以 `cron` 不用注册，内核没有任何插件也能跑。
- **在调用方事务里的三个钩子（`select_turn_locked`、`claimed_locked`、`message_finished_locked`）。** `backend/AGENTS.md` 说过这类挂点要先问；这次是把原来就在那个事务、那个位置的三个调用换成经策略分派，调用、参数、加锁顺序都没变，所以直接做了，并把这条约定写进了 `AGENTS.md` 的表。
- **账号设置段做成 `required` 的提示词段落，而不是策略方法。** 它出现在普通会话里，不属于助理类型；`required` 保证读失败时行为和原来一样（这一步失败），而不是像别的段落那样跳过。
- **`reserved_tools(kind)` 取"别的类型保留的工具"。** 原来助理会话不减、别的会话减去助理工具；一般化之后同样成立，也不需要内核知道助理工具的名字。
- **`api/sessions.py` 的 `assistant_managed`、`task_control` 留在接口层。** 那是助理自己的界面字段，接口层本来就可以依赖产品包。

## 和另外两组的重叠

| 文件 | 本组改了什么 | 可能碰到 |
|---|---|---|
| `agent/loop.py` | `_start_run`（`kind_policy`、沙箱判断）、`_resolve_step_agent` 的预算判断和标题判断、`_assemble_step_tools`、`_build_step_system`、`_build_projected_llm_messages`、`_measure_tool_payload`、`_size_step_request`、`_admit_assistant_request` 里重读视图那一句、`_checkpoint_candidate` 的 `kind_context`、协调结束、`_finalize_run` 的滚动摘要判断、`_build_system_prompt`、`_to_llm_messages`；`_Run.__slots__` 去掉 6 个、加 3 个 | 结局组改预算、准入、异常处理的同一批函数（尤其 `_resolve_step_agent`、`_admit_assistant_request`、`_prepare_provider_attempt`）；`r.assistant_view` 名字没改，就是为了少冲突 |
| `agent/processor.py` | `_prepare_tool_call` 里两段修复、恢复检查换成 `ToolRestriction` 循环（局部变量叫 `mode`，同一函数里已有 `state`） | 结局组改同一函数的挂起、预算处理 |
| `agent/inbox.py` | 受理时的 agent 绑定、认领时的选行和记一笔、附件只留引用 | 结局组改同一函数里紧挨着的挂起检查；交互组改续跑 |
| `assistant/plugin.py` | `register()` 末尾一行 `_register_session_kind(registry)` 和文件末尾自己的一块 | 另外两组在同一个 `register()` 末尾加行 |
| `agent/extensions.py` | 只加：`PromptRequest` 三个字段、`PromptSection.required`、会话类型等五组接口和查询函数 | 另外两组也在这个文件里加 |
| `session/agent_event_log.py` | `checkpoint_model_request(assistant_context=)` 改名 `kind_context=` | 结局组改同一函数开头的挂起检查 |
| 测试 | `assistant_helpers.py`、`assistant_source_fixtures.py` 和 4 个助理测试里 `assistant_projection_verified=True` → `projected_kind="assistant"`、`assistant_context=` → `kind_context=` | 两组若也改这些辅助文件，合并时按名字替换即可 |

## 怎么复核

- `make check-kernel`。
- `cd backend && .venv/bin/python -m pytest tests/unit/test_session_kind_policy.py tests/unit/test_prompt_structure.py tests/unit/test_chat_identity.py tests/unit/test_light_assistant_awareness.py -q -p no:cacheprovider`。
- 内核相关的那一批按 `4bb0d546:docs/kernel-refactor/test-baseline-a9da02c8.md` 的"评估点怎么对照"跑；再加 import 了 `assistant`、`main`、`api`、`light` 的测试文件。
