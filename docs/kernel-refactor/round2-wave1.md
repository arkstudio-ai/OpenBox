# 第二轮第一波：五个分支的合并（2026-11-29）

分支 `kernel-refactor/round2-wave1`，从 `main@75b6af0f` 开出。五个分支各自的说明见同目录的 `core-split.md`、`model-adapter.md`、`tool-pipeline.md`、`prompt-structure.md`、`tool-exposure-round2.md`；这里只记合并本身。没有推送，没有部署，没有改数据库结构。

## 合并了什么

按顺序，每个分支一个 `--no-ff` 合并提交：

| 顺序 | 分支 | 内容 |
|---|---|---|
| 1 | `worktree-agent-a7178c1e7d103c278` | 核心拆分：`run_loop` / `process_step` / `ToolHooks` 拆成阶段，新模块 `context_pressure`、`image_window`、`provider_retry`、`token_accounting`、`tool_permission` 等 |
| 2 | `worktree-agent-a87138e1f058a5d9f` | 模型层：`ModelAdapter`、能力表、两个适配器，`llm.py` 成为门面 |
| 3 | `worktree-agent-a8c422497a1520e3e` | 工具流水线：`define_tool` 的阶段、续跑注册表、执行空间、内置工具目录和四个插件 |
| 4 | `worktree-agent-a9478e47c2c3bfe7d` | 提示词 B1/B2/B6 的开关、人设插件、`agent/prompts/layout.py` |
| 5 | `worktree-agent-a5240b256c597235d` | 工具暴露 B3/B4/B5 的开关、领域工具包、Skill 覆盖规则、Action Server 摘要复用 |

## 冲突和处理

| 合并 | 文件 | 处理 |
|---|---|---|
| 3 | `tests/unit/kernel_import_baseline.txt` | 没有手工合并：取合并前的版本，再用 `scripts/kernel_import_baseline.py --write` 重新生成 |
| 4 | `main.py`、`tests/conftest.py` | 插件全保留，两处一模一样：分支 3 的七个之后加 `LightPromptPlugin` |
| 4 | `tests/unit/test_memory_plugin.py` | 插件名单用合并后的完整名单；记忆段落的断言用分支 4 的"只看 `memory.` 段落"写法 |
| 4 | `tests/manual/agent_behavior_eval.py`（自动合并，但有语义冲突） | 分支 4 在 `install_runtime` 里直接替换 `extensions._installed`，会把 `run_suite` 刚装上的分支 3 插件整组换掉。改为把 `LightPromptPlugin` 加进分支 3 的 `eval_extensions()`，删掉那处替换 |
| 5 | `core/config.py` | `AgentTuningConfig` 取两边开关的并集（B1/B2/B6 在前，B3–B5 在后） |
| 5 | `main.py`、`tests/conftest.py` | 再加 `PlatformToolPacks`、`VideoToolPacks`，两处仍一模一样（分支 3 的测试会比对） |
| 5 | `tests/unit/test_memory_plugin.py` | 完整名单十个插件；保留分支 5 的"后面的工具包不带工具"断言 |
| 5 | `docs/kernel-refactor/plugin-interfaces.md` | 两个第二轮小节都保留 |
| 5 | `tests/manual/agent_behavior_eval.py`（自动合并，但有语义冲突） | 分支 5 在 `main()` 里用 `use(...)` 包住 `run_suite`，而 `run_suite` 自己又 `install(eval_extensions())`，领域包会被换掉。改为把两个领域包加进 `eval_extensions()`，删掉外层的 `use` |

合并后的插件顺序（入口、测试一致）：`tool.builtin`、`trajectory`、`memory.cleanup`、`memory`、`sandbox`、`assistant`、`tool.products`、`light.prompt`、`platform.tool_packs`、`video`。评测脚本装的是其中不依赖轨迹和记忆功能的那些：`tool.builtin`、`memory.cleanup`、`sandbox`、`assistant`、`tool.products`、`light.prompt`、`platform.tool_packs`、`video`。

`test_memory_plugin.py` 里的 `with_memory()`、`without_memory_feature()` 两个辅助没有加人设和领域包（分支 4、5 也没加）；它们关着开关时什么都不输出，加不加不影响那几个测试。

## 合并后的跨文件改动

每项一个提交，每次都跑了 `make check-kernel`。

| 项 | 改了什么 | 说明 |
|---|---|---|
| a | `agent/hooks.py` 的 `_dispatch_execute_body` 建一个 `ToolCall`，用 `admit_tool_call` 和 `run_tool_call(call, lambda: prepared.execute_fn(prepared.args, ctx))` 代替 `admit_tool`、`run_tool_resource_scope`、`run_tool_body`，外层的 `request_context` 不动；`_canonical_permission_patterns` 改用 `agent.execution_space.PathTarget` | 原样抛出那处用 `(RunRevoked, LeaseLostError, *tool_control_exceptions())`。轨迹分类那处原来是 `(CancelledError, RunRevoked, TaskSchedulingHeld, AssistantBudgetExceeded)`，没有 `LeaseLostError`，为了行为不变只把两个助理类型换成 `tool_control_exceptions()`，`not_started` 的判断同样换掉。注册了入口的插件时顺序、参数和异常处理都不变（新测试钉住：准入 → `request_context` → 资源围栏 → 回合截止 → 工具体）。不注册任何插件时，Task 挂起在 `ToolHooks` 里也成了普通工具错误，和 `define_tool`、`batch` 已有的行为一致；`test_tool_pipeline.py` 里对应的断言跟着改了输出格式。内核上行 import 233 → 226 |
| b | B6 接线：`loop._build_step_system` 把运行状态片段收进 `step_fragments`，可见性片段和结构化输出说明作为 `tail`，交给 `place_step_fragments`；请求组装在 `_insert_todo_pacing` 之后追加平台上下文消息，压缩请求不加 | 就是 `prompt-structure.md` 里的补丁，搬到拆分后的位置；`_Run` 多一个 `step_context` 槽位。开关关时回放逐字节不变。新测试（`tests/replay/test_replay.py`）用真实循环跑 `multi_step_tools`，修复模式从第 2 步起出现：关时第 2 个请求和第 1 个共享 0 条消息；开时四个请求的系统消息相同，每个请求完整重复上一个请求除末尾平台上下文之外的所有消息，且只有一条平台上下文 |
| c | `loop._assemble_step_tools` 给 `collect_exposure_signals` 传 `workspace_id=session.workspace_id` | `domain_intent_packs`、`resident_tool_promotion` 现在按工作区名单生效。新测试用真实循环确认信号带着 `w1`，并且随名单开关 |
| d | `api/metadata.py` 的 `list_skills`（workspace 一支）：该工作区打开 `unified_skill_registry` 时用 `merge_listing(..., precedence=precedence_for(workspace_id))` | 关着时仍是原来那段"容器胜出"的代码，一字未动。测试覆盖关、对别的工作区开、对本工作区开三种情况 |
| e | 删掉 `agent/loop.py` 对 `with_retry` 的 import，删掉 `agent/retry.py` 的 `with_retry` 和 `MaxRetriesExceeded` | 后端、测试、脚本里（含字符串形式的替换目标）都没有别的引用。只给 `with_retry` 用的 `asyncio`、`typing`、`bus`、`SESSION_STATUS` 的 import 一起删；`MAX_RETRIES` 测试在用，保留 |

## 数字

**内核对上层的 import**（每次合并后都重新生成了基线，只降不升）：

| 时点 | 总数 | assistant | tool | memory | sandbox | billing | light | project | notifications | skill | assets | cron |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `main@75b6af0f` | 296 | 147 | 54 | 30 | 27 | 9 | 8 | 8 | 7 | 4 | 1 | 1 |
| 合并 1（核心拆分） | 296 | 147 | 54 | 30 | 27 | 9 | 8 | 8 | 7 | 4 | 1 | 1 |
| 合并 2（模型层） | 292 | 147 | 54 | 30 | 27 | 5 | 8 | 8 | 7 | 4 | 1 | 1 |
| 合并 3（工具流水线） | 233 | 138 | 9 | 26 | 26 | 5 | 8 | 8 | 7 | 4 | 1 | 1 |
| 合并 4（提示词） | 233 | 同上 | | | | | | | | | | |
| 合并 5（工具暴露） | 233 | 同上 | | | | | | | | | | |
| 改动 a（hooks） | 226 | 133 | 9 | 26 | 24 | 5 | 8 | 8 | 7 | 4 | 1 | 1 |
| 最终（b–e 不变） | 226 | 133 | 9 | 26 | 24 | 5 | 8 | 8 | 7 | 4 | 1 | 1 |

按层：`main` 是 exec+ext 61、memory 30、platform-services 26、products 179（跨包 254，`tool/` 内部 42）；最终是 exec+ext 36、memory 26、platform-services 22、products 142，全部跨包，`tool/` 内部 0。

**行数**：

| 文件 | `main@75b6af0f` | 现在 |
|---|---|---|
| `agent/loop.py` | 5,206 | 3,538（分支 1 是 3,521，B6 接线加了 17 行） |
| `agent/processor.py` | 1,706 | 1,824 |
| `agent/hooks.py` | 1,110 | 841 |
| `agent/llm.py` | 2,326 | 973 |
| `tool/tool.py` | 371 | 433 |

**`make check-kernel`**：每次合并后 22 项通过；改动 b 加了两个回放用例（24 项），改动 c 又加一个，最终 25 项通过（依赖方向、SQL 门槛、回放逐字节相同）。SQL 门槛的 `BUDGET` 没动。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`、import 解析到 worktree、`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、Docker、PostgreSQL、Redis。

**内核相关的那一批**：`baseline-tools/` 的三个脚本，选出 386 个文件（unit 380、integration 5、replay 1），一个文件一个 pytest 进程，每个文件 600 秒上限，三批并行，实际 10 分 41 秒（各文件耗时加起来 1,828 秒）。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 |
|---|---|---|---|---|---|---|
| 原有文件 | 376 | 5,293 | 5,254 | 0 | 0 | 39 |
| 五个分支新加的（被选中的 10 个） | 10 | 247 | 247 | 0 | 0 | 0 |
| 合计 | 386 | 5,540 | 5,501 | 0 | 0 | 39 |

没有失败、没有超时，所以没有要重跑的文件，也没有要拿到 `main` 的导出上对照的失败。跳过的 39 个都要 PostgreSQL。已知不稳定的 `test_browser_action.py::test_whole_sequence_deadline_stops_work_before_lease_expiration` 和 `test_assistant_memory_v2` 的两个用例这次都通过了。

**新加的测试文件**（12 个，逐个单独跑，全部通过）：`test_action_server_skill_digest_memo` 9、`test_batch_tool_fetch` 11、`test_domain_intent_packs` 13、`test_execution_space` 7、`test_model_adapter` 54、`test_model_adapter_wire` 48、`test_prompt_structure` 74、`test_question_continuations` 9、`test_resident_tool_promotion` 7、`test_skill_precedence` 12、`test_tool_context_fields` 11、`test_tool_pipeline` 13。其中 `test_action_server_skill_digest_memo` 和 `test_skill_precedence` 不 import 内核，不在上面那一批里。

**import `main` 的集成测试**：`test_auth_api` 11、`test_mobile_push_api` 15、`test_voice_ws` 24、`test_ws` 5，全部通过。

**行为评测的假模型跑法**：`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，开关全关，同一条命令在本分支和 `main@75b6af0f` 的导出上各跑一次。

| | 本分支 | `main@75b6af0f` |
|---|---|---|
| 次数 / 完成 | 24 次，20/20 完成，4 个等人工 | 同左 |
| 每次步数 | 2.92 | 2.92 |
| 每次 token | 20,314 | 20,314 |

逐次比对：24 次的指标（步数、各类 token、工具调用数、`capability_search`、Skill 加载等）全部相同，工具序列、最终回复和卡片相同；工具轨迹里只有 id、时间戳和单元测试的耗时不同。分支 4 有意的评测脚本改动是 Light 入口的两道题（`merchant_menu_light`、`merchant_video_light`）改用 Light 模式的账号；开关关时人设段落什么都不输出，所以这两道题的 token 和步数也和 `main` 一样，区别只在打开 `unified_base_prompt` 时拿到商家人设。

顺带确认合并后的评测脚本里各分支的插件都生效：只开 B3–B5 四个开关时每次 20,307 token（分支 5 记的是 20,307），只开 B1、B2、B6 时 13,490 token（分支 4 记的是 13,490），步数都是 2.92。

## 没做的

- 五个分支各自"留给以后"的事项（`PromptRequest` 加 `session_id`/`tool_ids`、A3 清单表头、Action Server 下发、真实模型评测等）都没动，只把这一波要求的五处跨文件改动做了，并在各分支的说明里标了"合并时已改"。
- 真实模型评测：本地没有模型密钥，也不在这一波的范围里。
