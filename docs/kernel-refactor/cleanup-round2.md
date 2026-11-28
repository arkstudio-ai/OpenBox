# 清理与收敛（第二轮第二波，2026-11-29）

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 3 节（两份尾部修复）、第 10 节“收敛重复”、第 11 节（溢出文件模型读不到）、第 12 节（没有调用方的代码）；`core-split.md` 和 `model-adapter.md` 里“没做的 / 有意保留的差别”。分支 `worktree-agent-afd3a654bd49517db`，从 `main@23d2ae4a` 开出。没有推送，没有部署，没有改数据库结构。

一共五件事。行为不变的改动和换行为的改动分开提交；换行为的两项各有一个 `agent_tuning` 开关，默认关，关着时回放和模型线缆录制逐字节不变。

## 1. 删掉没有调用方的代码

怎么判定“没有调用方”：先用脚本列出内核文件里所有顶层函数、类、方法和模块级常量，再在 `backend/`（含 `tests/`、`scripts/`）、`container/`、`.openbox/`（Skill 脚本）、`deploy/`、`k8s/` 的全部文本文件里按整词数出现次数，只出现一次（就是定义本身）的进入候选；再去掉 pydantic 校验器、SQLAlchemy 事件监听、插件可用的公开属性这类由框架调用的。字符串形式的引用（`monkeypatch.setattr("agent.x.y", ...)`、`importlib`、`getattr`）也是按词匹配的，一并排除了。另外单列了“只有测试调用”的一批，逐个看是生产路径已被替代的残留，还是测试用来核对不变式的工具。

| 区域 | 删了什么 | 调用方 | 提交 |
|---|---|---|---|
| `agent/task_handoff.py` | `create_task_handoff`（第 12 节），`abandon_task_handoff`、`publish_rejoined_parts`，以及只有它们用的 `_publish_part` 和三个 import | 前者只有测试；后三者没有任何引用。Task 子任务现在走 `agent/subagent_runtime.py`，不再写交接记录；恢复流程（绑定、完成、回并）仍处理已有的记录，保留 | `e8287205` |
| `session/compaction.py` | 整个文件（`filter_compacted`，第 12 节）移到 `tests/unit/compaction_filter_oracle.py` | 生产没有调用方，模型上下文走 `load_canonical_model_surface`。三个测试文件拿它核对压缩后的公共 Message 行，所以原样移进测试当参照实现（去掉没用的 `_has_compaction_part`） | `198fbbbe` |
| `skill/provider.py` | `PersonalLibrarySkillProvider._owned_cache`（第 12 节） | 只写不读。修订号里带 epoch，`invalidate` 自增 epoch 就够了 | `a7401ea7` |
| `agent/` | `driver.current_run_transport_lease`、`recover_expired_drivers`、`recover_expired_driver_sessions`；`inbox.ClaimedBatch.claimed_next_turn`；`processor._run_parallel_safe_groups`（已被 `tool_scheduler` 取代）；`compaction.COMPACTION_BUFFER`；`model_adapter.MODEL_ERROR_CODES`（码表写在 `model-adapter.md`）；`tool_exposure_budget.budget_exposure_plan` 别名 | 无任何引用 | `1f67df88` |
| `session/` | `agent_event_log._project_loaded_events`（投影走 `_project_fold`）和没用的 `lock_owned_session` import；`instruction.instruction_system`（旧加载器，它的配置分支在事件循环里永远走不到；生产用 `instruction_system_with_config`） | 无任何引用 | `0a6f47e1` |
| `tool/truncation.py` | `stop_cleanup_task`、没用的 `Path` import | `main.py` 只启动清理任务，没有地方停它 | `1adad1f6` |
| `agent/native_tool_search.py` | `stream_openai_responses_json` 和它的 `NativeHTTPError`、`stream_with_native_fallback`、`NativeCapabilityCache.load_session_state` / `project_session_state` 和它们用的 `NATIVE_CAPABILITY_STATE_KEY` / `_VERSION`、`build_openai_native_replay_input` | 只有测试。Responses 适配器自己发流、判定预流拒绝、回落到 portable；能力状态的持久化走 `session.internal_parts` 的 provider fallback status；循环用的是 `build_openai_native_replay_sequence`。对应测试删掉，过期、显式拒绝判定、回放顺序三条改成对生产函数测 | `71d6e717` |
| `agent/recovery.py` | 回并分支里永远走不到的 `not rejoin_only` 分支（合成终止回复、恢复回合归属、按触发消息过滤），见第 3 节 | 非回并的修复在前面已经返回 | `d8c822d9` |

`test_task_handoff.py` 里原来调 `create_task_handoff` 造数据，改成测试自己的 `_write_legacy_handoff`：写同样的行、父 part 指针和规范 part 事件，不做已删的写入器那套活父检查；只测那套检查的一个用例随之删掉。

**看过但没删的**（理由各不相同，列出来免得下一次再查）：

- 只有测试在用、但它们是核对不变式的工具：`verify_agent_event_parity`（47 个测试文件）、`rebuild_sql_read_model_from_events`、`event_prefix_digest`、`clear_event_fold_cache`、`RunLease.bind_trigger_message`、`effect_ledger.list_effect_evidence` / `unregister_effect_reconciler`、`internal_parts.rebuild_tool_exposure_state` / `get_provider_replay_parts_for_binding`、`tool_runtime.ToolRuntime.canonical_id_for_provider_name`、`tool_exposure.route_intent_packs`、`platform_plugins.load_platform_plugin`、`prompts.system.PROMPT_BASELINE_TOOLS`、`retry.MAX_RETRIES`、`agent_event_log.bootstrap_agent_event_log`。
- 没有调用方，但删掉会掩盖缺陷：`tool/filetime.remove_tracker`、`session/instruction.clear_claims` / `clear_all_claims`。真正的问题是没人调它们——`_trackers`（每个会话一个）和 `_claims`（每条消息一个）在进程生命期内只增不减。要修的是在会话结束、消息完成时调用，这是行为改动，没在这一轮做。
- 没有调用方，但可能是漏接线：`agent/schema.ensure_desktop_subagent_schema`。它给桌面 SQLite 补 `subagent_*` 表和 `authority_snapshot` 列，生产里没有地方调；它调的 `_upgrade_sqlite_subagent_schema` 只有测试和评测脚本在用。桌面版是不是靠别处的 `create_all` 兜住了，没有核实。
- 插件可用的公开属性：`tool/plugin_lifecycle.PluginLifecycleContext.plugin_name`。
- `tool/capability_search.MAX_SEARCH_CALLS_PER_STEP`：三个同组常量之一，另两个测试在用；单删一个意义不大。
- `agent/processor.py` 的 `_REPLAY_UNSAFE_EVENTS`、`DEFAULT_TOOL_BODY_TIMEOUT_SECONDS`、`SESSION_ERROR`、`SESSION_STATUS` 四个 import 在模块里没有用到，可能是给外部的转出口，没动。

**其他代理负责的文件里的候选**（这一波不归我，只列出）：

| 文件 | 候选 | 证据 |
|---|---|---|
| `agent/llm.py`（计费） | 第 12 节的 `_to_pydantic_messages` | 已经不在了 |
| `agent/llm.py`（计费） | `_stream_responses_api` 里 `_model_request` 出错直接抛出，`_stream_litellm_direct` 包了 try 产出 error 事件 | 第 4 节开关只改得到适配器里的那一半，门面这一半要在 `llm.py` 里加同样的 try（合并时已改，见 `round2-wave2.md`） |
| `session/session.py`（性能） | `workspace_identity_for`、`inject_cron_message_pair_once`、`get_parts_for_message` | 全仓库只有定义处一次（合并时已删，连同只有 `inject_cron_message_pair_once` 抛的 `CronInjectionDeferred`，见 `round2-wave2.md`） |
| `question/question.py`（记忆） | `QuestionReply` | 全仓库只有定义处一次（合并时已删） |
| `agent/extensions.py`（记忆） | `KernelExtensions.add_tool_finisher` | 只有测试调用（插件的公开接口，保留） |

## 2. 输出截断：一个入口，加溢出文件开关

**入口**：`tool/truncation.py` 的 `bound_tool_output(text, ctx=None)`。三个调用方都改成调它：`tool/tool.py` 的 `define_tool`（传本次调用的 `ToolContext`），`agent/task_handoff.py` 和 `agent/subagent_runtime.py` 的 `_project_result`（不传：它们在数据库事务里给子任务结果做出箱投影，不能去碰沙箱）。开关关时它就是 `truncate_output(text)`，内容、`truncated`、宿主机上的副本都和原来一样（提交 `dfd1546d`）。唯一的差别是 `define_tool` 不再在定义工具时绑定 `truncate_output`，而是每次截断时查模块属性；生产里没有人替换它，测试替换它时现在对所有工具都生效。

**开关 `tool_output_overflow_in_sandbox`**（提交 `c719625c`，修第 11 节的缺陷）：打开且该工作区在名单内时，超过 2,000 行或 50 KB 的工具输出：

1. 头尾照旧保留（同一套切法，`_cut`）；
2. 全文经本次调用的文件接口 `ctx.files`（`agent/execution_space.py`，没有注册执行空间时就是 `ctx.sandbox`）写到沙箱的 `/tmp/openbox-tool-output/<id>.txt`；
3. 头尾之间的说明改成指出这个路径，提示用 `read`（offset/limit）读一段或用 `grep` 搜；
4. 宿主机上给运维的副本照旧写，`TruncateResult` 多一个 `sandbox_path`。

放 `/tmp` 而不放项目目录，是为了不往用户项目里塞文件；`read` 和 `grep` 接受这里的绝对路径，默认权限规则也不拦。没有上下文（出箱投影）、上下文没有文件接口、`ctx.sandbox_error` 有值、写入失败或 15 秒没写完，都退回今天的行为（说明仍是“中间部分你拿不到”）。`RunRevoked`、`LeaseLostError` 和已注册阶段声明的控制异常不吞，照常抛出。配置读不出来按关处理。

已知的限制：沙箱里的溢出文件没有清理，跟着桌面 `/tmp` 的生命周期走；写入发生在工具体之后、仍在 `ToolHooks` 的资源作用域里，写失败会和工具体里的请求失败一样让这次资源操作记为结果不明。Task 子任务的结果在出箱投影里就截断了（`subagent_runtime` 把投影返回给活着的父会话，那里不写沙箱），截断后的内容不超过上限，`define_tool` 不会再截，所以开关打开时子任务的超长结果仍是今天的说明；完整答复在子会话的记录里。

测试：`tests/unit/test_tool_output_overflow.py`（关、开、短输出、四种无可用沙箱、写失败、租约丢失不吞、`define_tool` 开关两态、两个出箱投影不传上下文、`SimpleNamespace` 上下文）。

## 3. 两份尾部修复

结论：**部分重复**。两处对“一条 Assistant 消息里开着的东西”的处理完全一样，选哪些消息、怎么收尾消息本身不一样（提交 `d8c822d9`）。

| | `session/agent_event_log.py` 的 `_repair_projected_tail_locked` | `agent/recovery.py` 的 Task 回并（`rejoin_only`） |
|---|---|---|
| 谁调用 | 冷加载模型上下文（`load_canonical_model_surface`）；周期恢复的非回并路径（经 `repair_canonical_tail_locked`） | `reconcile_completed_task_handoffs` 和子任务出箱回并 |
| 选哪些消息 | 按事件折叠的逻辑回合分组，跳过当前活的那一代 | 只看这次回并投递到的那几条 Task 消息 |
| 消息怎么收尾 | 只把回合里最后一条 Assistant 标成 aborted；缺回复时合成一条 aborted 回复；补遗留锚点 | 每条没结束的投递消息都标成 aborted |
| 一条消息里开着的 part | 待执行的工具 → 未开始；执行中的 → 结果不明；没有 step-finish 的 step-start 补一个 | 同左，逐字一样（错误文字、元数据、事件顺序） |

所以把相同的那一步收成一个原语 `close_open_parts_locked`（在 `agent_event_log`，连同恢复码 `TOOL_NOT_STARTED`、`TOOL_OUTCOME_UNKNOWN` 和两条错误文字），两处都调它；`agent.recovery` 改为从那里导入这两个码（测试照旧能从 `agent.recovery` 取）。不同的那一半留在各自的调用方。

顺带：`repair_interrupted_session` 里非回并的修复在调用规范修复后就返回了，后面那段代码只在 `rejoin_only=True` 时跑，可其中有三处分支以 `not rejoin_only` 为条件（合成终止回复、恢复回合归属、按触发消息过滤），永远走不到，删掉。SQL 条数、事件和顺序都不变；`recovery.py` 从 1,186 行降到 1,016 行。

## 4. 两条模型通道的分歧，放在开关后面

开关 `unified_model_channel_rules`（`agent/model_responses.py`，按请求的 `trace_ctx.workspace_id` 判名单）。打开时 Responses 通道按 LiteLLM 通道的规则走：

| 分歧（`model-adapter.md`“有意保留的差别”） | 关（今天） | 开 |
|---|---|---|
| 回复因 `max_output_tokens` 截断 | 整段作废，`OutputLimitReached` | `response.incomplete` 交给共用的 `settle_finish`（`max_output_tokens` 记作 `length`）：聊天回复有文字、没有工具调用时保留，追加 `TRUNCATED_REPLY_NOTE`，`finish` 带 `truncated: true`，捕获以 `completed / length` 结束——和 LiteLLM 的 `chat_length_truncated` 录制一致；只在最终事件里成批给出的文字也会取出来。没有文字、或工具参数被截断时报“模型回复未完整结束（length）”，和 LiteLLM 同一句话；其他未完成原因（如 `content_filter`）同理 |
| 构造请求出错 | 直接抛出 | `build_request` 移进 `try`，产出 `error` 事件（同 LiteLLM） |
| 压缩请求没有完整结束 | “Compaction response ended before response.completed” | `settle_finish` 的“Compaction response did not finish normally: missing finish / length”；截断时仍是 `OutputLimitReached`，压缩照样能要求更短的摘要 |
| 网关观测 | 没有，只有 `stream_llm` 的 `bounded_stream` | `agent.gateway.Observation` 包住请求：进入 HTTP 流受首包期限约束，SSE 事件受首包/空闲期限约束（`response.created`、`in_progress` 和坏行不算进展），结束时打 `gateway timing` 日志，TCP/TLS 层的预派发失败照 LiteLLM 打标 |

为了网关观测，`Observation.chunks` 多一个可选的“什么算进展”参数（默认仍是原来读 Chat Completions chunk 的规则），Responses 的连接池加了和 SDK 池一样的 request 钩子。钩子只在有观测正在派发时记录传输阶段，否则什么都不做；关着时线缆不变。

门面那一半（`agent/llm.py` 的 `_stream_responses_api` 在 `_model_request` 出错时直接抛）不在我的范围里，列在上面的候选表里。（合并时已改：开关打开时门面同样产出 `error` 事件，关着时照旧抛出，见 `round2-wave2.md`。）

**关着时逐字节不变**：`tests/unit/test_model_adapter_wire.py` 的 48 个录制场景原样通过，录制文件没动。**开着时**：`tests/unit/test_unified_model_channel_rules.py` 把录制里除两个分歧场景外的 17 个 Responses 场景和 3 个原生 Tool Search 场景在开关打开时再跑一遍，要求和录制完全相同；另有截断保留（流式、成批）、无文字截断、截断的工具参数、压缩截断、压缩未完成、其他未完成原因、构造出错（两态）、网关观测（两态）、空闲期限触发 `GatewayTimeout` 的用例。

## 5. 两条 prompt 入口

第 3、10 节说的“两条 prompt 入口”是用户输入的两条受理路径，不是系统提示词的组装：`api/sessions.py` 里默认的 `_send_legacy_prompt`（抢占正在跑的回合、同步返回完整消息、附件投递失败后继续对话），和显式 `delivery=followup/steer/inject` 时走的 Inbox（`_accept_prompt` → `agent/inbox.py`，先持久化再认领，附件严格失败）。两条都还在。

这一轮**没有收敛**。两条路径语义不同，行为不变的门面只能把 `send_message` / `send_message_async` 里重复的分派（受管会话 → 旧路径 → Inbox）挪到一个函数里，两份实现一份也去不掉。真正的收敛是让 Inbox 增加一种“抢占”投递，复现旧路径的语义，然后旧路径改走 Inbox——这是行为改动，要单独的开关和评测；而且 `api/sessions.py` 不是内核文件，也不在这一波的范围里。系统提示词的组装只有一处（`loop._build_system_prompt` 加 `agent/prompts/layout.py`），不存在两条入口。

## 数字

**行数**（`main@23d2ae4a` → 现在）：

| 文件 | 改前 | 改后 |
|---|---|---|
| `agent/task_handoff.py` | 1,119 | 899 |
| `agent/recovery.py` | 1,186 | 1,016 |
| `agent/native_tool_search.py` | 916 | 756 |
| `agent/driver.py` | 1,575 | 1,536 |
| `agent/processor.py` | 1,824 | 1,776 |
| `session/instruction.py` | 276 | 203 |
| `session/compaction.py` | 168 | 0（移到测试） |
| `session/agent_event_log.py` | 3,381 | 3,398（加了共用原语） |
| `tool/truncation.py` | 235 | 328（入口和开关） |
| `agent/model_responses.py` | 711 | 809（开关） |
| `agent/gateway.py` | 219 | 232 |

生产代码（`backend/` 不含 `tests/`）19 个文件，加 420 行、删 1,088 行，净减 668 行（其中 168 行是移进测试的 `session/compaction.py`）；测试加 696 行、删 182 行（两个新测试文件、移进来的参照实现、改写的 handoff 测试）。

**内核对上层的 import**：226，没变（删掉的代码里没有上行 import；新代码只 import 内核和底座）。基线文件不用重生成，`scripts/kernel_import_baseline.py` 报告与源码一致。

**`make check-kernel`**：每个提交后都跑，25 项全过（依赖方向、SQL 门槛、回放）。SQL 门槛的 `BUDGET` 没动。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree，`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、Docker、PostgreSQL、Redis。

- **每个提交**：`make check-kernel` 25 项全过，外加改动或删除所涉模块的定向测试（按 import 和 monkeypatch 目标 grep 出来的文件）。其中较大的几批：恢复和尾部修复相关 26 个文件 302 通过、1 跳过；截断相关 8 个文件 149 通过；模型通道和网关相关 13 个文件 363 通过；原生 Tool Search 相关 6 个文件 185 通过；Skill provider 相关 6 个文件全过。
- **模型线缆录制**：`test_model_adapter_wire.py` 48 个场景在开关关时原样通过，录制文件没有改。
- **内核相关的那一批**：`baseline-tools/` 的三个脚本，选出 388 个文件（unit 382、integration 5、replay 1），一个文件一个 pytest 进程，600 秒上限，三批并行，实际约 15 分钟（各文件耗时合计 2,563 秒；机器上同时有别的代理在跑测试）。

  | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 | 超时 |
  |---|---|---|---|---|---|---|
  | 388 | 5,583 | 5,544 | 0 | 0 | 39 | 0 |

  没有失败，所以没有要拿到 `main@23d2ae4a` 导出上对照的用例。跳过的 39 个都要 PostgreSQL，和基线一样。选中的文件里包括这一波新加的 `test_tool_output_overflow.py`（13）和 `test_unified_model_channel_rules.py`（32）；`test_filter_compacted.py` 改成 import 测试里的参照实现后不再 import 内核，落选，单独跑过，通过。
- 有一次把模型通道相关的 13 个文件放在一个 pytest 进程里跑，卡住近 10 分钟没有进展（CPU 几乎为零）；逐个文件跑和随后整组重跑（363 个，24 秒）都通过，上面那批里这些文件也都通过；判断是当时机器上并行的测试互相争用，不是代码问题，但没有查到具体原因。

## 留给以后的

- 沙箱溢出文件的清理；子任务的超长结果也写进父会话的沙箱（出箱投影在事务里，要挪到事务外做），说明里指向子会话而不是“缩小输出再跑一次”。
- `filetime._trackers`、`instruction._claims` 只增不减：在会话结束和消息完成时调用已有的清理函数。
- `ensure_desktop_subagent_schema` 是不是漏接线，要在桌面版上核实。
- ~~`agent/llm.py` 门面里 Responses 请求解析出错仍直接抛出（见候选表）。~~ 合并时已改，见 `round2-wave2.md`。
- 两条 prompt 入口的真正收敛（见第 5 节）。
- 两个开关都要先在内部工作区打开、过评测再全量；全量之后按 `AgentTuningConfig` 的约定删掉开关和旧路径。
