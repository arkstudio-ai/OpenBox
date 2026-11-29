# 核心内部拆分（第二轮，2026-11-29）

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 10 节“之后按需做”里的“核心内部拆分”、第 16 节“留在核心、但要从大函数里拆成独立模块的”。这些模块仍是内核（都在 `agent/` 下），不是插件。

做法只有一条：**行为不变**。每一步都是能单独回退的小提交，纯搬迁和整理分开；回放用例逐字节不变，SQL 条数和提交次数不变，内核对上层的 import 基线一条没动。

## 六项核心机制

| 机制 | 现在的位置 | 原来在哪 | 说明 |
|---|---|---|---|
| 压缩和剪枝的触发 | `agent/context_pressure.py` | `run_loop` 六处、`process_step` 两处 | `ContextPressure` 保存一次运行里共享的计数（主动压缩失败次数、模型要求压缩的次数、阶段摘要区间和暂停、冻结候选的剪枝状态）。入口：`size_preflight` / `compact_for_step`（预先计量的请求）、`size_candidate`（冻结请求时）、`check_dispatch`（发出前最后一次）、`count_provider_compaction`、`compact_after_overflow`（模型报上下文溢出）、`prune_after_run`、`roll_assistant_history`。具体的压缩、剪枝仍是 `agent/compaction.py` |
| 图片窗口 | `agent/image_window.py` | `loop.py` | 条数上限、内联缓存和大小上限、`resolve_images`，原样搬迁 |
| 重试 | `agent/provider_retry.py` | `loop.py` 的 `_run_provider_attempts`、`processor.py` 的中途重放 | 错误分类和退避仍在 `agent/retry.py`。`loop._run_provider_attempts` 保留为包装：调度暂停、助理预算耗尽这两个产品异常由它映射成结果 |
| token 计量 | `agent/token_accounting.py` | `loop.py` | `current_context_usage`、`observed_context_tokens`、`step_token_usage` |
| 输出截断 | 未动 | `tool/truncation.py`，在 `tool/tool.py` 的 `define_tool` 里调用 | 不在 `run_loop`、`process_step`、`ToolHooks` 里，`tool/tool.py` 归别的改动；见下文“没做的” |
| 权限判定 | `agent/tool_permission.py` | `hooks.py` 的 `authorize_tool` 等、`loop.py` 的默认规则 | `ToolPermissionPolicy`：规则、继承的权限平面、判定顺序、重复调用拦截、审批。`ToolHooks` 继承它，只补三样要用上层模块的东西：助理的准入检查（`_admit_call`）、各工具的权限目标（`_extract_patterns`）、沙箱里解析出的规范路径 |

这几个新模块都不 import 内核以上的层；要用到上层的，由调用方传进来（例如助理预算的 `ContextVar`、摘要规则、part 守卫）。

## 其余从 `loop.py` 搬出的辅助

| 模块 | 内容 |
|---|---|
| `agent/message_projection.py` | 历史投影 `project_messages`（原 `_to_llm_messages` 的主体，按角色拆成几个函数）。三个上层的 part 守卫留在 `loop._to_llm_messages` 里，以回调传入 |
| `agent/request_messages.py` | 每次请求附加的内容：受理时间、历史工具名、Todo 提醒、步数上限提示等 |
| `agent/provider_request.py` | 冻结请求并按事件前缀 CAS 的 `_prepare_checkpointed_provider_attempt` |
| `agent/run_boundaries.py` | 步骤结束、失败步骤、变更卡片、收尾时关闭悬空的工具卡、运行结束状态 |
| `agent/turn_state.py` | 消息扫描、终止判定、选哪个 agent |
| `agent/tool_payload_report.py` | 每步工具定义的计量和 `tool_payload` 日志；硬上限仍在 `loop.py` 里检查 |
| `agent/session_title.py`、`agent/plan_part.py`、`agent/step_result.py` | 会话标题；计划卡片；`StepOutcome` / `StepResult` |

`loop.py`、`processor.py`、`hooks.py` 仍然导出原来的函数和类（`_to_llm_messages`、`resolve_images`、`_get_permission_rules`、`StepResult`、`ToolHooks` 等），产品代码的调用方不用改。不再从原模块导出的只有搬走的代码自己读的可变状态和常量（图片缓存和大小上限、滚动摘要的上限），以及原模块只为这些代码 import 的名字（例如 `loop.create_compaction`、`loop.prune_tool_outputs`、`processor.create_compaction`、`hooks.perm_mod`）；测试改为替换新模块，见下文。

## `run_loop` 和 `process_step` 的拆法

`run_loop` 现在是一个 42 行的驱动：`_open_run`、`_start_run`、`_run_steps`、`_close_turn_budget`、`_finalize_run`，每个异常处理和 `finally` 各是一个函数。`_run_steps` 按 `_STEP_PHASES` 的顺序跑一步：领取输入、定 agent 和模型、组工具、建上下文、记忆、系统提示词、绑定工具名、计量工具定义、计量请求和压缩、建 Assistant 消息、调模型、失败收尾、整理结果、落盘、回复与用量、决定下一步。原来的 `continue` / `break` 变成阶段返回 `_StepFlow.CONTINUE` / `BREAK`。

`process_step` 同样是驱动加阶段：`_open_step`、`_stream_response`（每种模型事件一个 `_on_*`）、`_close_stream`、`_validate_tool_calls`、`_run_tool_calls`（每个调用一组 `_prepare_tool_call` / `_commit_tool_call` / `_abort_tool_call` / `_time_out_tool_call`）、各异常处理、`_finish_response`。

转换是用脚本做的机械变换，语句和顺序不变：

- 跨阶段传值、或被闭包读到的局部变量，变成一个带 `__slots__` 的状态对象（`_Run` / `_Step`）的属性。闭包在调用时读属性，所以和原来嵌在函数里时一样看到最新值；只在一个阶段里先赋值后使用的临时变量仍是局部变量。
- 原来直接嵌在函数里的闭包变成模块函数，第一个参数是状态对象；调用处补上它，当回调传出去的用 `functools.partial`。
- 函数内的延迟 import 保留原句。别的阶段要用的内核模块就在那个阶段再 import 一次；跨阶段要用的上层名字（`assistant_budget`、`task_hold` 等）从状态对象上读，所以 import 基线不变。原来按调用时 import 的（例如 `agent.context_budget` 的函数）在新模块里仍按调用时 import，测试替换的函数照样生效。
- 搬走的代码保留原来的日志名（`agent.loop`、`agent.hooks`）。

## 数字

| | 改前（`main@75b6af0f`） | 改后 |
|---|---|---|
| `loop.py` 行数 | 5,206 | 3,521 |
| `run_loop` | 2,836 行 | 42 行（另有 9 行的 `_run_steps`） |
| `loop.py` 里最大的函数 | `run_loop` 2,836 | `_assemble_step_tools` 218 |
| `processor.py` 行数 / `process_step` | 1,706 / 1,195 | 1,824 / 80 |
| `processor.py` 里最大的函数 | `process_step` 1,195 | `_prepare_tool_call` 232 |
| `hooks.py` 行数 / 最大函数 | 1,110 / `authorize_tool` 178 | 840 / `_prepare_execute_impl` 164 |
| 内核对上层的 import（`scripts/kernel_import_baseline.py`） | 总 296，跨包 254 | 同左，逐条不变 |

## 测试里替换目标的变化

代码搬走后，原来在 `agent.loop` / `agent.processor` / `agent.hooks` 上替换、而读取处已经不在那里的名字，测试改成替换读取它的模块；意图不变：

- `loop._IMAGE_CACHE`、`loop._INLINE_IMAGE_MAX_BYTES` → `image_window`
- `loop.time`（重试的耗时窗口）→ `provider_retry.time`
- `loop.save_part`、`loop.update_message_info`（失败步骤收尾）→ `run_boundaries`
- `loop.prune_tool_outputs`、`loop.ASSISTANT_ROLLING_*` → `context_pressure`
- `processor.create_compaction` → `context_pressure.create_compaction`
- `"agent.hooks.perm_mod.ask"` → `"agent.tool_permission.perm_mod.ask"`
- `test_agent_loop_settle` 检查“运行内的落库调用都带 `run_fence`”时，原来只看 `run_loop` 和 `process_step` 的源码，现在看 `loop`、`processor`、`context_pressure`、`plan_part`、`run_boundaries` 整个模块

`loop.resolve_step_tools`、`loop._build_system_prompt`、`loop._ensure_title`、`loop.process_step`、`processor.stream_llm` 等仍在原模块里被调用，替换照旧有效。

## 没做的

- **输出截断的统一入口和溢出文件的存放位置。** 截断在 `tool/tool.py` 的 `define_tool`、`agent/task_handoff.py`、`agent/subagent_runtime.py` 三处调用 `tool/truncation.py`，不在这次拆分的三个函数里；`tool/tool.py` 这一轮归别的改动。把溢出文件写进沙箱会改变行为，要单独加 `agent_tuning` 开关。（第二轮第二波已做：入口 `bound_tool_output`，开关 `tool_output_overflow_in_sandbox`，见 `cleanup-round2.md`。）
- **带上层 import 的辅助没搬：** `_build_system_prompt`、`_insert_reminders`、`_report_candidate_identity` / `_assistant_admission_only`。搬走会让 import 基线逐条换文件（总数不变），留给助理、提示词段落那一波。
- **原生工具搜索的绑定**（`_bind_provider_tools` 里约 130 行）不依赖上层，可以再拆成独立模块；这一轮没拆。
- **产品逻辑没搬出内核：** 助理、记忆、Light、视频的调用点原样留在各阶段里。
