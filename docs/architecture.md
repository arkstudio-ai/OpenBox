# Agent 内核

Session Driver 为每个回合分配 `run_id` 和 `generation`。Inbox 持久化新输入和消费状态；主循环在这次执行权下组织上下文、请求模型、执行工具，再把步骤、结果及其事件写入会话。入口保留在 [Driver](../backend/agent/driver.py)、[Inbox](../backend/agent/inbox.py)、[loop.py](../backend/agent/loop.py) 和 [processor.py](../backend/agent/processor.py)。

## 目录与责任

助理的工具注册、参数和按领域分组的处理函数放在 [assistant/tools/](../backend/assistant/tools/)。Light 的商业片制作、审核和恢复放在 [light/commercial/](../backend/light/commercial/)，模型使用的工具名称和持久化任务标识沿用原值。新增产品能力时先在所属产品声明，生产进程和行为评测从同一装配入口取得清单。[生产装配](../backend/kernel_plugins.py)

| 要改的行为 | 所属模块 |
|---|---|
| 模型请求、重试、流读取 | [agent/model/](../backend/agent/model/) 管理通道适配和冻结的请求。单步在大小和预算校验完成后派发。|
| 历史、上下文压力、压缩与 token 计量 | [agent/context/](../backend/agent/context/) 投影当前可读取的事件，并为聊天、摘要和候选估算提供同一份历史边界。|
| 工具选择、暴露预算、别名和调度 | [agent/tools/](../backend/agent/tools/) 以本步有效目录构造执行范围。直接调用和 batch 子调用使用同一份绑定和有界调度器。允许并发的执行体可以重叠，结果按调用顺序提交。|
| 公开协议、注册与分发 | [agent/extensions/](../backend/agent/extensions/) 维护唯一注册表，按能力分发。应用在 [kernel_plugins.py](../backend/kernel_plugins.py) 注册和校验生产必需能力；产品的启动检查、调度器、后台 worker 和关闭也由插件钩子按这里的注册顺序执行，入口只保留内核服务。[启动与关闭顺序](kernel-refactor/plugin-interfaces.md#启动与关闭顺序) |
| 工具框架、通用实现和平台插件 | [tool/framework/](../backend/tool/framework/) 定义工具和执行规则，[tool/builtin/](../backend/tool/builtin/) 放通用实现，[tool/platform_loader/](../backend/tool/platform_loader/) 发现、加载及退出旧版平台插件。|
| 产品规则与供应商 | [Light](../backend/light/) 拥有制作流程；[Assistant](../backend/assistant/) 拥有 Task、审批、预算和交付；[图片](../backend/image/)与[视频](../backend/video/)拥有各自的工具和供应商。图片、发布、热点和自动营销各自注册工具目录，生产装配保持工具顺序。|

每轮由 `_Run` 持有身份、租约、预算、取消信号和跨步计数，跨步携带的工具材料在 `TurnToolState`，各步领取到的轮次输入在 `_TurnInputs`。步骤状态在阶段之间传值：领取返回本步输入 `_StepInputs`；规划把智能体、工具（权限钩子、工具目录、执行绑定、结构化结果）、系统提示和历史投影填进一个 `_StepRequest`；系统提示一次运行只渲染一次，存在 `_Run`，智能体、模型或其他渲染输入变了才重新渲染，运行中途改的简介和记忆从下一次运行起生效；派发返回 `_ProviderStep`，持有本步的助手消息、模型尝试和结果；结算创建 `_StepReply`，记录结束原因，返回后续步骤决定。延迟发现与工具回执绑定到创建它们的步骤。末次回复的截断状态保留到整轮结算。模型上下文窗口由模型配置与模型族默认值共同决定，压缩和 API 读取同一入口。[回合编排](../backend/agent/loop.py) · [模型窗口](../backend/agent/model/capabilities.py)

连续步骤的输入 token 数重复时，Loop 结合模型实际可见的用户输入和工具回执判断是否停滞。旧步骤缺少可验证的进展记录时，从新完成的步骤重新积累证据。[停滞检测](../backend/agent/context/stall.py)

## 一次模型请求

聊天和摘要使用同一个[历史投影](../backend/agent/context/history.py)，先过滤瞬时记忆、受限的会话读取和旧二进制工具输出。聊天、摘要共用[可中断的流读取](../backend/agent/model/stream.py)。单候选的首次请求先检查上下文大小，再扣减额度。每次摘要调用计入其所属会话。Assistant 在同一读事务内解释额度回执和报告来源，派发前内核核对运行代次和事件前缀。[请求准备](../backend/agent/model/request.py) · [预算契约](kernel-refactor/plugin-interfaces.md#回合预算与请求复用)

模型层和调用方对一个模型只问它的档案 `ModelProfile`：通道、窗口、输出上限、推理档位及其线上参数、视觉、缓存方式、工具方言、编辑器偏好、响应期限、图片计价，以及基础提示词是否要求每条消息只调一个工具（`one_tool_per_message`，目前没有模型开启）。配置声明的字段（`models[]` 条目优先，其次是固定的产品档位 `PRODUCT_CHAT_TIERS`）原样生效，未声明的由 `seed_profile` 按模型 ID 补齐，每个模型记一次日志。输出上限只有一条规则：`models[].max_tokens` 按声明生效；产品档位的或按 ID 补齐的上限不超过窗口的一半。对话路由在某个模型上提供的推理档（`ChatStep.reasoning`）从该模型档案的推理字段派生。通道只来自声明，未声明时走 Chat Completions，模型名不决定通道。固定的产品模型声明了 Chat Completions。`stream_llm` 按档案的通道取适配器，只有 Chat Completions 和 Responses 两个，声明了其他通道的模型在发请求前被拒绝。[模型档案](../backend/agent/model/profile.py) · [按 ID 补齐的规则](../backend/agent/model/capabilities.py)

Agent 循环之外只要完整答复的调用方（会话标题、bash 空闲判断、视频和素材的画面读取）用 `complete()`：它在重试策略下消费 `stream_llm`，沿用档案的参数、响应期限、运行检查和计量，答复到输出上限时抛 `OutputLimitReached`。价格已含在别的收费里的调用传 `metered=False`，不开计量。原来的 `metered_completion` 已删除。Light 的参考图质检、参考方向和 Wan 编辑三处仍直接调 `litellm.acompletion`：参考图质检按调用传高或低推理档位，固定模型的档案只有一档；三处都把请求记作服务调用（`capture_service_dispatch`），迁移会同时改变请求和轨迹记录。迁移前须先让固定模型的档案支持按调用选择视觉推理档，调用处有 `TODO(refactor 19)`。[完整答复](../backend/agent/model/llm.py)

无输出重试与可安全重发的半途断流都经过 Loop 的预算、权限和请求冻结。故障时间预算计入不可用的请求和退避，已输出内容的可重放流最多重放两次，流正常关闭却没有结束标记也按断流重放。次数、重放数、窗口和间隔集中在 `RetryPolicy`，是否重试只看适配器给出的失败码。运行代际失效或已接收不可重放的原生工具事件时结束该次尝试。请求准备阶段接收本步材料、工具绑定、模型标识和租约核验函数，以当前事件版本冻结请求。准入只持有预算和复核会话模式所需的能力。结算根据 `StepResult`、取消信号和产品策略决定继续、暂停或结束，由编排层写入事件。[请求与结算](../backend/agent/loop.py) · [结果判定](../backend/agent/step_result.py) · [重试策略](../backend/agent/model/retry.py)

系统角色只承载一次运行各步相同的平台规则：同一运行内，以及工具集合相同的两轮之间，系统消息逐字节相同，回放逐场景核对。会话类型按回合选定的工具范围（例如助理的报告回合）由系统消息直接列出，同一回合的各步不再附带收窄说明。只属于本步的平台指令，包括单步的工具收窄（如审查修复）、报告约束、任务恢复、续跑说明、沙箱可用性和结构化输出要求，合成一条 `<system-reminder>` 消息放在历史之后，只随本次请求发送，压缩请求不带。Light 的表单值、示例与回执作为参考资料随输入投影。用户文字、工具输出和摘要保留字面内容。用户消息的接收时间跟随对应消息。预算按本次实际发送的消息、工具定义和模型输出预留估算。只有路由、工具、历史前缀和估算器均一致，才沿用上次供应商输入高于当时本地估数的差额。历史改写、工具收窄、旧记录缺少依据或原生工具搜索可能降级时，重新估算。同一次发送尝试中，候选与冻结请求的载荷、有效限制及校准依据一致时共享一次本地完整计量，传输重试独立核验。[本步指令](../backend/agent/context/request_messages.py) · [计量](../backend/agent/context/budget.py)

用户点选的 Skill 记成一次已完成的 `skill` 调用：工具声明 `input_calls`，首个看到这条输入的步骤在模型请求之前按用户的权限加载，结果与模型自己加载时同一个渲染函数、同样的元数据（`skill_sha256`），由处理器写进一条独立的助手消息，调用 id 由会话、输入片段和工具决定，同一回合的后续步骤和重试据此不再重写。此后它就是普通的工具历史：后续请求和后续回合照常读到，单条结果上限、同名正文的取代规则和压缩摘要与模型加载的正文相同。点选与模型自主调用分别准入。用户已无权打开的点选记为关闭，并清除会话里该 Skill 之前的正文；需要审批的点选记下来源，本回合模型自己的 `skill` 调用经审批后可以打开它。Skill 目录、搜索和工具准入共用同一权限判断，平台规则或父 Agent 禁止的 Skill 不会出现在目录中。普通任务可以根据短目录直接用 `skill` 加载，或先用 `skill_search` 搜索用户安装的工作流。[Skill 生命周期](SKILL_PROVIDER_LIFECYCLE.md) · [点选](../backend/skill/selection.py) · [记录输入调用](../backend/agent/processor.py)

每次 provider 尝试冻结工具的规范 ID、可执行范围、线上别名、绑定摘要和方言。便携发现模式中，本步搜索结果从下一步才可调用。批量子调用同样先解析本次请求的别名，再检查权限和执行范围。路径审批和实际文件读写、命令启动与取消绑定到当次执行空间。执行空间由插件注册的提供者打开、准备、收尾、接收附件和释放，打不开时由它说明原因，运行继续普通对话，内核不导入沙箱模块。[工具绑定](../backend/agent/tools/runtime.py) · [工具流水线](kernel-refactor/tool-pipeline.md) · [执行空间](../backend/agent/execution_space.py)

Light 为海报、视频等制作会话选择工作流，将按钮动作、工具白名单、输出语言和回执结算放在同一产品内。海报文案保存后才能结束准备；已生成海报需要模型检查成图再交付。视频按模板检查工具、动作和终态，暂停时保留原始错误。普通聊天沿用语言提示并隐藏按钮专用工具。[Light 工作流](../backend/light/workflow.py) · [工作流选择](../backend/agent/tools/catalogue_sources.py)

## 事务与恢复

一个运行只有一份租约，即会话的 Driver 行（`agent_driver_states`）：预约给出代际和所有者，运行的监视协程按数据库时钟续期，失去租约或回合被别的进程取代时设置 `abort`。`start_run` 在准入事务里把运行服务的回合纪元（`turn_epoch`）、来源和是否已有副作用写到这一行；执行行（`session_executions`）只记回合，`generation` 是回合纪元，`resume_pending`、`resume_error` 记续跑。每步开始、模型请求、工具派发和沙箱请求各用一条语句同时检查租约和回合，模型请求和工具派发在这条语句里顺带标记进展；运行自己的写入在写事务里用 `assert_run_fence_locked` 锁住 Session 和 Driver 行再写。运行结束时，主循环先给没结束的步骤记 `step.finished`，Driver 的 `release` 再在一个事务里结算回合（续跑或错误、会话状态、终态事实）并释放租约，提交后发布状态。进程死后租约过期，只由 Driver 恢复发现。接管（`reserve_recovered_run`）清掉死去运行的事实之前，先在同一事务里给它记 `run.interrupted`，所以重放预约阶段的提示词、结算已提交的回答和修复都不会留下没有终态的 `run.started`。`repair_interrupted_session` 在接管的维护代际事务里修尾部，按死去运行留下的事实结算回合，有待答卡片时会话停在 `waiting_input`。执行行的 `run_id`、`lease_until` 等旧列仍随开始、续期和释放镜像写入，只供上一版进程判断活性，所有环境换完后删除。运行的票据（`RunTicket`）、进程内撤销记录和过期运行碰到围栏时的拒绝（`RunRevoked`、`LeaseLostError` 和 Driver 的忙碌与恢复错误）放在叶子模块 [run_fence.py](../backend/agent/run_fence.py)，只为类型和异常导入它们的模块不会因此进入 Driver 与提问运行时所在的导入环。[一个运行只有一个租约](plans/run-single-lease.md) · [Driver](../backend/agent/driver.py) · [回合与续跑](../backend/question/runtime.py)

工具审批是提问卡片（`continuation.kind = "approval"`），与提问走同一条恢复路径，没有进程内或 Redis 里的副本。运行活着时，工具调用在运行的写入防护下提交卡片，读卡片行等待，最多 300 秒；回答由等待者自己在一个事务里应用：卡片记为已应用，「始终允许」在同一事务里写 `permission_rules`（带项目和执行空间种类），提交后发内部事件 `permission.granted`，其他进程据此同步规则缓存。到点没人回答，卡片过期，调用得到「Permission unavailable」。运行死后，顶层会话的卡片留在 `waiting_input`，回答经续跑 worker 应用：工具片段得到「已允许，尚未执行」或拒绝的结果，「允许一次」另留一次性授权，同一回合纪元里工具、参数和权限检查都相同的下一次调用直接用掉它。进程正常关闭时，等待中的顶层卡片不取消，调用挂在卡片上（`QuestionSuspended`），重启后照运行死后的路径回答。嵌套调用、子 Agent 会话、定时任务会话和 /v1 合作方会话的卡片只能活着等待，运行结束时取消。/v1 不显示审批卡片。[持久审批](plans/durable-approvals.md) · [审批卡片](../backend/question/approvals.py)

普通聊天的同步和异步入口共用持久 Inbox。客户端重用同一投递标识时，服务端先比较原始请求摘要，再决定是否抢占当前代际。同一请求沿用原回执；不同请求复用标识返回 409。连续受理的普通输入依发送顺序交给后续回合。用户停止生成时，尚未领取的输入全部取消，用户在输入框发出的那些随停止响应退回，两端放回输入框。已领取的输入不取消：停止先撤销运行再等它退出，被撤销的运行不能再写入，由停止接着保留的维护代际把它按 `aborted` 结算，并把未完成的回复和悬空的工具卡片收成中止。维护代际没有拿到或结算失败时，孤儿扫描在领取过期后做同样的收尾。见[停止时把排队消息退回输入框](plans/stop-returns-queued-input.md) · [停止后的收尾](../backend/agent/recovery.py)。

`task` 派生子 Agent 时在锁住父会话的事务里检查深度（最多三层）和整棵树上正在执行的子 Agent 数（`max_active_subagents_per_tree`，环境变量 `MAX_ACTIVE_SUBAGENTS_PER_TREE`，默认 10）。超过上限的调用得到工具错误，不创建会话。同一步并行的调用依次通过父会话行锁；树上不同父级同时派生时，超出的数目不多于同时派生的父级数。[子 Agent 受理](../backend/agent/subagent_runtime.py)

输入触发的任务关联、审核基线、审批和结果写入使用调用方已有的数据库事务。失败回滚后，重试沿用原输入和运行标识。恢复钩子分三个阶段，依次在回收过期 Driver 前、唤醒 Inbox 前、对账外部副作用前执行。[Inbox 事务事件](../backend/agent/extensions/inbox.py) · [Assistant 恢复](../backend/assistant/recovery_hooks.py) · [恢复服务](../backend/agent/recovery_service.py)

Fork 和压缩保留相关事件范围与未完成交互。只有提问例外：Fork 出的会话没有原会话的提问检查点，复制过去的等待卡片在子会话里标为已取消，原会话照旧等待回答。持有旧 generation 的执行者不能再写入结果。已发往远端的图片请求按稳定操作标识检查账本，结果未知进入人工核对（[列出待核对的记录](DEPLOY.md#七列出待人工核对的外部副作用)）。视频转存重试复用已支付任务的结果。[事件范围](../backend/session/event_range.py) · [副作用账本](../backend/agent/effect_ledger.py) · [媒体通道与恢复](media.md)

会话事件只追加不改写。内核只列自己的事件类型，产品在启动时登记自己追加的证据类事件（`add_evidence_kinds`）。证据类事件写入时载荷带 `ignorable: true`，回滚后的旧版本或没装该产品的进程读到不认识的这类事件就跳过；不带标记的未知类型仍然报错。事件载荷、公开快照和模型快照各有版本号，读取方接受 N 和 N−1，每一步一个升级函数（`FORMAT_UPGRADES`，目前为空），读取时升级，存储的事件不改写，前缀摘要按存储的字节计算。升版本分两次发布：第一次让读取方认识 N 并加上升级函数，写入方仍写 N−1；第二次写入方改写 N。这样回滚到上一版时，所有会话仍然可读。[事件折叠](../backend/session/event_fold.py) · [插件契约](kernel-refactor/plugin-interfaces.md)

会话事件按职责分在六个模块。[追加](../backend/session/event_append.py)在调用方的写围栏里追加事件、补旧会话的种子，并在写入边界清理供应商私有字段。[会话记录写入](../backend/session/transcript_writer.py)是消息、部件和私有供应商回放这些行的唯一写入口：`append(db, session_row, change)` 写行、追加事件、按折叠的单步结果更新或删除行、在事务里记录轨迹事实并在提交后发布；删除前按折叠核对替换记录，拒绝时抛 `TranscriptConflictError`。它还按配置 `transcript_parity_sample_rate`（默认 0.001，0 关闭）抽样写入，提交后在只读快照里比对日志折叠与行，不一致只记警告日志。其他模块只追加证据事件。[折叠](../backend/session/event_fold.py)不访问数据库，逐个事件得出公开投影、模型投影、前缀摘要和每条消息所属的逻辑回合。模型投影只读共享：折叠在下一个事件之前返回同一份，延伸出的折叠只重新投影存储状态变了的消息，要改消息的调用方自己复制。[折叠缓存](../backend/session/fold_cache.py)在进程内保留长会话的折叠，只读新事件。[尾部修复](../backend/session/tail_repair.py)关闭其他运行留下的未结束回合：`plan_tail_repair` 只看折叠、不访问数据库，决定关哪些回合，执行部分再按计划写入。[请求检查点](../backend/session/request_checkpoint.py)给出模型上下文，并在派发前比对事件前缀。检查点事件 `model.requested` 还记下这次请求读了哪段历史（`read_range`）、按顺序加了哪些只属于这次请求的内容（`additions`，包括上下文来源的贡献和历史投影改过的消息），系统提示、工具集和这些内容按摘要引用，正文在同一事务里按用户去重存进 `model_request_contents`；召回或重读的记忆，以及系统提示里取自记忆的风格条目和计划（`assistant/profile.py`），只记摘要和来源，不存正文。一段正文连续 `model_request_retention_days`（默认 30 天）没有请求引用，就由每日的内部维护任务 `model_request_contents_prune` 删除；检查点再次引用存了一天以上的正文时刷新它的时间。更早的请求只剩摘要，重建时把删掉的正文列为缺失。[请求重建](../backend/agent/context/request_messages.py)的 `reconstruct_model_request` 用事件日志和这张表还原逐字请求。运维在 `backend/` 下运行 [show_model_request.py](../backend/scripts/show_model_request.py) `<session_id> <request_id>`，按 `model.requested` 事件的请求 ID 打印模型当时收到的系统提示、消息和工具定义，只读；正文缺失时列出缺失的摘要，`exact` 为假。读取模型上下文（`load_canonical_model_surface`）不拿写围栏，也不追加事件；运行在每步开始时先调用 `repair_canonical_tail`，在单独的写事务里关闭旧回合、锚定本次运行的触发消息，然后再读。唯一的例外是缺模型种子的旧会话，读取前在单独的事务里补一次种子。完整的事件与读模型一致性检查、平衡诊断和读模型重建只有测试使用，见 [event_log_parity.py](../backend/tests/unit/event_log_parity.py)。

## 验证与迁移记录

仓库根目录的 `make check-kernel` 检查导入方向、接口与状态规模、执行空间调用及每轮 SQL 预算，并以默认配置回放固定场景。改到运行租约、受保护写入或行锁时再运行 `make check-kernel-pg`：它用 Docker 起一个临时 PostgreSQL 16（端口 `KERNEL_PG_PORT`，默认 55432），跑 SQLite 上会跳过的运行围栏与行锁并发用例，结束后容器随之删除。各包属于哪一层、每层可以导入什么、内核以外可以导入的内核接口，见生成的[后端分层](kernel-refactor/layers.md)。新增产品行为另运行对应的定向测试或行为评测。[后端开发约定](../backend/AGENTS.md) · [回放用例](../backend/tests/replay/test_replay.py) · [行为评测](kernel-refactor/eval-set.md)

上层依赖的分类见[计划 2](plans/agent-kernel-refactor.md)。工具执行、媒体插件和回合状态的验收，以及所有工作区共用的插件预加载规则，见[计划 3](plans/agent-media-refactor.md#实施与验收记录)。第一轮迁移及两次审查见 [DSH 对照记录](KERNEL_DSH_COMPARISON_20261128.md)第 26 至 29 节。
