# 第二轮第二波：四个分支的合并（2026-11-29）

分支 `kernel-refactor/round2-wave2`，从 `main@23d2ae4a` 开出。四个分支各自的说明见同目录的 `cleanup-round2.md`、`memory-stage2-3.md`、`billing-plugin.md`、`performance-round2.md`；这里只记合并本身和合并后的两处改动。没有推送，没有部署，没有改数据库结构。

## 合并了什么

按顺序，每个分支一个 `--no-ff` 合并提交：

| 顺序 | 分支 | 合并提交 | 内容 |
|---|---|---|---|
| 1 | `worktree-agent-afd3a654bd49517db` | `80fd2a1c` | 清理：删掉没有调用方的代码；`tool/truncation.bound_tool_output` 一个入口和开关 `tool_output_overflow_in_sandbox`；两份尾部修复共用 `close_open_parts_locked`；开关 `unified_model_channel_rules` |
| 2 | `worktree-agent-a5ad7ef3fea3f6a7e` | `a43a3b89` | 记忆第二、三段：内核对 `memory` 的 import 归零；`ContextProvider` / `ReadScope` / `ContextIsolation` / `TransientOutput` / `HistoryProjection` / `SettlementParticipant`；`settle_claimed_inbox_items(memory_success=…)` 改名 `turn_completed`；`agent/recall_ahead.py` 搬到 `memory/recall_ahead.py` |
| 3 | `worktree-agent-a5821df82ef9f8be3` | `c19bd039` | 计费插件：`ModelMeter`、`AnswerGate`、`billing/plugin.py`、`project/plugin.py`（项目简介改成提示词段落）、`agent/usage.py` |
| 4 | `worktree-agent-a0256c1837f7fca1b` | `bdd8dc79` | 性能：每轮更少的 SQL 和提交；`db/read_memo.py`、`db.base.hold_for_transaction`、降低的 `BUDGET`、`tests/conftest.py` 的 Inbox 唤醒夹具、基准 `tests/unit/bench_kernel_turn.py` |

## 冲突和处理

预计会冲突的文件里，大多数自动合并干净（各分支改的是同一文件的不同位置）。真正的冲突只有四处：

| 合并 | 文件 | 处理 |
|---|---|---|
| 3 | `backend/agent/extensions.py` | 取并集：`Meter`、`ModelMeter` 放在 `TimingPort` 之后，`AnswerGate` 放在 `AnswerInterpreter` 之后，再接记忆的各个上下文接口；`KernelExtensions` 在 `settlement_participants` 之后加 `model_meter`、`answer_gates` 和 `set_model_meter`、`add_answer_gate`；文件末尾记忆的"每轮上下文"一节之后接计费的"模型计量和答复闸门"一节。`PROMPT_ORDER_PROJECT_BRIEF` 的注释用计费分支的新写法（简介现在在 `project/plugin.py`）。合并后与两边比对：相对计费分支只少了记忆改掉的两行（`typing` 的 import 行、一句过时的注释），相对记忆分支只多了计费的内容 |
| 3 | `docs/kernel-refactor/plugin-interfaces.md` | 两个新小节都保留：先记忆第二、三段，再模型计量和答复闸门 |
| 3 | `backend/tests/unit/kernel_import_baseline.txt` | 没有手工合并：取合并前的版本，再用 `scripts/kernel_import_baseline.py --write` 重新生成（198 → 192） |
| 4 | `backend/agent/loop.py`（`_Run.__slots__`） | 记忆把 `memory_prefetches` 换成了 `context_runs`，性能加了 `run_finished`；合并为 `"budget_context", "context_runs", "run_finished"`。全文件再没有 `memory_prefetches` |

自动合并但要看语义的地方，逐个核对过：

- `agent/inbox.py`（三个分支都改了）：清理删 `ClaimedBatch.claimed_next_turn`，记忆把结算里的 `record_completion_locked` 换成 `settle_participants_locked`、把 `recall_ahead.start` 换成 `claim_context`、`memory_success` 改名 `turn_completed`，性能给 `run_has_claimed_turn` 加可选的 `db`。三处互不重叠；全仓库（含测试、脚本）不再有 `memory_success`、`agent.recall_ahead` 的引用。
- `agent/loop.py`：计费删掉 `_build_system_prompt` 里的项目简介那段，记忆改了同一函数前面的 `PromptRequest`（`memory_isolated`、`include_user_memory`）。`ProjectBriefSection` 读的 `session_kind`、`user_id`、`project_id` 都还在 `PromptRequest` 上。
- `agent/compaction.py`、`session/agent_event_log.py`：清理删的 `COMPACTION_BUFFER`、`_project_loaded_events` 和记忆改的 `project_compaction_memory_view`、`strip_memory_text` 不在一处。
- `backend/AGENTS.md`："新行为放在哪里"表里计费的两行（模型计量、答复闸门）和记忆的三行（上下文提供者、隔离/临时输出/历史投影、事务参与者）都在；调用包装那行去掉了"metering"。
- `main.py`、`tests/conftest.py`、`tests/manual/agent_behavior_eval.py`：只有计费分支改了插件名单，自动合并。入口和测试的名单一模一样（`test_tool_pipeline.py`、`test_billing_plugin.py` 比对）：`tool.builtin`、`trajectory`、`memory.cleanup`、`memory`、`sandbox`、`assistant`、`tool.products`、`light.prompt`、`platform.tool_packs`、`video`、`billing`、`project`。评测脚本装其中不依赖轨迹和记忆功能的十个。
- `tests/unit/test_memory_plugin.py`、`question/question.py`（计费）、`question/runtime.py`（性能）、`session/session.py`（性能）、`agent/llm.py`（计费）：这一波每个文件只有一个分支改过，自动合并。

每次合并后都编译了内核和插件包，grep 了被删、被改名的名字，跑了 `make check-kernel` 和两边新加的测试（数字见下）。

## 合并后的跨文件改动

每项一个提交，每次都跑了 `make check-kernel`（25 项通过）。

| 项 | 提交 | 改了什么 | 说明 |
|---|---|---|---|
| a | `4f8d34ee` | `agent/llm.py` 的 `_stream_responses_api`：`_model_request` 移进 `try`；开关 `unified_model_channel_rules` 打开时，解析请求出错（凭据、能力表、输出上限）产出和 `_stream_litellm_direct` 相同的 `{"type": "error", "error": e}`，`stream_llm` 照常在这个事件上结算计量；关着时照旧抛出 | 开关按本次调用 `trace_ctx` 的工作区判断：`agent/model_responses.py` 加 `unified_channel_rules_for(trace_ctx)`，原来的 `unified_channel_rules(request)` 改为调它，行为不变。新测试在 `test_unified_model_channel_rules.py`：门面通道两态（关：抛出；开：一条 error 事件，与 LiteLLM 通道对同一个失败给出的事件逐字相同；两态都没有发请求、没有开捕获），经 `stream_llm` 两态（关：抛出；开：error 事件交给调用方；两态计量都恰好开一次、结算一次）。不改代码时开着的两个用例失败、关着的两个通过 |
| b | `3bb5b4d4` | 删掉 `session/session.py` 的 `workspace_identity_for`、`inject_cron_message_pair_once`（连同只有它抛的 `CronInjectionDeferred`）、`get_parts_for_message`，`question/question.py` 的 `QuestionReply` | 重新核对：`backend/`（含测试、脚本）、`container/`、`.openbox/`、`deploy/`、`k8s/`、前端里按整词查，字符串形式的替换目标也查了，只剩定义处；另一个 `QuestionReply` 是 `docs/API_INTERFACES.md` 里的 TypeScript 接口，不是调用方。删完没有留下不用的 import。`KernelExtensions.add_tool_finisher` 是插件的公开接口，按要求保留。`cleanup-round2.md` 的候选表标了"合并时已删" |

## 数字

**内核对上层的 import**（每次合并后都重新生成了基线，只降不升）：

| 时点 | 总数 | assistant | sandbox | tool | light | project | notifications | memory | billing | skill | assets | cron |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `main@23d2ae4a` | 226 | 133 | 24 | 9 | 8 | 8 | 7 | 26 | 5 | 4 | 1 | 1 |
| 合并 1（清理） | 226 | 同上 | | | | | | | | | | |
| 合并 2（记忆） | 198 | 131 | 24 | 9 | 8 | 8 | 7 | 0 | 5 | 4 | 1 | 1 |
| 合并 3（计费） | 192 | 131 | 24 | 9 | 8 | 7 | 7 | 0 | 0 | 4 | 1 | 1 |
| 合并 4（性能） | 192 | 同上 | | | | | | | | | | |
| 最终（a、b 不变） | 192 | 131 | 24 | 9 | 8 | 7 | 7 | 0 | 0 | 4 | 1 | 1 |

按层：`main` 是 exec+ext 36、memory 26、platform-services 22、products 142；最终是 exec+ext 36、memory 0、platform-services 16、products 140，全部跨包，`tool/` 内部 0。和各分支自己记的一致：记忆 −28（memory 26、assistant 2），计费 −6（billing 5、project 1）。

**行数**：

| 文件 | `main@23d2ae4a` | 现在 |
|---|---|---|
| `agent/loop.py` | 3,538 | 3,464 |
| `agent/llm.py` | 973 | 986 |
| `agent/extensions.py` | 859 | 1,296 |
| `agent/inbox.py` | 2,407 | 2,408 |
| `session/session.py` | 2,472 | 2,255（改动 b 删了 295 行） |
| `session/agent_event_log.py` | 3,381 | 3,398 |
| `question/question.py` | 562 | 558 |

和 `main@23d2ae4a` 比，生产代码（`backend/` 不含 `tests/`）44 个文件，加 1,932 行、删 1,812 行；测试 31 个文件，加 2,283 行、删 232 行。

**每轮的 SQL 和提交**（`test_kernel_turn_sql_budget.py`，预热两轮后的第 3 轮；`BUDGET` 用性能分支降过的数）：

| 场景 | `main@23d2ae4a` | 性能分支 | 合并 1–3 后 | 合并 4 后 / 最终 |
|---|---|---|---|---|
| 现状，纯文本一轮 | 236 / 66 | 216 / 54 | 236 / 66 | 216 / 54 |
| 现状，带一次工具调用 | 374 / 109 | 341 / 93 | 374 / 109 | 341 / 93 |
| 生产配置，纯文本一轮 | 275 / 74 | 255 / 62 | 275 / 74 | 255 / 62 |
| 生产配置，带一次工具调用 | 414 / 118 | 381 / 102 | 414 / 118 | 381 / 102 |

合并 1–3 的三个分支都说自己的条数不变；在合并 3（`c19bd039`）的导出上用 `-s` 量过，四个场景正好是主干的数。合并 4 之后用 `-s` 重新量，四个场景都正好等于性能分支降过的 `BUDGET`，两处改动之后再量一次也一样。没有哪次合并加了或减了语句，所以 `BUDGET` 用性能分支的数，没有改。

**`make check-kernel`**：每次合并、每个改动之后都是 25 项通过（依赖方向、SQL 门槛、回放逐字节相同）。

**基准**（`tests/unit/bench_kernel_turn.py`）：

跑法照 `performance-round2.md`：每次 100 轮，`main@23d2ae4a` 的导出（放进本分支的 `bench_kernel_turn.py` 和 `test_kernel_turn_sql_budget.py`，两个都只是测试文件）和本分支 `3bb5b4d4` 的导出交替各跑 5 次，每次取中位数，再取 5 次的中位数，括号里是 5 次的范围。这时机器上没有别的测试在跑（批量和 PostgreSQL 都已跑完，负载约 2）；每次 63–66 秒。

| 场景 | 模型调用前，第 1–5 轮 | 第 91–100 轮 | 整轮，第 1–5 轮 | 第 91–100 轮 |
|---|---|---|---|---|
| 现状，纯文本 | 35.8（34.9–36.2）→ 34.2（33.3–34.4） | 70.8（70.0–72.4）→ 68.6（68.4–69.7） | 70.2（69.1–72.0）→ 65.1（64.6–66.2） | 118.7（117.6–122.4）→ 113.7（112.8–114.2） |
| 现状，带一次工具 | 35.8（35.4–36.0）→ 34.0（33.7–34.3） | 95.5（93.9–96.2）→ 93.3（92.4–93.5） | 113.7（111.0–116.3）→ 103.2（102.8–103.4） | 252.2（249.9–254.1）→ 244.9（243.6–246.2） |
| 生产配置，纯文本 | 43.1（42.1–45.2）→ 41.8（40.6–42.7） | 79.4（79.0–79.7）→ 77.1（76.9–77.6） | 85.2（84.0–87.8）→ 79.9（79.4–81.5） | 134.4（133.7–135.8）→ 128.8（128.6–129.7） |
| 生产配置，带一次工具 | 44.0（43.4–45.6）→ 42.1（41.6–42.4） | 103.5（102.9–103.7）→ 101.8（101.5–103.6） | 131.1（127.9–137.7）→ 120.4（118.1–123.9） | 267.3（266.0–271.7）→ 261.8（258.6–262.9） |

单位毫秒。整轮在前 5 轮快 6–9%，第 91–100 轮快 2–4%；模型调用前快 2–5%。和性能分支自己量的（整轮前 5 轮快 5–9%、后 10 轮快 3–5%，模型调用前快 3–7%）一致，另外三个分支没有把它拉回去。基准每轮记下的条数和门槛一致（主干 236/66、374/109、275/74、414/118，本分支 216/54、341/93、255/62、381/102）。

## 测试

环境和 `test-baseline-a9da02c8.md` 一样：主检出的 `.venv`，import 解析到本 worktree（`agent.__file__` 核对过），`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、Docker、Redis。

**内核相关的那一批**：`baseline-tools/` 的选法选出 394 个依赖内核的文件（unit 388、integration 5、replay 1，含四个分支新加的 9 个），再加上 import 了 `main`、`memory`、`billing`、`project` 但不 import 内核的 69 个文件，以及性能分支加跑的 `test_onboarding_preferences`、`test_assistant_appearance`，共 465 个。一个文件一个 pytest 进程，每个 600 秒上限，四批并行，实际 12 分钟（06:36–06:48，各文件耗时合计 2,667 秒）。

| | 文件 | 用例 | 通过 | 失败 | 出错 | 跳过 | 超时 |
|---|---|---|---|---|---|---|---|
| 原有的、依赖内核的 | 384 | 5,528 | 5,489 | 0 | 0 | 39 | 0 |
| 四个分支新加的 9 个，加上分支说明另点名的 3 个（`test_filter_compacted`、上面两个） | 12 | 127 | 127 | 0 | 0 | 0 | 0 |
| 另加的（`main`、`memory`、`billing`、`project`） | 69 | 996 | 912 | 0 | 0 | 84 | 0 |
| 合计 | 465 | 6,651 | 6,528 | 0 | 0 | 123 | 0 |

没有失败、没有超时，所以没有要单独重跑、也没有要拿到 `main@23d2ae4a` 的导出上对照的文件。跳过的 123 个全要 PostgreSQL（97 个是用 `test_memory_authority_v2` 的 `authority_scope` 夹具的 13 个文件的 postgres 参数，7 个是两个计费 PG 文件，其余是助理的并发测试、记忆的行锁测试、轨迹的 PG 管道），下面单独跑了。已知不稳定的 `test_browser_action.py::test_whole_sequence_deadline_stops_work_before_lease_expiration` 这次通过（26/26）。

- **新加的测试文件**（9 个，都在上面那批里，全部通过）：`test_billing_plugin` 23、`test_db_held_rows` 2、`test_db_read_memo` 5、`test_memory_settlement_participant` 7、`test_memory_turn_context` 15、`test_run_finish_once` 2、`test_step_read_memo` 1、`test_tool_output_overflow` 13、`test_unified_model_channel_rules` 36（分支的 32 个加改动 a 的 4 个）。另点名的 `test_filter_compacted` 12、`test_onboarding_preferences` 4、`test_assistant_appearance` 7 也通过。
- **import `main` 的测试**（17 个，都在上面那批里）：集成的 `test_auth_api` 11、`test_mobile_push_api` 15、`test_voice_ws` 24、`test_ws` 5，以及 unit 里 13 个（`test_admin_fleet_api`、`test_billing_plugin`、`test_desktop_activation`、`test_environment_endpoint`、`test_main_trajectory_lifecycle`、`test_memory_plugin`、`test_memory_turn_context`、`test_project_brief`、`test_prompt_structure`、`test_question_continuations`、`test_removed_skill_runtime`、`test_tool_pipeline`、`test_workspace_admin_api`），全部通过。
- **原有失败** `test_assistant_intro.py::test_choosing_the_default_is_a_decision_and_a_profile_from_before_keeps_its_choices`：这个文件不在选法里，单独跑了，本分支和 `main@23d2ae4a` 的导出上都是 16 通过、1 失败，同一个用例。

**要 PostgreSQL 的测试**（前面几波和四个分支都没跑过）：本机的 PostgreSQL 18.6 用当前系统用户、本地连接不要密码。测试读的环境变量是按 `skipif`、`pytest.skip` 和 `*_DATABASE_URL` / `*_POSTGRES_URL` grep 出来的；这一波只跑和内核、记忆、计费、轨迹管道有关的七组，每组给本分支和 `main@23d2ae4a` 的导出各建一个新库（共 14 个，名字都以 `_wave2_main` / `_wave2_branch` 结尾，满足各夹具要求的前缀），跑完只删了这些库，原有的库没有碰（本机原来只有 `postgres` 和两个模板库）。`test_memory_pipeline` 在 PostgreSQL 上不自己建表，事先用各自那棵代码树的 `Base.metadata.create_all` 建好；轨迹管道的用例自己建、删 `<库名>_pipeline`。一个文件一个进程，900 秒上限，和上面同样的环境变量。

| 组（环境变量） | 文件 | `main@23d2ae4a` | 本分支 |
|---|---|---|---|
| 持久化问题（`OBX_QUESTION_TEST_DATABASE_URL`）：`test_durable_questions` 和 import 它夹具的文件（SQL 门槛、回放、基准强制用 SQLite，不算） | 主干 32 / 本分支 36（多 4 个新文件） | 402 个，399 通过，3 跳过 | 共有的 32 个文件：402 个，399 通过，3 跳过，另有 1 个 teardown 出错（见下）；新文件 4 个 28 个全过 |
| 助理的并发测试（`ASSISTANT_TEST_DATABASE_URL`）：用 `assistant_database` 夹具、带"要 PostgreSQL"判断的文件 | 14 | 257 个，256 通过，1 跳过 | 同左 |
| 计费（`BILLING_TEST_POSTGRES_URL`）：`test_billing_postgres`、`test_admin_billing_postgres` | 2 | 7 个全过 | 同左 |
| 记忆授权（`MEMORY_TEST_POSTGRES_URL`）：`test_memory_authority_v2` 和用它 `authority_scope` 夹具的 12 个文件 | 13 | 244 个，243 通过，1 跳过 | 同左 |
| 记忆 wiki（`MEMORY_WIKI_TEST_DATABASE_URL`）：`test_memory_wiki`、`test_wiki_platform_migrations` | 2 | 32 个全过 | 同左 |
| 记忆管道（`MEMORY_PIPELINE_TEST_DATABASE_URL`）：`test_memory_pipeline` | 1 | 31 个全过 | 同左 |
| 轨迹管道（`TRAJECTORY_TRACE_TEST_DATABASE_URL`，加上问题库）：`test_trajectory_pipeline_e2e` | 1 | 5 个，4 通过，1 跳过 | 同左 |

还跳过的都不是缺库：`sqlite` 参数下的"要 PostgreSQL"用例（轨迹管道），`test_assistant_events` 里要一个全新库的那一个，`test_assistant_authority_queries` 在记忆授权那组里没有助理的库。逐文件比对，两边共有文件的用例集合相同。

唯一的出错：本分支那次全量里 `test_durable_questions.py::test_complete_loop_releases_wait_and_new_worker_continues_with_answer` 用例本身通过，teardown 时 `DROP SCHEMA ... CASCADE` 和另一个连接上还没结束的行锁读取互相等待，PostgreSQL 报死锁。单独重跑这一个用例各 8 次：本分支 3 次出同样的错，`main@23d2ae4a` 的导出 4 次出同样的错（主干那次全量碰巧没出）。所以是原有的、和这一波无关的不稳定：测试结束时还有后台任务在读这个 schema，夹具就去删它。没有修（不在这一波的范围里）。没有查是哪个任务；一个线索是性能分支加的 `settle_inbox_wakes` 是自动夹具，比 `state` 先建，所以 teardown 晚于 `state` 删 schema，等不到它前面。

没跑的要 PostgreSQL 的组：推送（`PUSH_TEST_DATABASE_URL`）、轨迹存储和 worker（`test_trace_*_pg`、`test_worker_*_pg`）、视频（`VIDEO_TEST_POSTGRES_URL`、`OPENBOX_SHOT_REVIEW_TEST_DATABASE_URL`）、管理端 Skill 和主干对等的两个运行脚本（`ADMIN_TEST_DATABASE_URL`、`PARITY_TEST_DATABASE_URL`）。它们测的代码这一波没有改；`db/` 里只多了 `hold_for_transaction`（只有 `question/runtime.execution_locked` 用）、`db/read_memo.py`（只有循环准备请求时用）和偏好仓库的备忘读取。

**行为评测的假模型跑法**：`OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`，开关全关，同一条命令在本分支和 `main@23d2ae4a` 的导出上各跑一次。

| | 本分支 | `main@23d2ae4a` | 第一波记的 |
|---|---|---|---|
| 次数 / 完成 | 24 次，20/20 完成，4 个等人工 | 同左 | 同左 |
| 每次步数 | 2.92 | 2.92 | 2.92 |
| 每次 token | 20,314 | 20,314 | 20,314 |

逐次比对：24 次的完成判定、指标（步数、各类 token、工具调用数、`capability_search`、Skill 加载等）、工具序列、最终回复、卡片、结束原因全部相同；工具轨迹里只有 ULID（任务、命令、项目、消息、定时任务的 id）不同。四个分支都没有有意改评测结果的改动：计费插件在评测里注册（`BILLING_MODE=shadow`），所以计量和以前一样。

## 没做的

- 四个分支各自"留给以后"的事项都没动，只做了要求的两处改动（a、b），并在 `cleanup-round2.md`、`model-adapter.md` 里标了"合并时已改 / 已删"。
- 真实模型评测：本地没有模型密钥，也不在这一波的范围里。
- 两个新开关（`tool_output_overflow_in_sandbox`、`unified_model_channel_rules`）只在单元测试里打开过，评测是全关跑的。
- 要 PostgreSQL 的测试里没跑推送、轨迹存储和 worker、视频、管理端 Skill、主干对等这几组（见上）；`test_durable_questions` 那个 teardown 死锁是原有问题，没修。
