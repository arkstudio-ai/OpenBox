# 计费搬出内核（第二轮第二波，2026-11-29）

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 10 节"之后按需做"里的"计费计量搬出内核：用调用包装和准入守卫"、第 13 节、第 16 节"由插件拿走的"里的计费计量和项目简介；`docs/CREDIT_BILLING.md`（统一计量、取消时已收到 usage 仍结算、未返回 usage 标 `unreported`）；`docs/kernel-refactor/model-adapter.md`（用量归一化和 Task 挂起检查经 `ChannelDeps` 传入适配器）。

分支 `worktree-agent-a5821df82ef9f8be3`，从 `main@23d2ae4a` 开出。没有推送，没有部署，没有改数据库结构，没有新增 `agent_tuning` 开关（这一组改动不打算改变任何行为）。

## 结果

内核对 `billing` 的 import 从 5 条降到 0；顺带把 `agent/loop.py` 对 `project.brief` 的 1 条也去掉了。内核对上层的 import 从 226 条降到 220 条。

| 包 | `main@23d2ae4a` | 现在 | 去掉的 |
|---|---|---|---|
| `billing` | 5 | 0 | `agent/llm.py` → `billing.pricing`、`billing.service` 各 1；`agent/context_budget.py` → `billing.pricing` 1；`question/question.py` → `billing.plan_quote` 2 |
| `project` | 8 | 7 | `agent/loop.py` → `project.brief` 1 |
| `notifications` | 7 | 7 | 没动，见"没做的" |
| `cron`、`assets` | 1、1 | 1、1 | 没动，见"没做的" |
| 合计 | 226 | 220 | |

`make check-kernel` 每个提交后都是 25 项通过：依赖方向、SQL 门槛（`BUDGET` 没动，SQL 门槛的场景把 `stream_llm` 换成了脚本，不经过计费）、回放逐字节相同。回放的录制里有每一步的积分，不注册计费插件时 18 个回放用例里 13 个失败，注册后全部相同，所以回放本身也证明了 shadow 模式下计费结果不变。

## 四个提交

| 提交 | 内容 |
|---|---|
| 把用量归一化移进内核 | `normalize_usage` 原样搬到 `agent/usage.py`（只用标准库），`billing.pricing` 用同一个名字再导出。每次模型调用都要算用量，不管有没有计费，所以它属于核心（第 16 节"token 计量"留在核心）。适配器经 `ChannelDeps` 拿到它的方式不变 |
| 模型调用经计费插件计量 | `agent/extensions.py` 加 `ModelMeter`、`Meter` 和一个 `model_meter` 槽位；`agent.llm._start_meter` 在原位置、用原参数问已注册的计量；`stage_summary_threshold` 的价格台阶也问它。`billing/plugin.py` 的 `CreditMeter` 转给 `UsageMeter.start` 和 `billing.pricing.long_context_cutoff` |
| 方案确认经答复闸门 | `agent/extensions.py` 加 `AnswerGate` 和 `answer_gates`；`question._resolve` 和 `resolve_locked` 在原位置调 `check_answer_gates`、`accept_answer_locked`。`PlanConfirmationGate` 转给 `billing.plan_quote.gate_answer`、`mark_confirmed` |
| 项目简介改成提示词段落 | `project/plugin.py` 的 `ProjectBriefSection`，`order = PROMPT_ORDER_PROJECT_BRIEF`（500）。`_build_system_prompt` 删掉中间那段，两次 `render_prompt_sections` 原样保留 |

## 注册

入口 `main._build_kernel_extensions` 和 `tests/conftest.py` 一模一样（`test_tool_pipeline.py` 比对插件名单，`test_billing_plugin.py` 另外比对计量和闸门）：

`tool.builtin`、`trajectory`、`memory.cleanup`、`memory`、`sandbox`、`assistant`、`tool.products`、`light.prompt`、`platform.tool_packs`、`video`、**`billing`**、**`project`**

评测脚本的 `eval_extensions()`：`tool.builtin`、`memory.cleanup`、`sandbox`、`assistant`、`tool.products`、`light.prompt`、`platform.tool_packs`、`video`、**`billing`**、**`project`**。评测在 `run_suite` 里把 `BILLING_MODE` 设成 `shadow`，以前内核自己调计费，所以一直在 shadow 下计量；现在要注册插件才能保持。

两个新插件排在最后。`BillingPlugin` 只注册一个计量和一个答复闸门，不加工具阶段、提示词段落和工具，别的东西的顺序都不受影响。`ProjectPlugin` 只注册一个段落，它的位置由 `order` 决定，和注册顺序无关（测试里两种注册顺序结果相同）。

`BILLING_MODE`（`off`、`shadow`、`enforce`）仍由 `billing.service` 每次调用时读取，所以插件在三种模式下都注册。生产的"live"就是 `enforce`。

## 接口和顺序

接口签名、调用时机和失败策略写在 `plugin-interfaces.md` 末尾一节。下面是钉住的调用顺序（`tests/unit/test_billing_plugin.py`），和改动前完全一样：

**`stream_llm`**：

1. `question.runtime.assert_current("request")`：被撤销的运行不发请求、不开表；
2. `assistant.scheduling.require_runnable`：Task 挂起检查，挂起的任务不开表；
3. `ModelMeter.start`（即 `UsageMeter.start`）：准入和开表是一步，同一个事务里锁余额行、发放周期额度、`enforce` 下余额不足或模型没定价就拒绝、写 `pending` 的用量行；
4. `bind_model_billing(ctx, meter)`：不计量时 `meter` 是 None，照样调用（轨迹插件靠它清掉上一次请求的状态）；
5. 适配器里 `begin_model_call`，然后再做一次 Task 挂起检查，然后才发给供应商；
6. 用量事件只并入、不交付；
7. finish 或 error 事件交付之前：`Meter.finish(usage)` 结算，`capture_billing` 记录，finish 事件的 `usage` 带上 `cost` 和 `credits`；
8. 消费者提前关流：`finally` 里先关内层流，再用已观察到的用量结算一次，结算放在 `asyncio.shield` 里，关流的任务被取消时也等结算做完再把取消抛出去。

**`metered_completion`**：1–4 同上，然后 `begin_model_call`、Task 挂起检查、供应商调用、记录用量，`finally` 里受保护地结算一次；供应商抛错时用量是 None，记成 `unreported`。

**答复**：`question._resolve` 收到答案时先过答复闸门（`gate_answer`：`enforce` 下余额不够整个方案就拒绝；任何模式下超过 `max_credits` 就拒绝），再交给 `assistant.requests.maybe_reply`；拒绝答复（`answers is None`）不过闸门。`resolve_locked` 接受答案时在锁住会话的事务里调 `accepted_locked`（`mark_confirmed`：确认了方案的选项才写 `confirmed_at`）。

## 各种计费模式下的行为（都有测试）

| 情况 | 准入 | 用量行 | 余额 | finish 事件 |
|---|---|---|---|---|
| `enforce`，有余额 | 通过 | `charged`，记一条账 | 扣掉积分 | 带 `cost`、`credits` |
| `enforce`，余额为 0 | 抛 `BillingError("INSUFFICIENT_CREDITS")`，供应商没被调用 | 没有 | 不变 | 没有事件 |
| `shadow` | 通过 | `shadow`，不记账 | 不变 | 带 `cost`、`credits` |
| `off` | `UsageMeter.start` 被调用并返回 None | 没有 | 不变 | 不带 `cost`、`credits` |
| 不注册插件（任何模式） | 谁也不问 | 没有 | 不变 | 和 `off` 逐个事件相同 |

方案确认：`enforce` 下余额不足被拒、充值后通过并写 `confirmed_at`；`shadow`、`off` 下通过并写；只是要求修改的答复不写；不注册插件时既不拦也不写。

## 为什么这样设计

- **准入和开表不拆开。** 计划里写的是"调用包装和准入守卫"。读代码后发现准入（余额检查）和开表（写 `pending` 行）在 `UsageMeter.start` 的同一个事务里、持着余额行锁；拆成一个准入守卫加一个计量，会多一次事务，两步之间还会有并发窗口。所以只有一个 `ModelMeter`，它的 `start` 同时是准入。
- **不用调用包装（`CallWrapper`）。** 调用包装这一轮只允许一个，被轨迹占着（`plugin-interfaces.md` 原来就写着"计费计量以后作为第二个时再定扇出顺序"）；而且轨迹的 `capture_billing`、`bind_model_billing` 本来就是在观察计费结果，计费如果也做成包装，两者的先后要重新定义。内核保留的只是通用的"一次调用开一张表、恰好结算一次、取消时受保护"，计价、扣费、余额全部在插件里。
- **用量归一化留在内核。** 不注册计费时 token 统计、上下文预算也要用它。
- **答复闸门在事务里的那一半很窄。** `backend/AGENTS.md` 说凡是要在内核事务里跑的都要先评审。`accepted_locked` 不拿 `db`，只能改传进来的会话行，不做 I/O，和原来 `mark_confirmed` 做的事一样；更一般的"事务参与者"接口仍按 `assistant-probe.md` 留给助理那一波。
- **项目简介用现成的提示词段落接口。** 文字、位置、条件（普通会话、有用户和项目）、失败时的处理（`agent.loop` 日志上的一行 debug，没有简介）都不变。

## 测试

环境同 `test-baseline-a9da02c8.md`：主检出的 `.venv`，import 解析到 worktree，`TRAJECTORY_RECORDING_ENABLED=false`、`LITELLM_MODE=PRODUCTION`、`LITELLM_LOCAL_MODEL_COST_MAP=True`，没有私有配置、PostgreSQL、Redis。

- **新测试** `tests/unit/test_billing_plugin.py`（23 个）：注册（入口、测试、评测三处一致）、槽位唯一、价格台阶、归一化归属；`stream_llm` 和 `metered_completion` 在 `enforce`、`shadow`、`off`、不注册插件下的完整调用顺序和账目，余额为 0 时的拒绝，挂起任务不开表，关流被取消时受保护的结算，供应商出错记 `unreported`；方案闸门的顺序和三种模式。`tests/unit/test_project_brief.py` 加 2 个：简介在 499 和 500 以上的段落之间、和注册顺序无关、失败时只少简介；三处都注册了段落。
- **对照 `main@23d2ae4a`**：把这两个测试文件放进主干的导出（加什么都不注册的同名插件），计费文件里钉顺序和行为的 16 个用例、简介位置的那 1 个在主干上同样通过；没通过的 8 个都是测"有没有注册""不注册时不计量""归一化在哪"的，主干上本来就没有这些。
- **改了的测试**：`test_model_adapter_wire.py` 的三个 facade 用例给注册表加上计量（录制没有重录，逐字相同）；`test_memory_plugin.py` 的完整插件名单加 `billing`、`project`。
- **依赖内核的那一批，加上引用计费、项目简介、评测脚本的测试**：见下面"批量回归"。
- **评测的假模型跑法** `OPENBOX_CONFIG_DISCOVERY=off python -m tests.manual.agent_behavior_eval --fake-model --repeats 1`：24 次，20/20 完成，4 个等人工，每次 2.92 步，20,314 token，和 `round2-wave1.md` 记的主干结果相同。

**批量回归**（在最后一个代码提交 `20b5429d` 上）：`baseline-tools/` 的选法选出 387 个依赖内核的文件（unit 381、integration 5、replay 1），再加上 20 个引用了 `billing`、项目简介或评测脚本但不 import 内核的文件，共 407 个；一个文件一个 pytest 进程，600 秒上限，三批并行。

| | 文件 | 用例 | 通过 | 失败 | 跳过 |
|---|---|---|---|---|---|
| 依赖内核的 | 387 | 5,565 | 5,525 | 1 | 39 |
| 另加的 20 个 | 20 | 394 | 392 | 0 | 2 |
| 合计 | 407 | 5,959 | 5,917 | 1 | 41 |

没有超时。跳过的都要 PostgreSQL。唯一的失败是 `round2-wave1.md` 里记过的不稳定用例 `test_browser_action.py::test_whole_sequence_deadline_stops_work_before_lease_expiration`（0.05 秒的超时，机器上同时有别的代理在跑批量测试）：单独重跑时本分支 6 次里失败 2 次、主干导出 6 次全过；随后在两边交替各跑 10 次，都是 10/10 通过。它走的工具路径上没有这组改动注册的任何东西（计费插件不加工具阶段）。

## 没做的，和原因

| 事项 | 原因 |
|---|---|
| `agent/llm.py` 对 `assistant.scheduling` 的 1 条（发请求前的 Task 挂起检查） | 助理的东西，归另一波；顺序已经被这里的测试钉住 |
| `notifications` 的 7 条 | 5 条在 `question/`（另一个代理的范围）；`question.py`、`runtime.py` 里的 `cancel_event(db, …)` 在调用方事务里，属于 `AGENTS.md` 说要先评审的那一类；只搬 `permission/permission.py` 的 2 条会造出一个只用了一半的通知接口 |
| `project.workspace` 的 7 条 | 工作目录和项目路径是执行空间的基础，内核每一轮都要用；`session/session.py` 的 4 条在性能那一组的范围里。要先定一个路径解析的接口 |
| `cron.injector` 的 1 条（回合结束前把定时结果并进会话） | 没有现成接口；第 16 节给的方向是改成走输入队列，而不是给结束阶段加一个钩子 |
| `assets.service` 的 1 条 | 在 Inbox 认领的事务里带行锁查附件，属于内核事务里的那一类 |
| 工具侧的计费（出图、视频等媒体计费） | 本来就不在内核里，在各个工具和 `billing.media` 里；内核只有 `metered_completion` 给工具用，已经走计量接口 |

## 共享文件里的改动

| 文件 | 改了什么 |
|---|---|
| `agent/extensions.py` | 新增 `Meter`、`ModelMeter`（在 `TimingPort` 之后）、`AnswerGate`（在 `AnswerInterpreter` 之后）；`KernelExtensions` 加 `model_meter`、`answer_gates` 两个字段和 `set_model_meter`、`add_answer_gate`；文件末尾 `card_kinds()` 之后加一节四个函数；`PROMPT_ORDER_PROJECT_BRIEF` 的注释改了一句 |
| `agent/llm.py` | 三行 import、`_normalize_usage`、`_start_meter`、模块说明 |
| `agent/loop.py` | `_build_system_prompt` 删掉项目简介那段，改注释 |
| `question/question.py` | 两处懒加载换成 `agent.extensions` 的函数 |
| `main.py`、`tests/conftest.py`、`tests/manual/agent_behavior_eval.py` | 插件名单末尾加 `BillingPlugin()`、`ProjectPlugin()`，各加一行 import 和注释 |
| `tests/unit/test_memory_plugin.py` | 完整插件名单 |
| `tests/unit/test_model_adapter_wire.py` | facade 用例的注册表 |
| `backend/AGENTS.md` | "新行为放在哪里"表里加两行（模型计量、答复闸门），调用包装那行去掉"metering" |
| `docs/kernel-refactor/plugin-interfaces.md` | 末尾加一节 |
