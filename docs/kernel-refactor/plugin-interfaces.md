# 内核插件接口

## 当前生产契约

生产与行为评测都通过 `production_extensions()` 构建注册表，启动校验使用 `verify`。评测替换模型调用观测器并额外注册外部动作准入检查，单步定义和实际调度仍经产品目录。新增产品时，在生产入口声明一次即可参加同配置的装配对照。[装配实现](../../backend/kernel_plugins.py) · [行为评测入口](../../backend/tests/manual/agent_behavior_eval.py)

[公开协议和值类型](../../backend/agent/extensions/contracts.py)、[唯一注册表](../../backend/agent/extensions/registry.py)和[注册校验](../../backend/agent/extensions/validation.py)分别维护。`from agent.extensions import …` 仍导出同一类型与同一注册状态。工具、上下文、运行、输入等分发函数按调用点放在[扩展包](../../backend/agent/extensions/)。应用与独立 worker 先安装生产注册表，缺少[必需登记](#必需登记)时在启动阶段报错。各槽位内名字唯一，提示段和恢复钩子也一样，重名在注册时报错。只提供工具的第三方目录实现 `name` 和 `tools()` 即可。[生产装配](../../backend/kernel_plugins.py)

| 场景 | 注册与调用契约 |
|---|---|
| 增加产品工具或制作流程 | 产品注册 `ToolCatalog`。步内工具限制、提示和终态回执由所选工作流共同提供。先查询专属工作流，只有无人认领时才查询默认工作流。重复认领在该步报错。Light 的默认行为负责普通对话的语言提示和专属工具隐藏。[工作流选择](../../backend/agent/tools/catalogue_sources.py) · [Light 目录](../../backend/light/tool_catalog.py) |
| 确定会话中的操作 | `SessionStepPolicy` 面向单步投影、工具和提示，`SessionTransactionPolicy` 承接事务写入。产品可在已有 `SessionKindPolicy` 上同时实现两者。[会话策略](assistant-session-kind.md) |
| 原子处理输入或交付结果 | Inbox 在自己的事务中分发带类型的事件。订阅者沿用调用方的锁与数据库会话，异常导致事务回滚；提交后才投递需要等到持久化完成的结果。受理函数只收一个不透明的 `options` 映射：每次受理都在计算请求摘要前分发 `InputOptions`，处理器取走自己的键（录音校验后把引用写进 `origin_ref`，视频选择写入摘要字段和 Inbox 行的原有列），没人取走的键拒绝这次输入；领取时分发 `ClaimedInputs`，由处理器把行上的选择写回会话。[Inbox 分发](../../backend/agent/extensions/inbox.py) · [Assistant 订阅](../../backend/assistant/inbox_participants.py) · [视频选择](../../backend/video/tools/model_card.py) |
| 恢复持久任务 | 按 `BEFORE_DRIVER`、`BEFORE_INBOX_WAKE`、`BEFORE_EFFECTS` 注册，分别在回收 Driver、唤醒待处理输入、对账外部副作用之前执行。同一阶段按注册顺序运行。[阶段分发](../../backend/agent/extensions/runs.py) · [生产挂载](../../backend/assistant/recovery_hooks.py) |
| 在会话事件里记录产品事实 | 产品在 `register` 里用 `add_evidence_kinds` 登记自己追加的证据类事件类型，折叠跳过它们，不从中投影消息。内核只列自己的类型。新增产品事件不改内核。追加证据类事件时内核在载荷里写 `ignorable: true`，不认识这个类型的读取方（回滚后的旧版本、没装这个产品的进程）跳过它；没有这个标记的未知类型仍然报错。[事件折叠](../../backend/session/event_fold.py) · [助理的登记](../../backend/assistant/plugin.py) |
| 经副作用账本发送外部请求 | 产品用 `add_effect_adapter` 为每个 `adapter` 名登记一个适配器。`owner_acknowledgeable` 表示结果丢失后只能停在人工核对，由所有者看过后放行为失败；可选的 `reconcile` 按持久证据对账，不重发；绑定物理资源的副作用由适配器的 `validate_locked` 在账本事务里准入，没有它就拒绝。账本不列任何产品的适配器名。[副作用账本](../../backend/agent/effect_ledger.py) · [桌面请求](../../backend/sandbox/plugin.py) · [图片请求](../../backend/image/recovery.py) |
| 让工具发卡片、给花钱的调用设门 | 产品用 `add_question_tools` 登记自己调用时会发卡片或确认的工具，答复按 `question` 续跑；内核只列自己的 `question` 和 `plan_enter`。产品用 `add_spending_tool` 登记花钱的动作（和不写动作时的默认动作），用户跳过或放过期的卡片在本人说新话之前拦住这些调用。[提问](../../backend/question/question.py) · [跳过门](../../backend/question/skip_gate.py) · [视频的登记](../../backend/video/tool_pack.py) |



生产装配分别注册图片、发布、热点和自动营销目录。图片插件同时注册带对账器的副作用适配器，恢复 worker 启动后就能对账历史任务。视频目录提供本步的活动状态读取器，资产交付工具包按用户和会话提供可交付资产 ID。产品可以自行声明按钮唯一工具应直接可见，编排层在权限过滤后的集合上应用这项声明。[生产装配](../../backend/kernel_plugins.py) · [图片插件](../../backend/image/plugin.py) · [视频状态](../../backend/video/exposure.py) · [资产信号](../../backend/assets/exposure.py)

计划模式是一个插件：`PlanModePlugin` 注册一个上下文来源，plan agent 的每个回合、以及离开计划模式后的第一个 build 回合，在本回合的输入上带切换说明（同一回合各步相同，不进系统提示，不写入历史）；它的运行实现可选的 `step_finished(step, message_id)`，每个 plan 步之后刷新计划卡。哪个回合用哪个 agent 仍由用户消息决定，助理任务的计划审核结果经回合钩子 `assistant.plans` 的 `step.pre` 切换。助理用上下文来源 `assistant.plan_review` 的历史投影在每次请求里复核已审核的计划，用上下文来源 `assistant.revision_baseline` 给修订请求附上原方案。会话类型可实现 `authorize_tool`，用持久化归属判定工具调用能否继续进入权限流程。预算可用 `final_reply_prompt` 提供收尾提示。[计划模式](../../backend/tool/builtin/plan_mode.py) · [请求分发](../../backend/agent/extensions/runs.py) · [工具准入](../../backend/agent/hooks.py) · [Assistant 会话策略](../../backend/assistant/session_kind.py)

权限审批是 `continuation.kind = "approval"` 的提问卡片，没有单独的接口：产品经 `QuestionInteraction` 参与它的绑定、可见性和回复，和其他提问卡片一样；通知用提问的守卫。运行活着时等待者自己应用回答，运行死后由续跑 worker 应用，嵌套调用、子 Agent 会话、定时任务会话和 /v1 合作方会话的卡片只能活着等待（[持久审批](../plans/durable-approvals.md)）。[权限评估](../../backend/permission/permission.py) · [审批卡片](../../backend/question/approvals.py)

内核用 `getattr` 读取的可选成员也登记在[注册校验](../../backend/agent/extensions/validation.py)的接口表里，接口数和成员数的上限在[结构检查](../../backend/tests/unit/test_kernel_structure.py)里，只减不增。

## 通用钩子

同一类时点的接口合并成一个契约，契约的每个方法可选，各是一个有序的钩子：内核在每个钩子按注册顺序调用定义了该方法的注册（另有说明的除外），顺序和失败策略按钩子定一次，见[分发点的失败策略](#分发点的失败策略)。插件实现自己关心的钩子即可。

| 契约（注册） | 钩子：方法 | 时机 | 失败策略 |
|---|---|---|---|
| `ToolHook`（`add_tool_hook`） | `tool.before`：`before(call)`<br>`tool.admit`：`admit(call)`<br>`tool.around`：`around(call, proceed)`，按 `order`<br>`tool.restrict`：`restrict`、`admits`、`instruction`、`refusal` | 准备调用时和派发前各一次，先问挂起检查的 `HoldPoint.TOOL`；派发前一次；包住工具体；本步工具集、本步指令和授权前的调用检查。都不在调用方事务里，细节见[工具流水线](tool-pipeline.md#审批和实际执行) | 异常到调用方，拒绝这次调用 |
| `ContextSource`（`add_context_source`） | `context.run`：`claimed(lease, batch)`、`open_run(session_id)`（带 `failure`、`time_limit`）<br>`context.isolate`：`isolated(session)`（带 `withheld`）<br>`context.transient`：`operation(tool, part)`（带 `tool_ids`）、`guard(part, *, verified)`<br>`context.project`：`project(messages, …)`、`needs_refresh(messages, *, ctx=None)` | 认领输入后预热、开运行时取本轮的 `ContextRun`；本步工具集、提示词与建议的隔离判断；落库、读历史、SSE 和嵌套调用识别临时读取，序列化时守卫未复核的正文；构造请求和压缩时投影历史，派发前问要不要重投。细节见[上下文契约](memory-stage2-3.md#新接口) | `open_run` 按注册的 `failure`；`claimed` 记日志跳过；`operation` 出错按临时输出处理（失败即关闭）；其余异常到调用方 |
| `TurnHook`（`add_turn_hook`） | `step.pre`：`agent_for_turn(session, user_message_id)`<br>`request.error`：`classify(error)`<br>`turn.stopping`：`reminder(reply)`、`stopping(session_id, user_id)`<br>`observe`：`observe(fact)`，事实是 `RunFinished`、`TurnClosed` | 每步解析 agent 时（路由对话在运行前也问一次），第一个非 None 生效（计划复核和复查提示是上下文来源 `assistant.plan_review`、`assistant.revision_baseline`）；内核捕获异常的约二十处读结局，第一个回答生效，内核自己的 `StepRefused`、`TurnInputRefused` 在前；回复以 stop 结束、循环本会再走一步时，第一个提醒生效；运行最后一步之后、进入收尾阶段和会话空闲之前调用 `stopping`（定时任务在这里补写回合未结束时排队的结果，原来由循环在 `_finalize_run` 里直接调用 `cron.injector`；运行停在等用户回答时回合没有结束，结果继续排队，由结束这一回合的运行或下面的 `TurnClosed` 补写），已被撤销的运行不调用；`RunFinished`：运行结束的事务（Driver 租约的释放，或恢复替死去的运行结算回合）提交之后，回合以错误或空闲结束都告知，用户停下的、回复为空的也告知，`completed` 标明是否完成（通知只为完成或失败的运行发「任务完成」「任务失败」）；停在等用户回答的、被关停打断的不告知。定时任务在这里补写运行收尾期间（`stopping` 之后、释放之前）完成后排队的结果；`TurnClosed`：没有运行持有会话、回合却结束了的事务提交之后，即卡片被停止（`cancel_session`）或过期、答案的续跑在运行接手前失败、恢复把死去运行的回合结算为错误（在它的 `RunFinished` 之后），这些回合没有运行调用 `stopping`，定时任务在这里按排队顺序补写 | `classify` 和 `observe` 出错记日志、跳过这一个；`stopping` 的 `RunRevoked` 让运行中止、租约丢失到调用方，其余异常记日志并跳过后面的钩子，没补写的留给下一次运行；其余异常到调用方 |

合并时保留原位、没有并入钩子的：`HoldCheck` 的步骤点仍在步骤认领输入前问（早于 `step.pre` 选 agent，并入会改变中止的先后），挂起检查是带锁序的专用契约；`ToolPack.admit` 在目录解析时收窄工具包自己的工具，失败即关闭，并入会把一个包的声明拆成两处登记；`CallWrapper` 的模型部分和记录、计时返回本次调用的观察对象和计时器，内核一路带着用，不是只读的事实；提问交互里的通知（`notifications.questions` 的 `waiting_locked`、`resolved_locked`、`invalidated_locked`）在内核事务里拿通知行锁，改到提交之后会改变行为，留到下面的交互拆分。

提问交互接口 `QuestionInteraction`（审批卡片也经它）按决定保持为助理的镜像，方法照着助理原来的调用点长，事务边界也一样。拆成通用钩子要改 `question/runtime.py` 的事务，等到第二个产品需要卡片归属时再做（[修复计划](../plans/v2-review-fixes.md#六插件接口分层与目录)重构 15 第 5 步）。

## 分发点的失败策略

内核经[扩展包](../../backend/agent/extensions/)的分发函数调用插件。每个分发函数用 `@dispatcher(failure)` 声明插件抛错时怎么办，函数体按声明实现。下表由 `cd backend && uv run python scripts/kernel_docs.py --write` 从声明生成；[结构检查](../../backend/tests/unit/test_kernel_structure.py)要求扩展包里读取注册表的函数都有声明，本表过期时失败。

<!-- generated:failure-policies 由 backend/scripts/kernel_docs.py 生成，不要手改 -->
| 策略 | 含义 |
|---|---|
| `propagate` | 异常原样到调用方，不吞、不换类型；`_locked` 的随调用方事务回滚 |
| `open` | 记日志，跳过出错的这一个，其余照常，当作它没有意见 |
| `closed` | 记日志，按拒绝或收窄处理（失败即关闭） |
| `declared` | 每个注册自己声明（上下文来源的 `failure`、提示段的 `required`、插件加入时的 `required`） |

| 模块 | `propagate` | `open` | `closed` | `declared` |
|---|---|---|---|---|
| [`context`](../../backend/agent/extensions/context.py) | `open_context_runs`、`context_read_scope`、`context_isolated`、`withheld_tools`、`guard_transient_part`、`project_history`、`history_needs_refresh`、`settle_participants_locked`、`start_model_meter`、`long_context_cutoff` | `claim_context`、`close_context_runs` | `transient_operation` | `render_prompt_sections`、`prefetch_context`、`gather_context`、`context_step_finished` |
| [`inbox`](../../backend/agent/extensions/inbox.py) | `apply_inbox_locked` |  |  |  |
| [`interactions`](../../backend/agent/extensions/interactions.py) | `question_continuation`、`continuation_asked_from`、`answer_interpreters`、`card_kinds`、`check_answer_gates`、`accept_answer_locked`、`bind_question_locked`、`question_waiting_locked`、`question_deadline_changed`、`question_changed_locked`、`check_question_read`、`question_visible`、`take_question_reply`、`question_reply_owned_locked`、`question_resolved_locked`、`detached_keeper`、`question_superseded_locked`、`question_invalidated_locked`、`verify_decisions_locked`、`decision_failed_locked`、`decisions_applied_locked`、`inbox_resumer`、`answer_extras`、`read_run_continuation`、`run_reserved_locked`、`run_recovered_locked`、`run_released_locked`、`run_cancel_requested_locked` |  |  |  |
| [`registry`](../../backend/agent/extensions/registry.py) | `KernelExtensions.mount` | `KernelExtensions.start_background`、`KernelExtensions.stop_background`、`KernelExtensions.shutdown` |  | `KernelExtensions.startup` |
| [`runs`](../../backend/agent/extensions/runs.py) | `effect_adapters`、`handled_claim_kinds`、`require_handled_claims`、`hold_locked`、`require_unheld_locked`、`hold_of`、`require_unheld`、`choose_agent`、`chat_route`、`follow_through_reminder`、`run_stopping` | `run_recovery_phase`、`run_recovery_hooks`、`refusal_of`、`outcome_of`、`refused`、`observe` |  |  |
| [`sessions`](../../backend/agent/extensions/sessions.py) | `session_kind`、`agent_session_kind`、`reserved_agents`、`owner_only_kinds`、`reserved_tools`、`guard_history_part`、`session_created_locked`、`suggestion_context`、`reaction_reasons`、`evidence_kinds` |  |  |  |
| [`spaces`](../../backend/agent/extensions/spaces.py) | `open_execution_space`、`prepare_execution_space`、`finish_execution_space`、`transfer_assets`、`release_execution_space` | `execution_space_refusal` |  |  |
| [`tools`](../../backend/agent/extensions/tools.py) | `catalog_tools`、`spending_tools`、`pack_tools`、`stage_summaries`、`check_before_call`、`before_tool_call`、`admit_tool_call`、`run_tool_call`、`tool_restrictions` | `stops_tool_call` | `admit_pack_tools` |  |
<!-- /generated:failure-policies -->

## 必需登记

插件加入 `production_extensions()` 时标 `required=True`，就是产品离不开的插件：它在 `register` 里登记的每一项，连同这一项实现的可选方法，都是必需登记，它的 `startup` 抛错会停止启动（其余插件的只记日志）。`KernelExtensions.add` 对比插件注册前后的各个槽位得出登记清单，`verify` 在启动时检查清单里的登记仍在。下表由 `cd backend && uv run python scripts/kernel_docs.py --write` 生成；本表过期时[结构检查](../../backend/tests/unit/test_kernel_structure.py)失败，所以去掉必需插件、去掉它的某项登记或某个可选方法，都会在评审里显示为删掉的内容。`MemoryPlugin` 是可选插件，必须持续运行的删除和保留义务由 `MemoryCleanup` 承担（[记忆插件](../../backend/memory/plugin.py)）。

<!-- generated:required-registrations 由 backend/scripts/kernel_docs.py 生成，不要手改 -->
| 插件 | 登记（槽位：名字及实现的可选方法） |
|---|---|
| `tool.builtin` | `tool_catalogs`：`builtin`、`mcp`（`scope` `bind` `resource_tool`）、`skill`（`scope` `bind` `deferred_description`） |
| `plan_mode` | `context_sources`：`plan_mode`（`open_run`） |
| `trajectory` | `recorder`：`TrajectoryRecorder`<br>`call_wrapper`：`TrajectoryCalls`<br>`timing`：`TrajectoryTiming`<br>生命周期：`mount` `startup` `shutdown` |
| `memory.cleanup` | `question_continuations`：`memory_forget`（`asked`）<br>`context_sources`：`memory.isolation`（`isolated`）、`memory.transient_reads`（`operation` `guard`）<br>`settlement_participants`：`memory.extraction_receipt`<br>生命周期：`start_background` `stop_background` `shutdown`（后台服务 `documents` `memory_index`） |
| `assets` | 生命周期：`startup` `start_background` `stop_background`（后台服务 `asset_descriptions`） |
| `billing` | `recovery_hooks`：`billing.image_settlements`、`billing.voice_calls`<br>`model_meter`：`billing.usage_meter`<br>`file_delivery`：`CompletionReward`<br>`answer_gates`：`billing.plan_quote`<br>`chat_router`：`billing.partner_chat`<br>生命周期：`startup` `start_background` `stop_background`（后台服务 `pricing`） |
| `sandbox` | `prompt_sections`：`sandbox.environment`、`sandbox.local_files`、`sandbox.workspace`<br>`tool_hooks`：`sandbox.resource_scope`（`around`）<br>`execution_space`：`sandbox`（`kind`）<br>`evidence_kinds`：`resource.runtime_requested`<br>`effect_adapters`：`sandbox_tool`（`validate_locked`）、`sandbox_preparation`（`validate_locked`）、`sandbox_runtime`（`validate_locked`）、`computer`（`validate_locked`）<br>生命周期：`startup` `stop_background` `shutdown`（后台服务 `desktop_activation` `desktop_patrol`） |
| `cron` | `question_continuations`：`cron_create`<br>`turn_hooks`：`cron.pending_results`（`stopping` `observe`）<br>生命周期：`startup` `stop_background`（后台服务 `cron`） |
| `assistant` | `prompt_sections`：`assistant.account_settings`<br>`tool_catalogs`：`assistant`<br>`tool_hooks`：`assistant.budget`（`before` `admit` `around`）、`assistant.review_repair`（`restrict` `admits` `instruction` `refusal`）、`assistant.task_recovery`（`restrict` `admits` `instruction` `refusal`）<br>`question_continuations`：`plan_exit`<br>`answer_interpreters`：`assistant.task_setup`、`assistant.placement`、`assistant.confirmation`<br>`context_sources`：`assistant.plan_review`（`project` `needs_refresh`）、`assistant.revision_baseline`（`open_run`）<br>`hold_checks`：`assistant.scheduling`<br>`run_participants`：`assistant.control`（`reserved_locked` `recovered_locked` `released_locked` `read_continuation`）、`assistant.report_stop`（`cancel_requested_locked`）<br>`turn_hooks`：`assistant`（`classify`）、`assistant.plans`（`agent_for_turn`）、`assistant.follow_through`（`reminder`）<br>`question_interactions`：`assistant.requests`（`bind_locked` `deadline_changed` `changed_locked` `check_read` `visible` `take_reply` `owns_reply_locked` `detachable` `finish_detached_locked` `superseded_locked` `verify_locked` `apply_failed_locked` `applied_locked` `resumes_through_inbox` `queue_resume_locked`）<br>`answer_extras`：`placement_project_name`<br>`session_kinds`：`assistant`（`authorize_tool` `authorize_input_reference`）<br>`session_creations`：`assistant.isolation_birth`<br>`auxiliary_contexts`：`assistant.identity`<br>`reaction_reasons`：`off_topic`、`tone`、`too_long`、`too_short`、`wrong`<br>`evidence_kinds`：`assistant.budget.request`、`assistant.budget.started`、`assistant.budget.tool`、`assistant.business.read`、`assistant.compaction.committed`、`assistant.compaction.consumed`、`assistant.compaction.requested`、`assistant.context.consumed`、`assistant.continuation.queued`、`assistant.continuation.resolved`、`assistant.continuation.sources_projected`、`assistant.control.accepted`、`assistant.control.blocked`、`assistant.control.changed`、`assistant.control.observed`、`assistant.control.resumed`、`assistant.decision.proposed`、`assistant.decision.recorded`、`assistant.execution.completed`、`assistant.history.read`、`assistant.isolation.created`、`assistant.message.committed`、`assistant.permission.asked`、`assistant.permission.closed`、`assistant.queue.claimed`、`assistant.report.failed`、`assistant.report.sources_projected`、`assistant.report.sources_read`、`assistant.request.changed`、`assistant.request.displayed`、`assistant.result.accepted`、`assistant.result.processed`、`assistant.result.sources_read`、`assistant.submission.accepted`、`assistant.submission.applied`、`assistant.task.changed`、`assistant.task.linked`、`resource.observed`<br>`question_tools`：`assets.attach`、`projects.delete`、`requests.answer`、`requests.revise`、`sessions.delete`、`tasks.delete`、`tasks.followup`、`tasks.submit`<br>`recovery_groups`：`BEFORE_DRIVER: resource_leases_held`、`BEFORE_INBOX_WAKE: assistant_results_recovered`、`BEFORE_INBOX_WAKE: assistant_controls_recovered`、`BEFORE_INBOX_WAKE: resource_commands_recovered`、`BEFORE_INBOX_WAKE: assistant_permissions_closed`、`BEFORE_INBOX_WAKE: assistant_events_projected`<br>`inbox_handlers`：`InputOptions: assistant.voice`、`NewInput: assistant.link`、`BindInput: assistant.review_baseline`、`ClaimBoundary: assistant.steering`、`SubmissionChanged: assistant.task_submission`、`TurnResult: assistant.task_result`<br>生命周期：`start_background` `stop_background`（后台服务 `fold_warmup`） |
| `tool.products` | `answer_interpreters`：`desktop_takeover`<br>`question_tools`：`desktop_takeover` |
| `image` | `tool_catalogs`：`image`（`check_batch` `batch_guidance`）<br>`spending_tools`：`image_gen`<br>`effect_adapters`：`image_gen`（`reconcile`） |
| `light.prompt` | `prompt_sections`：`light.persona`<br>`tool_catalogs`：`light`（`turn_workflow` `fallback_workflow` `session_title` `use_asset_references`）<br>`card_kinds`：`light_example_pick`、`media_template_save`<br>`context_sources`：`light.fixed_template_skill`（`project` `needs_refresh`）<br>`question_tools`：`example_pick`、`footage_analyze`、`image_gen`、`media_template` |
| `platform.tool_packs` | `tool_packs`：`platform.planning`（`intent_packs` `resident_candidates`）、`platform.editing`（`intent_packs` `resident_candidates`）、`platform.web`（`intent_packs` `resident_candidates`）、`platform.browser`（`intent_packs` `resident_candidates`）、`platform.vision`（`intent_packs` `resident_candidates`）、`platform.delivery`（`intent_packs` `resident_candidates` `deliverable_asset_ids`）、`platform.automation`（`intent_packs` `resident_candidates`）、`platform.image`（`intent_packs` `resident_candidates`）、`platform.skill_admin`（`intent_packs` `resident_candidates`） |
| `video` | `tool_catalogs`：`video`（`activity_reader`）<br>`tool_packs`：`video`（`intent_packs` `resident_candidates`）<br>`card_kinds`：`video_model_switch`<br>`question_interactions`：`video.review_quote`（`bind_locked` `resolved_locked`）<br>`question_tools`：`video_generate`<br>`spending_tools`：`video_generate`、`video_compose`<br>`inbox_handlers`：`InputOptions: video.composer_pick`、`ClaimedInputs: video.composer_pick`<br>生命周期：`startup` `start_background` `stop_background`（后台服务 `shot_review`） |
| `trends` | `tool_catalogs`：`trends` |
| `publish` | `tool_catalogs`：`publish`、`publish.douyin` |
| `autopilot` | `tool_catalogs`：`autopilot` |
| `project` | `prompt_sections`：`project.brief` |
| `notifications` | `turn_hooks`：`notifications.turns`（`observe`）<br>`question_interactions`：`notifications.questions`（`waiting_locked` `resolved_locked` `invalidated_locked`）<br>生命周期：`start_background` `stop_background`（后台服务 `inbox_janitor` `push`） |

可选插件：`memory`。
<!-- /generated:required-registrations -->

## 回合预算与请求复用

会话类型通过 `open_turn_budget` 返回本轮预算。主循环绑定到 `current_turn_budget`。摘要读取公开的 `session_id`，每个分块、重试和最终摘要均在发送前调用一次 `admit("request", identity)`。预算只记录本会话的调用。Assistant 的工具额度、运行围栏和超时由其工具插件在自己的预算上执行。[预算协议](../../backend/agent/extensions/contracts.py) · [摘要入口](../../backend/agent/context/compaction.py)

预算可实现 `VerifiesAdmissionReceipt.freeze_receipt_check(view)`，在投影前冻结业务来源，返回接收 `(db, receipt)` 的异步校验函数。没有该能力或返回 `None` 时，主循环在准入后重新投影。Assistant 在内核校验过前缀的读事务内核对预算回执、已认领输入和报告绑定。最终派发沿用请求检查点。[事务边界决定](../decisions/0001-budget-admission-receipt.md) · [Assistant 实现](../../backend/assistant/budget.py)

## 2026-11-29 的接口迁移记录

> 2026-11-29 的审查记录如下，当时注册表的几条规则发生变化：注册时按接口检查必需的方法和成对的钩子，缺了启动失败；工具阶段每次调用只跑一次（守卫在准备和执行前各查一次）；插件的启动、后台和关闭钩子各自隔离；恢复钩子排在 external effects 之前。细节见 `docs/KERNEL_DSH_COMPARISON_20261128.md` 第 29 节，本文其余部分是当时的记录。

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 9.1、第 10 节第 2 步、第 15、16 节、25.4；轨迹的约束以 `docs/trajectory-rearch/SPEC.md` 和 `docs/SESSION_TRAJECTORY_PROTOCOL.md` 为准。本轮四个接口：回合观察者、调用包装、提示词段落、工具包，外加恢复周期的注册点和计时端口。轨迹是第一个使用者，只用前两个；后两个这一轮只定义，留给记忆第一段。

| 模块 | 层 | 内容 |
|---|---|---|
| `agent/extensions.py` | 内核 | 全部 `Protocol`、空实现、注册表 `KernelExtensions`、访问器 `extensions()` / `install()` / `use()`、`ToolContext` 上插件私有状态的读写 |
| `agent/recording.py` | 内核 | 调用点用的薄门面：`record`、`bind`、`current`、`begin_model_call` 等，转给已注册的实现 |
| `agent/timing.py` | 内核 | 计时的薄门面：`phase`、`span`、`measured_run`、`create_dependency_task` 等 |
| `core/timing.py` | 底座 | 当前运行计时器的 `ContextVar`、`RunTimer` 协议、`span`、模型与运行时网络等待、后台作业等待及 SQL 计时监听。放底座是因为 `db/base.py` 也要读它，底座不能 import 内核 |
| `trajectory/plugin.py` | 平台服务 | `TrajectoryPlugin`：录制端口、调用包装、计时端口的实现，启动和关闭钩子，管理路由挂载 |
| `memory/plugin.py` | 记忆 | `MemoryCleanup` 和 `MemoryPlugin`，见文末“记忆第一段” |
| `assets/plugin.py`、`cron/plugin.py` | 平台服务 | `AssetsPlugin`：交付水印字体的启动检查、素材描述 worker，不登记任何槽位；`CronPlugin`：定时任务确认卡和调度器。见[启动与关闭顺序](#启动与关闭顺序) |

生产的插件名单只有一份，在 `kernel_plugins.py`（`production_extensions()`）。`main.py` 在 `create_app()` 里用它构造注册表，先经 `verify()` 检查产品离不开的几项（模型计量、文件交付凭证、计划报价关卡、任务挂起检查、工具阶段、结局分类、助理会话类型、记忆的临时输出和隔离、结算回执、轨迹观察者、内置工具目录），缺一项启动就失败（这份手写清单后来改为由插件加入时的 `required` 标记推导，见[必需登记](#必需登记)）；再放在 `app.state.kernel_extensions`，lifespan 开始时 `install()`，结束时换回原来的。测试的默认注册表（`tests/conftest.py`）用的是同一份名单。进程里只有一个“当前注册表”的槽位，没有模块往里面追加东西；测试和基准用 `with use(KernelExtensions()):` 换成空的或只带一个插件的，`install(None)` 是有意装一个空内核。进程从没安装过时，访问器返回一个空注册表，只做观察的端口（录制、计时）照旧是空实现；但一轮对话（`run_loop`）、一次模型调用（`start_model_meter`）和注册内置工具（`register_builtin_tools`）会抛 `KernelExtensionsNotInstalled`，免得在没有计量、没有任务挂起检查、会话规则全按普通会话的情况下悄悄跑完（2026-11-29 审查）。插件只在启动时注册，`install()` 之后注册表封口，不支持运行中替换（9.1 设计原则 4）。

## 接口

```python
class Plugin(Protocol):
    name: str
    def register(self, registry: KernelExtensions) -> None: ...      # 只在这里调用 set_*/add_*
    # 可选：def mount(self, app) / async def startup(self, app) / async def shutdown(self, app)
    #       async def start_background(self, app) / def stop_background(self, app) -> Mapping[str, Awaitable]
    #       有 stop_background 的插件声明 background_services: frozenset[str]

class TurnObserver(Protocol):          # 回合观察者，第一档：提交之后、进程内、最多一次
    async def record(self, type: str, data: dict, *, context=None, db=None,
                     event_id: str | None = None, occurred_at=None) -> None: ...
    def record_stream(self, context, event: dict) -> None: ...
    def emit(self, type: str, data: dict, *, context=None, event_id=None) -> None: ...
    def emit_control(self, control: dict, *, db=None) -> None: ...

class RecordingIdentity(Protocol):     # 同一个观察者的身份部分（轨迹的 TraceContext，对内核不透明）
    def enabled(self, user_id: str) -> bool: ...
    def current(self): ...                       # 任务局部的身份
    def bind(self, context) -> ContextManager: ...
    def new_identity(self, **fields): ...; def parse_identity(self, saved): ...
    def saved_identity(self, saved) -> dict: ...; def markers(self, saved) -> dict: ...
    async def session_identity(self, db, user_id, session_id, **ids): ...
    async def activity_identity(self, db, user_id, session_id, *, saved=None, **ids): ...
    async def mark_recording_in_tx(self, db, execution, *, user_id, session_id, context) -> None: ...
    async def paused_in_tx(self, db, context) -> bool: ...
    async def baseline_candidate_in_tx(self, db, context, session_row) -> ...: ...
    async def capture_asset_ids_in_tx(self, db, context, asset_ids, *, role) -> dict: ...
    def context_of(self, ctx): ...; def attach(self, ctx, context) -> None: ...
    async def context_for_tool(self, ctx): ...
    def public_value(self, value): ...; def tool_schema(self, tool_info, name) -> dict: ...
    def requested_tool_schema(self, ctx, name, tool_info=None) -> tuple[dict, str]: ...
    def timestamp(self, value) -> str | None: ...

class Recorder(TurnObserver, RecordingIdentity, Protocol): ...   # 注册表里的 recorder 槽位

class CallWrapper(Protocol):           # 调用包装：模型调用和工具体
    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level) -> ModelCall: ...
    def chunk_blocks(self, kind: str) -> Callable[[Any], list[dict]]: ...   # "litellm" | "responses"
    async def capture_billing(self, context, meter, usage, credits, purpose: str) -> None: ...
    def bind_model_billing(self, ctx, meter) -> None: ...; def active_request(self, ctx): ...
    def note_model_attempt(self, ctx, attempt: int) -> None: ...
    def media_capture(self, ctx, enabled: bool) -> tuple[dict | None, dict | None]: ...
    def note_tool_request(self, ctx, tool_info, provider_call_id, arguments_raw) -> None: ...
    def pending_tool_request(self, ctx) -> tuple: ...
    def begin_tool_body(self, ctx, context, *, tool, owner, stopped=None) -> ToolBody: ...
    def tool_body(self, ctx, context, *, tool, owner) -> ToolBody: ...      # define_tool：复用或新开
    def running_tool_body(self, ctx) -> ToolBody | None: ...
    def retain_full_output(self, ctx, output: str | None) -> None: ...
    def retained_output(self, ctx, fallback: str) -> str: ...

class ModelCall(Protocol):             # 一次模型调用的观察者
    context: Any; finished: bool
    def stream_chunks(self, stream, block_builder) -> AsyncIterator: ...   # 原样转发，不等录制
    async def chunk(self, raw, *, blocks=None) -> None: ...
    async def capture_usage(self, usage: dict) -> None: ...
    async def finish(self, status: str, *, reason=None, error=None) -> None: ...
    async def route_changed(self, reason: str) -> None: ...

class ToolBody(Protocol):              # 一次工具调用的输出观察者
    closed: bool; finished: bool
    async def update(self, output: str) -> None: ...
    async def finish(self, output, **fields) -> None: ...
    async def close(self) -> None: ...

class TimingPort(Protocol):            # 计时：为一次运行和一个预取任务各开一个 RunTimer
    def start_run(self) -> RunTimer: ...
    def finish_run(self, timer, *, session_id, run_id, ended) -> None: ...
    def start_dependency(self, parent: RunTimer | None) -> RunTimer: ...

class RecoveryHook(Protocol):          # 恢复周期的注册点
    name: str
    async def recover(self) -> int: ...

class PromptSection(Protocol):         # 提示词段落（记忆第一段起有使用者）
    name: str; order: int
    async def render(self, request: PromptRequest) -> str | None: ...

class ToolPack(Protocol):              # 工具包（记忆第一段起有使用者）
    name: str; capability: str | None
    def tools(self) -> Mapping[str, ToolInfo]: ...
    def admit(self, tools: dict[str, ToolInfo], *, user_id: str | None) -> dict[str, ToolInfo]: ...
    async def before_call(self, tool_id: str, args: dict, ctx) -> ToolResult | None: ...
```

`PromptRequest`（`agent/extensions.py`）是一次组装的只读描述：agent 名、模型、用户、项目、工作区、会话类型，外加这一轮还由循环决定的 `memory_isolated`、`include_user_memory`，以及工作目录 `workdir` 和是否带工作区任务说明的 `base_prompt`（build、plan 且不是冻结的子 agent）。`PROMPT_ORDER_PROJECT_BRIEF = 500` 是内核项目简介在段落顺序里的位置。内核侧的调用入口是 `render_prompt_sections`、`pack_tools`、`admit_pack_tools`、`check_before_call`。

`ToolContext` 上不再有轨迹字段。插件的每次调用状态（身份、输出流、完整输出、请求的工具 schema 等）放在一个通用的私有槽位 `_plugin_state` 里，按插件名分开，内核不读它。写入一律换掉整个映射而不是原地修改，所以 `copy.copy(ctx)` 得到的并行副本、批量子调用和服务调度上下文的语义和原来各自一个属性时完全一样。内核自己的两件事不再借用轨迹字段：工具体开始的时间 `_body_started`（处理器判断“已开始执行”、工具元数据里的 `duration` 都靠它），和已经通告过请求的工具 part `_requested_part_id`（去重 `tool.requested`，助理绑定权限请求也读它）。

## 调用时机、失败策略、顺序

| 接口 | 何时调用 | 失败策略 | 顺序 |
|---|---|---|---|
| 回合观察者 | 原来调用 `trajectory.record` 的位置不变。带 `db` 的事实由观察者挂在该会话最外层提交之后，回滚即丢，嵌套提交不触发；不带 `db` 的立即入队 | 实现不得抛出；`emit*` 永不抛出（SPEC §5.3）。身份和录制标记方法在调用方事务里读写业务行（§5.6 的 `SessionExecution.trace_context`），不碰轨迹表 | 同一进程内按调用顺序；事件 id、时间戳在调用点生成，序号仍只由 worker 分配。这一轮只允许一个 recorder，原因是内核把它的身份穿过调用点传递 |
| 调用包装 | 模型调用：发请求前 `begin_model_call`，之后流、用量、结束各一次。工具：hooks 分派时 `begin_tool_body`，`define_tool` 校验通过后取 `tool_body`，体结束后 `finish`/`close` | 记录失败只记一次日志（`_not_recorded`），从不让请求或令牌等录制；流式块不等入队 | 和被包住的调用同序；一个调用一个观察者。这一轮只允许一个，计费计量以后作为第二个时再定扇出顺序 |
| 计时端口 | `run_loop` 进入时开一个计时器，退出时写四行日志；预取任务开子计时器，被等待时转发外部等待 | 没有端口时计时器为空，全部操作是空操作 | 只有一个 |
| 恢复周期 | `recover_agent_work_once` 跑完内核自己的固定顺序（过期 Driver、中断和子任务 outbox、历史修复、预约任务、Inbox、external effects，`4bb0d546:docs/AGENT_KERNEL_ARCHITECTURE.md:97-98`）之后，按注册顺序逐个调用 | 每个钩子单独 `try`，出错记日志，不影响内核的恢复和后面的钩子 | 内核在前，插件在后，按注册顺序。记忆的补排（`memory.extraction_jobs`）原来排在 effects 之前，记忆第一段起是钩子，排在 effects 之后；2026-11-29 第二次审查后改回 effects 之前：插件钩子在 Inbox 恢复之后、external effects 之前跑（见计划第 29 节） |
| 提示词段落 | `_build_system_prompt` 组装非助理 agent 的提示词时渲染两次：`order < 500` 的在内核静态段落之后、项目简介之前（沙箱注册的环境、本地缓存文件、工作区任务三段 order 为 -300、-200、-100，排在最前；账号设置段 order 0，见 `assistant-session-kind.md`）；其余在项目简介之后，放在最后。绑定在会话类型上的 agent（助理）的提示词由那个类型的策略整份组装，不经过插件段落。一次运行渲染一次，后续步骤输入不变时沿用（`loop._build_step_system`） | 出错跳过该段并记日志（`Prompt section skipped`）；声明了 `required = True` 的段落出错时异常到调用方 | `order` 升序，同序按注册顺序 |
| 工具包 | `tools()`：`register_builtin_tools()` 注册完内置工具后注册进同一个注册表，按 id 查工具的内核代码（批量、嵌套调用、压缩）照常找得到。`admit()`：`resolve_step_tools` 取出 agent 的工具之后收窄这一步的工具集。`before_call()`：`ToolHooks.authorize_tool` 里、权限策略之前 | `tools()` 出错，这个包的工具不注册；`admit()` 出错，这一步去掉这个包自己的工具（失败即关闭）；`before_call()` 的异常照原样抛给调用方，从不当作放行 | 注册顺序；重名报错；第一个拒绝结果生效 |
| 启动与后台服务 | `startup(app)`：数据库引擎和事件总线就绪之后、内核自己的后台服务之前（部署检查、沙箱对账、调度器和启动时的补跑放这里）。`start_background(app)`：内核自己的后台服务（提问 worker、运行恢复、平台插件监视）启动之后。`stop_background(app)`：返回按名字的停止操作，入口把它们和自己的放进同一次并行停止 | 必需插件的 `startup` 抛错停止启动，其余只记日志；每个停止操作单独记日志，出错不影响别的 | 启动按注册顺序；停止一起发出；声明的名字跨插件重复时注册报错，和入口自己的名字（`recovery`、`questions`、`plugins`）相同时改名为 `<插件>.<名字>`。`shutdown(app)` 在 agent 循环排空、worker 停止之后，按注册的逆序 |

## 启动与关闭顺序

`main.py` 的 lifespan 只做内核自己的事和注册表调用：产品对话模型检查、安装注册表、LiteLLM 和分词器预热、基础设施与内置工具、数据库引擎、事件总线（多用户模式），然后 `startup`，再启动提问 worker、运行恢复和平台插件监视，最后 `start_background`。产品的启动和关闭都在各自插件的钩子里，先后由 [kernel_plugins.py](../../backend/kernel_plugins.py) 的注册顺序决定：

| 阶段 | 按注册顺序执行的插件钩子 |
|---|---|
| `startup` | 轨迹录制 → 水印字体检查（`assets`）→ 币种和套餐检查（`billing`）→ 沙箱对账、无影桌面日志与巡检、桌面激活（`sandbox`）→ 调度器（`cron`）→ 视频任务补跑（`video`，多用户模式） |
| `start_background` | 记忆 worker（`memory.cleanup`、`memory`）→ 素材描述（`assets`）→ 定价规则（`billing`）→ 会话折叠预热（`assistant`）→ 分镜审核（`video`）→ 推送和收件箱清理（`notifications`） |
| 关闭 | 入口的三个服务和全部插件的停止操作一起发出；中止 agent 循环；关闭模型客户端、平台插件、事件总线；按注册逆序 `shutdown`：容器状态（`sandbox`）→ 记忆连接池（`memory.cleanup`）→ 轨迹 |

必须保持的先后：调度器的第一轮会补跑错过的任务，所以部署检查、沙箱对账和事件总线都在它之前；调度器在视频补跑之前，二者都在内核的运行恢复之前（恢复内部自己保证 Inbox 唤醒排在最后，见 [recovery_service.py](../../backend/agent/recovery_service.py)）；插件的后台 worker 在内核服务之后、开始服务请求之前。迁移前的完整顺序、保留与改变的先后写在[启动顺序测试](../../backend/tests/unit/test_startup_order.py)的模块说明里，测试按真实 lifespan 记录每一步并断言新顺序和停止操作同时发出。只有生命周期、不登记任何槽位的必需插件（`assets`）不算缺失，它的钩子和后台服务名列在上面的[必需登记](#必需登记)表里。

## 附：生命周期事件改由 `agent_events` 派生的可行性（只读核对）

这一轮没有派生，轨迹事件仍在原调用点经端口发出。下面回答“哪些类别改由回合观察者从已提交的 `agent_events` 派生后，事件 id、时间戳和顺序还能保持”。

**做法上的三个硬约束**（读代码得出）：

- **id**：没有显式 `event_id` 的事实，id 是发射时现取的 `evt_<uuid4>`（`trajectory/types.py:167` 的 `prepare_fast`），`occurred_at` 缺省也是那一刻的时间；`agent_events.id` 是另一次 `ascending("aevt")`。派生出来的只能是新 id。显式 id 的那一类（`run_start:{run}`、`turn_finish:{turn}`、`fork:{session}:source`、`question_*:{row}`、`agent_result:{activation}`、`request:{id}:…`）用的是事件日志里大多没有的业务 id。
- **时间戳**：`occurred_at` 是调用点的时间；`agent_events.created_at` 是事务里追加那一刻的时间，两者不是同一个值。各种 `duration_ms` 用的是调用点前后的单调时钟，事件日志里没有。
- **顺序**：worker 按到达分配 seq。不带 `db` 的事实（`tool.requested` 在解析出调用时、`request.delta` 在流里、`tool.output` 在工具体里）比对应的业务提交早；按游标在提交之后派生，就会排到它们后面。

**逐类结论**

| 类别 | 事件日志里有没有对应 | 能否保持 id / 时间戳 / 顺序 |
|---|---|---|
| `message.committed`、`part.committed`、`plan.changed` | 有：`message.*`、`part.created/updated`，同一事务追加 | 顺序和投递档（提交之后）能保持；id 和时间戳不能（见上）。若接受“id 改为由 `agent_events.id` 推导、时间戳取 `created_at`”，这是最先能搬的一组，顺带去掉为补角色读 `messages.role` 的查询 |
| `turn.started`、`turn.finished` | 有 | `turn.finished` 的 id 可以重算，时间戳不能；`turn.started` 两者都不能；它和 `input.accepted` 的相对顺序要靠同一事务里的追加顺序，`input.accepted` 本身没有对应 |
| `step.started/finished`、`tool.requested/started/finished` | 部分有（`step.*`、`tool.called/result`），但载荷缺 schema、`arguments_raw`、`provider_call_id`、单调时钟耗时、状态映射 | 不能：id 是现取的；`tool.requested` 在提交前发出，派生后顺序会变；载荷要给事件补字段才够 |
| `request.*`、`tool.output`、`skill.loaded`、`compaction.*` | `model.requested` 只是请求凭证，没有流和用量。2026-12-08 起它按摘要引用系统提示、工具集和请求时才加的内容，正文存在 `model_request_contents`，可用 `reconstruct_model_request` 重建逐字请求（召回的记忆正文不入库，见[记忆第二、三段](memory-stage2-3.md#本轮读取范围)） | 不能，留在调用包装（本轮已经在） |
| `run.*`、`permission.*`、`question.*`、`input.injected`（提问）、`agent.message/finished`、`history.reverted/forked`、`job.progress`、`artifact.recorded`、`session.settings_changed` | 没有：它们在 `session_executions`、提问检查点、权限、子任务、作业等各自的表里 | 不能；要派生就得新增事件行，违反“业务路径不增加写入” |
| `baseline.captured`、`recording.state`、`session.deleted`、`gap` 等控制记录 | 没有 | 不能，也不该：它们是录制标记本身，录制关闭时也要写（SPEC §3.4、§5.6） |

**结论**：按“id、时间戳、顺序都不变”的标准，没有一类能改由事件日志派生；能保持顺序和投递档的只有会话投影那一组（消息、part、计划、回合起止）。所以这一轮全部保留在原调用点、经端口发出，这本身保证了 id、时间戳和顺序不变。下一步如果要搬会话投影那一组，需要轨迹的维护者先同意 id 和时间戳的来源改变（worker 按 `event_id` 去重、先到者保留，新 id 不会和旧 id 冲突；管理端只回放事件，不依赖 id 的格式，这一点要再核对前端的 TypeScript 投影器）。按游标“至少一次”的那一档和游标表这一轮不做。

## 现状（2026-11-28，分支 `worktree-agent-ab0bb46cfe359e338`）

- 内核对 `trajectory` 的 import：62 条（15 个文件）→ 0。`db/base.py` 不再 import `agent.latency`（它对 `agent.schema` 的 import 是原有的，不在本轮范围）。
- 轨迹的录制、调用包装、计时三个端口都由 `TrajectoryPlugin` 注册；`main.py` 只构造注册表，启动、关闭和管理路由挂载由插件的钩子在原位置执行。
- 离线基准（真实 `run_loop` 和 `llm.stream_llm`，litellm 在 `acompletion` 处替身，第 2–4 轮每轮 SQL 条数）：纯文本轮，录制关 250 → 250，录制开 255 → 251，不注册插件 250；带一次工具调用的轮，录制关 414 → 414，录制开 424 → 415，不注册插件 414。开着录制时剩下多出的 1 条是 §5.6 录制标记读 `session_executions`。两种场景录到的事件在规整 id、时间戳、耗时之后逐字节相同（含键顺序）。

## 记忆第一段（2026-11-28，分支 `worktree-agent-a81d32922e5a02b25`）

依据 `docs/KERNEL_DSH_COMPARISON_20261128.md` 9.1“迁移步骤”第一段。记忆包有两个注册单元，都在 `memory/plugin.py`；`main.py` 按顺序注册轨迹、`MemoryCleanup`、`MemoryPlugin`：

| 单元 | 内容 | 为什么分开 |
|---|---|---|
| `MemoryCleanup`（`memory.cleanup`） | 索引 worker（outbox 的 DELETE/REVOKE 投递不看开关、待删除核对、到期、调试快照清除）；文档 worker（已删除文件原件的清理）；关闭时关掉共享的 provider 连接池 | 这些是清理义务（9.1 规则 7，`4bb0d546:docs/LONG_TERM_MEMORY_PLAN.md:575`）。入口始终注册它，不注册 `MemoryPlugin` 时它照样跑 |
| `MemoryPlugin`（`memory`） | 三个提示词段落；工具包（6 个记忆工具、每步准入、调用前检查）；抽取任务补排的恢复钩子；抽取、Wiki、Wiki 组织三个 worker；读取通道预热；约 10 个记忆路由 | 记忆功能本身。不注册时没有记忆段落、记忆工具和记忆路由，抽取和 Wiki 不跑，对话照常 |

接口为此做的增补（都已写进上面的接口和时机表）：

- **提示词段落**：`render(request: PromptRequest)`，按 `PROMPT_ORDER_PROJECT_BRIEF` 分两处渲染。记忆的三个段落：使用规则 400、自动保存说明 410、旧路径的 `<user_memory>` 900，位置和原来一样。
- **工具包**：`available(ctx)` 换成 `tools()`、`admit()`、`before_call()` 三个方法。记忆的 `admit()` 就是原来 `resolve_step_tools` 里按开关去掉记忆工具的那段（含助理的 `memory.read_more`、`memory.prepare`），`before_call()` 就是原来 `ToolHooks.authorize_tool` 里按会话隔离策略拒绝的那段。
- **后台服务**：`Plugin` 多了 `start_background` 和 `stop_background` 两个可选钩子，让记忆 worker 在原来的位置启动（Redis 总线和首次恢复之后），关闭时和别的消费者一起收到停止请求再各自排空。
- **恢复周期**：接口没变。`AgentRecoveryResult.memory_jobs_recovered` 去掉了，这个数计入 `plugin_recovered`。

路由挂载的位置从助理路由之后移到了插件挂载点（管理路由之后）。核对过全部 484 个路由：位置互换的路由对之间，没有路径模式和方法都重叠的。

这一段没有动、留在原处的：本轮读取范围和按 `read_policy` 的历史截断、召回作为临时输入注入（`_prepend_to_last_user`）、“读取不可用必须说明”、结算时在同一事务里登记（`agent/inbox.py`）、记忆提议在调用方事务里确认（`question/continuation.py`）、`session/event_append.py` 的 `strip_memory_text`、批量和嵌套调用里对记忆读取的拒绝（`tool/batch.py`、`agent/nested_tool_runtime.py`）、`memory_policy`/`memory_isolated` 的判断（含循环里按隔离去掉记忆能力的两处）。后面三项留在内核，也保证了不注册插件时剥离和拒绝照样生效。`agent/agent.py` 里 build agent 的工具名单仍列着 6 个记忆工具的 id，不注册插件时它们解析不到任何工具。

现状：

- 内核对 `memory` 的 import：36 条（11 个文件）→ 30 条（9 个文件）。去掉的是 `agent/loop.py` 3 条（提示词段落）、`agent/hooks.py` 2 条（调用前检查）、`agent/recovery_service.py` 1 条（恢复）。另外 `agent/tool_resolution.py`、`tool/registry.py` 对 `tool.memory_tools` 的 2 条（归在 products 层）也去掉了。`tool/memory_tools.py` 搬成 `memory/tools.py`，没有留旧路径；`scripts/check_main_contract.py` 跟着改名比对。
- `main.py` 只在 `_build_kernel_extensions` 里注册记忆的两个单元；那里的 `cache.memory_cache` 是进程内缓存，和长期记忆无关。
- 104 种开关组合下系统提示词和每步工具集逐字相同；离线基准四个场景的 SQL 条数和提交数不变，语句的多重集合逐条相同（生产场景里召回是并发的，语句先后在同一份代码的两次运行之间也会变）。
- 不注册 `MemoryPlugin` 的测试在 `tests/unit/test_memory_plugin.py`：应用能启动和关闭、索引和文档 worker 照常启动、连接池照常关闭、一轮带工具调用的对话能跑完且 SQL 不多、提示词和工具集里没有记忆、记忆正文照样从历史里剥掉。

## 第二轮：工具流水线、内置工具目录、提问续跑、执行空间（2026-11-29）

新增的接口（`ToolGuard`、`ToolAdmission`、`ToolWrapper`、`ToolFinisher`（没有实现者，2026-12 删除）、`ToolCatalog`、`ContinuationHandler`、`AnswerInterpreter`、卡片种类、`ExecutionSpace`（2026-12 改为 `ExecutionSpaceProvider`））、调用时机、顺序、事务和已注册的值见 `docs/kernel-refactor/tool-pipeline.md`。`MemoryCleanup` 多注册了 `memory_forget` 续跑，`MemoryPlugin` 多注册了 `memory_proposal` 续跑。

## 工具包的两个可选方法（第二轮 B3、B4，2026-11-29）

`ToolPack` 可以再有两个方法，和 `Plugin` 的可选钩子一样按 `getattr` 读，没有就是不声明；类型见[意图包协议](../../backend/agent/tools/intent_packs.py)。

| 方法 | 返回 | 谁读、什么时候读 | 失败策略 |
|---|---|---|---|
| `intent_packs()` | `IntentPack` 序列：成员（最重要的在前）、显式触发 `when_requested(IntentRequest)`、产品状态触发 `when_active(ExposureSignals)`、表内位置 `order`、预算优先级 `precedence` | 所有工作区均从已安装的注册表读取声明，本步预算沿用规划时的同一份声明 | 抛异常或返回别的类型：这个包不贡献意图包，记日志；单个触发抛异常按"未触发"处理 |
| `resident_candidates()` | `ResidentCandidate(tool_id, rank)` 序列 | 规划器每步读（问候步除外） | 同上，不贡献候选 |

两条硬规则由内核保证，声明改不了：只有平台面的内置工具会被预加载或升常驻，沙箱和 MCP 工具即使被点名也不会；升常驻只用常驻预算（2.4 万，含 A3 清单）剩下的部分，排在所有其他选择之后。只声明、不带工具的包用 `IntentToolPack`；通用工具包和视频工具包由生产入口装配。[通用工具声明](../../backend/tool/catalogs/domain_packs.py) · [视频工具声明](../../backend/video/tool_pack.py) · [生产装配](../../backend/kernel_plugins.py)说明和数字见 `4bb0d546:docs/kernel-refactor/tool-exposure-round2.md`。

工具包还可以有可选属性 `stage_summary`（2026-12-09）：`StageSummary(instructions, carry_forward)`，内核用 `stage_summaries()` 按登记顺序收集。阶段摘要（任务进行中按价格阶梯做的压缩）的请求用各包的 `instructions` 代替会话类型的摘要说明，摘要写完后原样接上各包 `carry_forward(被摘要的消息)` 返回的文字。现在只有 `platform.web` 声明它：调研的证据台账规则，以及已经报告过的来源引用（带 URL 和媒体时间的回答）。没有包声明时，阶段摘要用会话类型的摘要说明，不接附加文字。[通用工具声明](../../backend/tool/catalogs/domain_packs.py) · [压缩](../../backend/agent/context/compaction.py)

## 记忆第二、三段：上下文提供者、隔离、临时输出、历史投影、事务参与者（2026-11-29）

新增的接口（`ContextProvider` / `ContextRun` / `Contribution`、`ReadScope`、`ContextIsolation`、`TransientOutput`、`HistoryProjection`、`SettlementParticipant`）的签名、调用时机、失败策略和事务语义见 `docs/kernel-refactor/memory-stage2-3.md`。`MemoryCleanup` 多注册了隔离策略、临时输出和结算凭证（不注册功能插件时也要生效），`MemoryPlugin` 多注册了召回（上下文提供者）和记忆工具结果的重新读取（历史投影）。上面"记忆第一段"里列为"留在原处"的各项都已搬走，内核对 `memory` 的 import 为 0。2026-12-08 起，上下文提供者、隔离策略、临时输出和历史投影合并为 `ContextSource`，见[通用钩子](#通用钩子)。

## 助手文件交付

`FileDelivery.record_locked(db, session, part)` 处理提交中的助手文件卡。与文件卡共用事务，沿用会话行锁，记录失败随文件卡回滚。这个注册位由计费插件提供。插件核对工作区、成品类型和已完成任务，交付事务只写凭证。奖励发放在提交后锁定余额，余额查询也可补做这一步。凭证按工作区和成品种类去重，奖励使用一个工作区账本键。[完成奖励](../../backend/billing/completion_reward.py)

## 模型计量和答复闸门（第二轮第二波，2026-11-29）

计费搬出内核用的两个接口，都在 `agent/extensions.py`，唯一的使用者是 `billing/plugin.py`。说明、顺序和测试见 `4bb0d546:docs/kernel-refactor/billing-plugin.md`。

```python
class ModelMeter(Protocol):            # 每次模型调用的准入和计量；注册表里只有一个
    name: str
    async def start(self, *, model_id, session_id, user_id, message_id, kind) -> Meter | None: ...
    def long_context_cutoff(self, model_id: str) -> int | None: ...

class Meter(Protocol):                 # 一次调用开着的计量表
    finished: bool
    async def finish(self, usage: dict | None) -> Any: ...   # 返回积分，算不出价是 None

class AnswerGate(Protocol):            # 用户对持久化提问的答复；按注册顺序全部执行
    name: str
    async def check(self, session_id, questions, answers) -> None: ...
    def accepted_locked(self, session, questions, answers) -> None: ...
```

| 接口 | 何时调用 | 失败策略 | 顺序 |
|---|---|---|---|
| 模型计量 `start` | `stream_llm`（`complete` 经它调用）里运行检查（当前运行、Task 挂起）之后、构造请求之前；随后内核调 `bind_model_billing` | 抛出即拒绝，什么都不发；返回 None 表示这次不计量 | 只有一个 |
| 模型计量 `Meter.finish` | 流的 finish/error 事件交付前一次；消费者提前关流时在 `finally` 里用已观察到的用量结算，受 `asyncio.shield` 保护；`complete` 的每次尝试各结算一次 | 异常原样抛给调用方 | 每次调用恰好一次 |
| 模型计量 `long_context_cutoff` | `context_budget.stage_summary_threshold` | 异常原样抛出；没注册时是 None | — |
| 答复闸门 `check` | `question._resolve` 收到答案（不含拒绝）时、交给助理接管和应用之前；不在事务里 | 抛出即拒绝这次答复，异常到调用方 | 注册顺序，第一个拒绝生效 |
| 答复闸门 `accepted_locked` | `resolve_locked` 接受答案时，在锁住会话的那个事务里 | 只许改传进来的会话行，不做 I/O；异常原样抛出 | 注册顺序 |

## 带类型的结局、Task 挂起检查、运行参与者、回合策略（助理搬迁第三波，2026-11-29）

助理搬出内核时加的五个接口，都在 `agent/extensions.py`，使用者是 `assistant/plugin.py`（运行参与者另有 `assistant/interaction.py` 的汇报停止和 `notifications/plugin.py` 的运行结束通知）。每个调用点怎样落实每种结局、挂起检查在哪个事务里、改动前后的对照，见 `4bb0d546:docs/kernel-refactor/assistant-outcomes.md`。

```python
class Outcome(StrEnum): ABORT; END_TURN; FAIL_TURN; FAIL_STEP   # REFUSALS = {ABORT, FAIL_TURN, FAIL_STEP}

@dataclass(frozen=True)
class Refusal:                          # 内核读到的一个异常：结局、稳定代码、公开消息，外加工具卡的标题和两种错误文字
    outcome: Outcome; code: str; message: str; plugin: str = ""
    title: str = ""; not_started: str | None = None; started: str | None = None

class StepRefused(Exception): ...       # 内核自己拒绝一次请求（FAIL_STEP），带代码

class OutcomeClassifier(Protocol):      # 注册顺序，第一个非 None 生效；不抛异常、不做 I/O
    name: str
    def classify(self, error) -> Refusal | None: ...

class HoldPoint(StrEnum): RUN_RESERVE; RUN_RECOVER; CHECKPOINT; INPUT_CLAIM; ANSWER_APPLY; RUN_START; STEP; MODEL_REQUEST; ATTACHMENTS; HEARTBEAT

@dataclass(frozen=True)
class Claim: plugin: str; kind: str; id: str = ""      # 插件发、插件认，内核经 reserve_run(claims=...) 透传

class HoldCheck(Protocol):             # *_locked 在调用方事务里、内核锁住 session 之后；只锁插件自己的行，不提交
    name: str
    async def held_locked(self, db, session, point, *, lock=False, claims=()) -> Any: ...
    async def require_locked(self, db, session, point, *, lock=False, claims=()) -> None: ...
    async def held(self, session_id, user_id, point) -> Any: ...
    async def require(self, session_id, user_id, point, *, abort=None) -> None: ...

class RunParticipant(Protocol):        # 每个方法可选，内核仅调用参与者实现的方法
    name: str
    async def reserved_locked(self, db, session, state, claims) -> None: ...      # 驱动：预留
    async def recovered_locked(self, db, session, state, record) -> None: ...     # 驱动：接管
    async def read_continuation(self, db, session_id, run_id, generation) -> RunContinuation | None: ...
    async def released_locked(self, db, session, ending_run) -> None: ...         # 驱动：释放
    async def cancel_requested_locked(self, db, session, *, expected_run_id) -> str | None: ...  # 停止：提问运行时和驱动；返回自己收掉的运行
    async def finished(self, ticket, *, failed) -> None: ...  # 提问运行时：运行结束，提交之后

class AgentChoice(Protocol):           # 第一个非 None 生效
    name: str
    async def agent_for_turn(self, session, user_message_id) -> str | None: ...

class FollowThrough(Protocol):         # 只在循环本来会再走一步时被问；第一个提醒生效
    name: str
    async def reminder(self, reply: StoppedReply) -> str | None: ...
```

| 接口 | 何时调用 | 失败策略 | 顺序 |
|---|---|---|---|
| 结局分类 | 内核捕获异常的约二十处，经 `refusal_of` / `outcome_of` / `refused` | 分类器本身不抛异常；分不出来（None）就按普通异常处理 | 注册顺序，第一个回答生效；内核自己的 `StepRefused` 先于任何插件 |
| 挂起检查 | 见 `HoldPoint` 的十个点 | `require*` 抛插件自己的异常，`require` 先置 `abort`；`held*` 返回挂起对象或 None | `require*` 按注册顺序全部执行，第一个抛出生效；`held*` 第一个非 None 生效 |
| 运行参与者 | `reserve_run` 写完并 flush 驱动状态之后；`reserve_recovered_run` 追加 `turn.recovered` 之后（只在 `reserved`）；`RunLease.release` 释放了这一代之后、写会话状态之前；`cancel_session` 带 `expected_run_id` 时记录取消之前，`driver.request_abort(reason="user_stop")` 写完停止请求之后（返回了运行 id 的，驱动在同一事务里作废提问、撤销运行、会话置空闲）；`finished`：`finish_run` 出错或空闲结束、租约丢失出错的事务提交之后（后两个见下一节） | `_locked` 的异常回滚整个事务，和内核自己的失败一样，只经 `db` 写，不提交；只有恢复认领可以改驱动状态的 `trigger_message_id`。`finished` 自己开事务，异常记日志、不上抛：运行的结局已经落库，通知失败不能把完成的回合变成失败 | 注册顺序 |
| 选 agent | `_resolve_step_agent` 解析出本轮 agent 之后、同步到会话之前 | 异常到运行 | 注册顺序，第一个非 None 生效 |
| 再走一步 | `_record_step_reply`：回复以 stop 结束且有文字、没中止、还有步数和请求次数、本轮还没提醒过 | 异常到运行 | 注册顺序，第一个提醒生效 |

`RunParticipant.read_continuation` 在调用方的事务里，按 `(session_id, run_id, generation)` 读取显式续跑绑定。读取可以在未持有会话写锁时执行，参与者只查询、不提交。已装配的内核无人认领时返回 `None`，多个参与者认领同一代或查询出错时向调用方报错。尚未安装注册表的进程在读取时报错，避免把续跑当成普通任务。生产装配要求 `assistant.control` 参与者实现此方法。

助理参与者读取既有的 `assistant.control.resumed` 事件，返回跨代稳定的命令号、原触发消息标识和模型提示。主循环放行续跑首步并注入提示，恢复逻辑按本代查找回答。附件交付核对原触发消息，缺失或不匹配时终止，匹配时沿用同一命令的重试键。[变更设计与验收](../plans/run-continuation-binding.md)

不注册任何插件时：没有异常有结局（内核的 `StepRefused` 除外），没有挂起，没有参与者，agent 由用户消息决定，不会多走一步。

2026-12-08 起，结局分类、选 agent、再走一步并入 `TurnHook` 的 `request.error`、`step.pre`、`turn.stopping`，运行参与者的 `finished` 改成 `observe` 收到的 `RunFinished`，见[通用钩子](#通用钩子)；本节其余是当时的记录。

## 对话路由（2026-12-08）

产品聊天固定走 `PRODUCT_CHAT_MODEL / PRODUCT_CHAT_VARIANT`。插件可以让某些对话改走自己的路由，注册表里最多一个。唯一的使用者是 `billing/plugin.py` 的 `PartnerChatRouter`：`/v1` 会话以及它派生的 Task 和定时会话按部署的合作方聊天配置解析模型（`billing.partner.PartnerRoute`）；在产品模型上解除档案的固定档位（`ReasoningProfile.unpinned`），可选档案列出的 `low` 到 `xhigh`，默认 `xhigh`。路由的推理档只作用于本步模型的请求，工具改调别的模型时用那个模型自己的档。

```python
@dataclass(frozen=True)
class ChatStep:                        # 一步的模型、档位和该路由在这个模型上提供的推理档（ReasoningProfile，也从 agent.extensions 导出；None 用模型自己的）
    model_id: str; variant: str | None; reasoning: ReasoningProfile | None = None

class ChatRoute(Protocol):             # 一次运行里一条对话的路由
    model_id: str                      # 步内模型解析前，这次运行标注用的模型
    def step(self, user_message, *, agent_model=None, compaction=None) -> ChatStep: ...

class ChatRouter(Protocol):
    name: str
    async def route(self, session) -> ChatRoute | None: ...    # None：走产品路由
```

| 调用点 | 时机与行为 |
|---|---|
| `_start_run` | 每次运行问一次 `chat_route(session)`，结果存在 `_Run.chat_route` |
| `_claim_step_inputs` | 产品路由在这里开始上下文预取；有路由的对话推迟到本步模型解析之后，召回问题里的模型才与运行内一致 |
| `_resolve_step_agent` | 解析出 agent 后调用 `step(last_user, agent_model=agent.model, compaction=待续压缩的消息)`，结果绑定到 `ToolContext.chat_step`；模型请求从这里读取 `reasoning` |
| 标题 | `complete()` 调 `step(user_message)` 的模型，用该模型档案的默认推理档 |
| 提前召回 | `memory/recall_ahead.py` 经 `agent.loop.routed_step` 按运行的方式（本轮 agent 的模型、待续压缩的消息）问同一条路由，提前召回才会被运行采纳 |

`route` 和 `step` 的异常到运行。不注册路由时所有对话都走产品路由。

## 提问、审批和运行收尾的交互（第三波，2026-11-29）

当时是四个接口：`QuestionInteraction`（提问时绑定、读的可见性、接管回复、应用前复核和应用后结算、脱离代际的决定、经 Inbox 续跑；应用答案前的挂起合并时改成了上一节 `HoldCheck` 的 `ANSWER_APPLY` 点）、`AnswerExtra`（答复带的有名字的值）、`RunParticipant`（`cancel_session` 的停止、`finish_run` 的收尾；和上一节驱动的预留、接管、释放是同一个接口，合并时并成一个，见 `4bb0d546:docs/kernel-refactor/round2-wave3.md`）、`ApprovalInteraction`（权限请求的登记、接管回复、等待持久决定、关闭；2026-12-09 审批改成提问卡片后删除，见[持久审批](../plans/durable-approvals.md)）。每个方法都可选，按注册顺序调用；`_locked` 结尾的在内核锁住会话行的事务里运行。使用者是 `AssistantPlugin`（`assistant/interaction.py`）和新的 `NotificationsPlugin`（`notifications/plugin.py`）。调用点、事务、加锁顺序和锁竞争测试见 `4bb0d546:docs/kernel-refactor/assistant-interaction.md`。`question/`、`permission/` 对上层的 import 为 0。2026-12-08 起，`RunParticipant.finished` 和 `ApprovalInteraction` 的 `waiting`、`resolved` 这几个只做通知的方法改成 `TurnHook.observe` 的事实（`RunFinished`、`ApprovalWaiting`、`ApprovalResolved`；后两个随 `ApprovalInteraction` 删除），`NotificationsPlugin` 用一个 `notifications.turns` 接收，见[通用钩子](#通用钩子)。

### 加锁顺序

- 内核事务里的挂点：会话行（`lock_owned_session`，`FOR UPDATE`）→ `SessionExecution`（不加行锁，靠会话行串行）→ 插件自己的行（`AssistantTask FOR UPDATE`、`AgentDriverState FOR UPDATE`、通知的 advisory 锁）。
- 助理接管的答复（`maybe_reply`）和审批答复：在插件自己的事务里按"操作者（`FOR KEY SHARE`）→ 主会话（语言答复时）→ 执行会话 → Task"加锁，再回调内核的 `resolve_locked`。暂停（`accept_control_command`）也是"操作者 → 主会话 → 执行会话 → Task → 驱动状态"。所以各条路径在执行会话和 Task 之间的先后一致。

## 会话类型策略（第二轮第三波，2026-11-29）

助理搬出内核用的接口，都在 `agent/extensions.py`：`SessionKindPolicy`（默认 `PlainSessionKind`，按 `Session.kind` 注册）、`SessionCreation`、`ToolRestriction`（2026-12-08 起是 `ToolHook` 的 `tool.restrict`）、`AuxiliaryContext`、反馈原因，以及 `PromptSection.required` 和 `PromptRequest` 的 `calendar`、`language`、`carries_settings`。成员、调用点、事务和助理注册的值见 `docs/kernel-refactor/assistant-session-kind.md`。
