# Agent 内核重构计划 2 · 模块边界与目录迁移

- 状态：实施中（2026-11-30，批次 1、2 已在 v2 完成。批次 3 的子包方向和公共模块归属待评审。）
- 负责模块：Agent 内核、工具运行时、Light、Assistant、Skill、视频
- 基于：`v2@97a8637b`，2026-11-30。同日在 `v2@bc3679a3` 复核，文中数字一致。后续范围、批次和验收在本页更新。[计划 1 与 DSH 对照记录](../KERNEL_DSH_COMPARISON_20261128.md) · [现行内核架构](../architecture.md)

## 现状与问题

### 计划 1 已交付什么

| 已有基础 | 证据与本轮起点 |
|---|---|
| 内核护栏、主循环分步、模型通道适配、工具执行流水线 | 计划 1 第 26、27 节记录实现，第 29 节记录第二次审查后的修复与评测。沿用现有回合和单步入口、适配器、导入检查、单轮 SQL 预算和回放样本。[原执行记录](../KERNEL_DSH_COMPARISON_20261128.md) · [工具流水线](../kernel-refactor/tool-pipeline.md) |
| 生产插件显式装配，轨迹、记忆、计费及部分助理逻辑已迁出 | 继续使用单一生产注册表及启动校验。记忆已有按权限投影的提供者，助理已有会话类型策略和运行参与者。[生产装配](../../backend/kernel_plugins.py) · [插件契约](../kernel-refactor/plugin-interfaces.md) · [记忆契约](../kernel-refactor/memory-stage2-3.md) |
| 原任务续跑绑定已完成 | `97a8637b` 移除主循环、重启恢复和附件交付对 `resume_binding_locked` 的三处导入。该提交记录 154 项定向测试、25 项内核检查通过，范围限于本地 v2。[续跑绑定验收](run-continuation-binding.md) |
| 文档归类和模板已就位 | `e3e7e844` 整理了设计、ADR、现行契约及历史入口。计划 1 留在原路径供源码及历史章节引用，其执行清单由本稿接续。[文档规范](../../AGENTS.md) |

计划 1 的主要代码工作已落在 v2。旧记录中的开关放量、桌面组件分发和发布决策保留其原日期与适用环境；需恢复跟踪时先复核现状。第 28 节的发现须与第 29 节的修复对读。[历史验收](../history.md) · [部署手册](../DEPLOY.md)

### 立项时的代码基线（实施前）

- **压缩反向调用编排层。** `processor → context_pressure → compaction → processor` 形成循环。压缩还在两个入口（`create_compaction`、`process_compaction`）向 `loop` 借用私有消息投影函数，[候选估算](../../backend/agent/compaction_select.py)也借用同一个函数。摘要通过 `budget.lease.session_id` 判断归属，而公开的 `TurnBudget` 没有声明 `lease`。此前用只实现协议的预算对象走摘要入口，复现了 `AttributeError`。内核读取 `budget.lease` 共 4 处：摘要流 1 处，主循环核对报告候选身份和准入回执 3 处。[压缩](../../backend/agent/compaction.py) · [预算协议](../../backend/agent/extensions.py)
- **接口可替换，真实工具仍有旁路。** 此前给 `ctx.files` 和 `ctx.sandbox` 设置不同实现，真实 `glob` 调用了后者。现有 `ToolRuntime` 已保存本步工具绑定，进入单步处理后又拆成多组参数。需要从真实文件工具、直接工具调用和 `batch` 三条路径检验。生产代码直接调用沙箱客户端的文件和进程方法共 44 处，其中 `tool/` 内 41 处，分布在 14 个文件。经 `ctx.files`、`ctx.processes` 取用的只有[输出截断](../../backend/tool/truncation.py)，生产装配也没有注册执行空间。[glob](../../backend/tool/glob_tool.py) · [执行空间](../../backend/agent/execution_space.py) · [本步绑定](../../backend/agent/tool_runtime.py)
- **状态与产品规则跨越多个阶段。** 基线中 `_Run` 有 148 个槽位，由 50 个阶段函数共用；`_Step` 有 50 个，由 35 个函数共用。`process_step` 接收 25 个参数，其中 6 个描述同一步的工具绑定。Light 的按钮动作、工具范围、提示和回执结束条件分布在主循环的 4 个阶段。Assistant 的业务写入分布在 Inbox、附件和恢复服务中，各自依赖不同的锁和提交时点。[回合](../../backend/agent/loop.py) · [单步](../../backend/agent/processor.py) · [Inbox](../../backend/agent/inbox.py)
- **目录尚未表达依赖方向。** `agent/extensions.py` 的 2,906 行同时承担协议、校验、注册与分发。`tool/` 顶层有 68 个 Python 文件，导入检查靠 12 个文件名识别框架。立项时有 **88 处**内核到上层的导入，执行与扩展 36、平台服务 9、产品 43（其中 Assistant 36）、记忆和接口层各 0，其中 86 处写在函数内部。内核 119 个模块之间有 796 处函数内导入和 450 处顶层导入。计入函数内导入后，68 个模块处在同一个循环依赖组；只看顶层导入则无环。上面的压缩循环是其中一条路径。插件注册表有 35 类挂载点，其中 21 类只有一个注册方；登记的接口合计 154 个方法。直接查询产品数据表的耦合需要另查，已知的起点是[暴露信号](../../backend/agent/exposure_signals.py)直接查询视频任务、制作和审批表。[导入基线](../../backend/tests/unit/kernel_import_baseline.txt) · [扫描规则](../../backend/tests/unit/test_kernel_import_direction.py)
- **开关让同一段代码保留两条路径，回放只覆盖一条。** 17 个 `agent_tuning` 开关的名字在 28 个非测试文件中出现 86 次，不计[定义处](../../backend/core/config.py)。它们集中在技能工具、系统提示、工具暴露、主循环和压缩，多数是批次 1、4、5、7 要改的文件。提交的回放基线关闭全部开关。[回放用例](../../backend/tests/replay/test_replay.py)支持用 `OPENBOX_REPLAY_TUNING` 按开关录制，约定录完即弃。结构改动若只影响开关打开的路径，现有回放发现不了。
- **测试按模块路径打桩。** 待迁模块在测试中约有 590 处打桩目标：模型相关模块 172 处（`agent.llm` 占 163 处，涉及 50 个测试文件），上下文 21 处，步内工具 45 处，`tool/` 354 处（74 个测试文件）。同一批模块另有约 1,370 处测试导入和 930 处非测试导入。

以上度量是 2026-11-30 在 `v2@bc3679a3` 做的静态扫描。导入按语法树统计，区分顶层、函数内和 `TYPE_CHECKING`。打桩目标指 `monkeypatch.setattr`、`delattr`、`setitem`、`patch`、`patch.object` 首个参数解析到的模块。模块归入哪个目标目录，按下文的目录说明推定，以迁移时的实际落点为准。

## 目标与范围

1. 同一份历史投影供聊天和摘要使用。换入一个只实现公开协议的预算、文件系统或进程执行器，对应的真实调用会走该实现。
2. 每一步的可发现目录、模型看到的工具、可执行工具及供应商名称映射都从同一个步内绑定取得。模型派发前按同一段已持久化历史校验请求。
3. 修改 Light 制作完成规则、Skill 目录内容或 Assistant 结果交付时，业务实现能在所属包内完成。内核继续掌握权限裁决、租约代次、输入认领、提交与副作用的先后顺序。
4. 兼容已有 Python 入口、模型看到的工具 ID 和 schema、旧会话事件及未完成任务。本轮范围为 v2 后端结构整理。部署、开关放量及存储引擎迁移各有独立决策，本稿不推进的事项列在[交付与文档去向](#交付与文档去向)。
5. 每批结束时有可核对的数字。上层导入达到[该批预期](#各批预期的上层导入)，`_Run`、`_Step` 的槽位数和插件接口方法数不增加。

## 方案与取舍

### 目标目录及职责

每次迁移都随一个真实调用方落地。第一批只需建立 `agent/model/` 和 `agent/context/`。

```text
backend/
  kernel_plugins.py        生产装配入口，选择插件并核验必需能力
  agent/
    loop.py                回合编排，保留 run_loop 入口
    processor.py           单步编排，保留 process_step 入口
    model/                 模型请求、通道适配、可取消的流读取、重试
    context/               历史投影、上下文压力、压缩、token 计量
    tools/                 本步工具选择、暴露预算、名称绑定、调度
    extensions/            公开协议、单一注册表、按能力分组的分发函数
  tool/
    framework/             ToolInfo、ToolContext、define_tool、通用执行规则
    builtin/               read、glob、grep 等通用工具
    platform_loader/       平台工具发现、版本切换、旧版本退出
  light/                   制作流程、工具、提示词和回执解释
  assistant/               Task、审批、预算、结果交付和恢复
  video/                   视频工具及供应商实现
  session/  question/  permission/  command/  snapshot/   延续现有领域边界
```

`agent/tools/` 决定某一步给模型哪些工具及本步允许调用哪些 ID。`tool/framework/` 负责选定工具的参数、授权、执行和结果。Skill、MCP 及产品包提供候选定义。后台平台工具允许换代，旧版本要等在途调用结束才退出。生产内核插件则在进程启动时装配、校验并封存。两个生命周期分别维护。[本步工具运行时](../../backend/agent/tool_runtime.py) · [工具定义](../../backend/tool/tool.py) · [平台换代](../../backend/tool/registry.py)

模型通道沿用适配器，预算和执行空间使用调用方需要的窄协议，流读取和消息投影使用共享函数。新能力先找现有参与者能否在正确时点承接。提交后观察适合轨迹和通知，能阻止提交的业务写入使用显式事务方法并传入同一个数据库会话。长期改变依赖方向、事务或持久化协议的决定，采纳后按仓库规范单列 ADR，并在本页关联。[现行插件契约](../kernel-refactor/plugin-interfaces.md) · [开发约定](../../backend/AGENTS.md)

### 子包方向与旧路径

**子包方向。** 目录要表达依赖方向，还需要规定 `agent/` 内部谁可以导入谁，并交给[依赖扫描器](../../backend/tests/unit/test_kernel_import_direction.py)检查。建议高层导入低层：编排入口（`loop`、`processor`、`driver`、`inbox`）→ `tools/` → `context/` → `model/` → `extensions/`。按立项时的文件归类，逆向的模块对有 12 处：

- `model → tools` 4 处，其中 3 处指向 `tool_payload`；
- `model → context` 1 处，`context → tools` 1 处；
- 三个子包指向 `loop`、`processor`、`driver` 的 6 处，批次 1 移除其中 3 处，分别来自压缩到回合、压缩到单步、压缩候选估算到回合的导入。

`timing`、`recording`、`step_result`、`gateway` 等小模块被三个子包共同导入，需要先归到低层或公共位置。规则采纳后像上层导入一样建立基线，只减不增。

**迁移模块的旧路径。** 重导出能保住导入，保不住打桩。测试替换的是旧模块上的名字，被测代码改从新模块取函数后，替换不再生效，而测试仍会通过。整模块迁移前二选一：

- 把旧路径注册为新模块的别名，使新旧名称解析到同一个模块对象，并用测试断言；
- 在迁移的同一提交里改写全部打桩目标。

批次 1 只迁两个函数，测试没有对它们打桩，不受影响。

### 实施批次

以下为建议提交顺序。先解决可复现的问题，再沿已经验证的调用路径迁目录。移动文件与改变行为分开提交。

| 批次 | 范围与交付边界 |
|---|---|
| 1　断开压缩循环 · 已完成 | `d071ce7c` 将可中断的流读取移至 `agent/model/stream.py`，带权限过滤的历史投影移至 `agent/context/history.py`。聊天、压缩、候选估算及 Cron 摘要共用实现。旧入口保留。压缩对 `loop`、`processor` 的反向导入已清零，随投影迁移的 `tool.read` 一处仍计入基线，总数 88。[历史投影](../../backend/agent/context/history.py) · [流读取](../../backend/agent/model/stream.py) |
| 2　修正预算协议 · 已完成 | `373a7d9a` 将摘要预算归属改为公开的 `session_id`。Assistant 在同一读快照内解释报告来源和预算回执，内核核对当前运行、回合、请求身份和事件前缀。计量和最终派发检查点沿用原时序。内核读取 `budget.lease` 从 4 处降到 0 处，上层导入从 88 处降至 83 处，其中 Assistant 从 36 处降至 31 处。[回执校验决定](../decisions/0001-budget-admission-receipt.md) · [预算回归](../../backend/tests/unit/test_assistant_budget.py) |
| 3　拆插件模块 | 将 `agent.extensions` 从单文件逐步拆为包，先迁协议和值类型，再迁注册校验和按能力分组的调用函数。旧导入路径重导出同一类型，进程内只有一份注册状态。`SessionKindPolicy` 按实际消费者逐步收窄。同批加入三项只减不增的检查：插件接口方法数和挂载点数（现为 154 和 35）、`_Run` 与 `_Step` 的槽位数（148 和 50）、子包方向的逆向导入。[会话类型策略](../kernel-refactor/assistant-session-kind.md) |
| 4 前　收敛开关路径 | 批次 4、5、7 要改的文件同时承载开关的两条路径。开工前按[待拍板](#待拍板)的结论二选一：把已有线上依据的开关转为默认或删除，连同另一条路径一起清掉；或用生产环境的开关组合录制第二套回放并提交。 |
| 4　让通用工具走执行空间 | 从真实 `glob` 开始，再迁 `grep`、`read`（含修改时间）。路径授权和 I/O 选用同一后端。物理桌面适配器继续记录路径探测并检查资源。只读路径通过后单独迁 `bash` 的流式输出、取消与终止，再迁 `write`、`edit`、`multiedit`、`apply_patch` 的写路径（20 处直接调用），否则目标 1 对写入不成立。加入检查：`tool/` 内直接调用沙箱客户端文件、进程方法的位置登记为白名单，只减不增，现为 41 处。本批在原位置修改，文件移动归批次 9。 |
| 5　统一步内工具与权限 | 从候选目录生成一次 `ToolRuntime`，传给提示构建、`processor`、直接调用和 `batch`。Skill、MCP 各自提供目录、说明与可用性。工具提供补丁路径、MCP 资源等授权对象，内核执行权限过滤、名称冲突检查、准入与派发前复查。延迟发现从下一步生效。[工具选择](../../backend/agent/tool_resolution.py) · [权限调用点](../../backend/agent/hooks.py) |
| 6　迁移一条完整产品流程 | 用 Light 的海报或视频按钮贯通输入、工具限制、输出语言、提示、已提交回执和回合结束。核对旧会话标题，再将 Light、视频及 Assistant 的专属工具按所有者注册。图片渠道偏好随渠道归属整理；简单配置查询沿用普通函数。[制作回执](../../backend/light/production_form.py) · [图片偏好](../../backend/session/image_pref.py) |
| 7　按生命周期收拢状态和请求 | 运行持有租约、取消信号和预算，每步持有工具绑定与步骤结果，每次派发持有 `FrozenProviderAttempt`。统一投影、大小检查、请求冻结、事件前缀校验和重建位置。权限变化后重新投影记忆与受限正文。按上述消费者迁入 `model/`、`context/` 和 `agent/tools/`。槽位数检查已随批次 3 加入，批次 4 至 6 不净增槽位。[冻结请求](../../backend/agent/provider_request.py) · [步骤结果](../../backend/agent/step_result.py) |
| 8　拆 Assistant 的 Inbox 和恢复 | 依次处理锁内输入准入与命令状态、事务内结果写入与提交后交付、分阶段恢复。接收时复查 Task 关联和暂停；相同 `client_id` 返回原回执。附件续跑即使本次没有 Inbox 行，终止消息和 Task 结果也须同事务落库。七处助理恢复导入按原时点迁给产品方，保持各阶段失败隔离、计数和唤醒顺序。完成后内核不再判断会话类型是否为 `assistant`，现剩 Inbox 中 1 处。[附件结算](../../backend/agent/attachment_delivery.py) · [恢复扫描](../../backend/agent/recovery_service.py) |
| 9　迁移 `tool/` 目录 | 批次 4 至 6 在原位置改完行为后，单独移动文件：框架文件进 `framework/`，通用工具进 `builtin/`，平台换代实现进 `platform_loader/`，产品专属工具回到所属包。`tool/` 的 67 个模块在测试中约有 910 处导入和 354 处打桩目标，单独成批便于审阅和回退。 |

**暂留的依赖与职责。** 附件传输和桌面错误解释可以归适配器；用户与工作区归属、原触发消息、重试次数和终止裁决仍由内核核对。外部副作用派发前的资源围栏、工作区与快照的对应关系、回滚执行环境继续显式传递。Cron 的待处理结果在运行仍有所有权、会话进入空闲前注入。以后出现第二个需要这个时点的调用方，再评估共用接口。[副作用账本](../../backend/agent/effect_ledger.py) · [快照](../../backend/snapshot/snapshot.py) · [回合收尾](../../backend/agent/loop.py)

### 各批预期的上层导入

| 批次 | 2 | 4 | 5 | 6 | 8 | 1、3、7、9 |
|---|---|---|---|---|---|---|
| 预计移除 | 5 | 2 | 10 | 7 | 22 | 0 |

批次 2 已移除预计的 5 处。九批合计预计移除约 46 处，从立项时的 88 处降到约 42 处。余下分三类：

- **明确暂留 17 处。** 快照、会话与项目路径的对应 14 处，副作用账本的资源围栏 2 处，Cron 结果注入 1 处。理由见上一段。
- **可以归适配器、尚未排入批次 9 处。** 附件传输 3 处，订阅与桌面错误类型 6 处。
- **本稿尚未提及 16 处。**
  - 主循环 10 处，包括助理的计划校验、复核提示、资源池状态和运行提示 4 处，沙箱的缓存、计划文件、隐私运行时和管理器 6 处。另有历史投影对 `tool.read` 的 1 处，批次 1 已将其移到 `agent/context/history.py`。
  - 工具钩子 3 处：助理的资源观测、工具授权，以及计划拒绝。
  - 事件日志的桌面上下文 1 处，Inbox 的资产查询 1 处。

后两类共 25 处是否排入批次，见[待拍板](#待拍板)。以上归类是评审时按[导入基线](../../backend/tests/unit/kernel_import_baseline.txt)逐条推定的，每批以实际提交的基线为准。

### 待拍板

| 事项 | 依据 | 由谁在何时决定 |
|---|---|---|
| 迁移模块的旧路径用模块别名，还是同提交改写打桩目标 | 待迁模块约 590 处打桩目标，见[子包方向与旧路径](#子包方向与旧路径) | 内核维护方，首次整模块迁移前 |
| 开关路径先转正或删除，还是补一套开关打开的回放 | 86 处引用分布在 28 个文件。转正需要线上真实会话的依据，补回放不需要 | 转正由发布与放量的负责人决定，补回放由内核维护方决定，都在批次 4 开工前 |
| 余下 25 处上层导入是否排入批次 | [各批预期的上层导入](#各批预期的上层导入)的后两类 | 内核维护方，批次 6 评审时 |
| `agent/` 子包方向及共用小模块的归属 | 12 处逆向模块对 | 内核维护方，批次 3 评审时 |
| 发布与放量是否单列一份主稿，并登记到[计划状态](../README.md#计划状态) | [交付与文档去向](#交付与文档去向)列出的事项目前只在历史记录里 | 仓库负责人 |

## 验收

下表列出各批要验证的行为。测试链接是起点，替代预算、替代文件系统和跨入口授权等缺少真实调用覆盖的场景，随相应实现补用例。

| 批次 | 起始条件与操作 | 可观察结果 | 定向验证 |
|---|---|---|---|
| 1 | 分别中断聊天流和摘要流，用含受限内容与旧工具输出的历史运行压缩 | 中断能关闭流，聊天与摘要遵循同一套过滤规则；压缩模块对编排入口的反向导入为零 | [摘要流](../../backend/tests/unit/test_compaction_stream_completion.py)、[事件范围与 Fork](../../backend/tests/unit/test_event_range_compaction_fork.py)、压缩回放 |
| 2 | 换入只实现公开协议的预算，走普通请求、分块摘要、跨会话调用和租约接管 | 预算只记录属于本轮的调用，已花额度跨接管保留，报告重建仍校验来源 | [助理预算](../../backend/tests/unit/test_assistant_budget.py)、[摘要用量](../../backend/tests/unit/test_compaction_usage.py) |
| 3 | 从兼容入口注册插件，再从拆分后的模块读取；尝试缺少必需能力的生产装配；临时增加一个接口方法、一个槽位和一条逆向导入 | 新旧入口共享类型与注册表，错误配置仍在启动时报告；三项检查在数字上升时失败 | [生产装配](../../backend/tests/unit/test_kernel_plugins.py)、[插件机制](../../backend/tests/unit/test_plugin_mechanism.py)、[依赖扫描器](../../backend/tests/unit/test_kernel_import_direction.py) |
| 4 前 | 按选定做法，用生产环境的开关组合重放全部用例，或核对已删除开关的另一条路径不再被引用 | 后续批次改动前后，开关打开时模型收到的请求逐字节一致；或开关数量减少，默认配置的回放不变 | [回放用例](../../backend/tests/replay/test_replay.py)、[行为评测](../kernel-refactor/eval-set.md) |
| 4 | 为执行空间和默认沙箱提供可区分的实现，走真实的读取、写入工具与授权；执行中取消命令、切换工具版本 | 授权、文件内容、写入结果与修改时间均来自选定后端；取消终止正确进程，旧工具在途调用可完成；直接调用沙箱客户端的白名单只减不增 | [执行空间](../../backend/tests/unit/test_execution_space.py)、[平台换代](../../backend/tests/unit/test_platform_plugin_lifecycle.py) |
| 5 | 在同一模型响应里发现工具、直接调用它，再通过 `batch` 调用；下一步再试，覆盖供应商别名 | 两条执行路径遵守同一已冻结的本步权限，下一步才使用更新的目录；别名在回放中解析到原工具 | [步内绑定](../../backend/tests/unit/test_tool_runtime.py)、[工具与主循环](../../backend/tests/unit/test_tool_runtime_loop.py) |
| 6 | 用海报和视频按钮分别触发成功、暂停、错误工具及动作不匹配的回执 | 指定工具发出的匹配回执才可成功结束；暂停保留原原因。修改制作回执规则只涉及 Light 及其测试 | [Light 制作](../../backend/tests/unit/test_light_production.py)、[回合结束](../../backend/tests/unit/test_agent_loop_terminal_steps.py) |
| 7 | 模型派发前插入新事件或触发压缩，再重试；下一请求撤销原有读取权限 | 旧请求被重建，消息、工具和事件前缀一致，撤权后的内容从新投影消失 | [循环重试](../../backend/tests/unit/test_agent_loop_retry.py)、[记忆权限复查](../../backend/tests/unit/test_memory_provider_rechecks.py)、既有回放 |
| 8 | 在独立 PostgreSQL 测试库并发认领或重放输入，模拟过期代次、附件终止回滚与提交后丢失唤醒 | 输入只认领一次；Task 结果与终止消息共同提交或回滚；下次扫描能补交付。资源租约过期检查先于 Driver 恢复，结果、控制与审批恢复先于 Inbox 唤醒，通用恢复钩子后才扫描外部副作用。内核中对会话类型 `assistant` 的判断为零 | [Inbox](../../backend/tests/unit/test_agent_inbox.py)、[附件恢复](../../backend/tests/unit/test_assistant_attachment_recovery.py)、[恢复扫描](../../backend/tests/unit/test_assistant_recovery_scanner_acceptance.py) |
| 9 | 移动 `tool/` 文件后，从旧路径导入并打桩，再运行原有工具测试 | 迁移前后扫描到的文件集和模块分层一致，上层导入总数不变；经旧路径设置的打桩仍能拦截调用 | [依赖扫描器](../../backend/tests/unit/test_kernel_import_direction.py)、[平台换代](../../backend/tests/unit/test_platform_plugin_lifecycle.py) |

每一批运行对应定向测试。改动内核时运行 `make check-kernel`，核对导入方向、单轮 SQL 预算与回放。移动文件时对照迁移前后的扫描文件集、模块分层和每条引用，先让检查器识别新路径，再更新基线。若改变提示词或工具暴露策略，按现行行为评测比较默认配置与变更配置。[依赖扫描器](../../backend/tests/unit/test_kernel_import_direction.py) · [行为评测](../kernel-refactor/eval-set.md)

## 交付与文档去向

各批可独立提交和回退。目录迁移期间旧路径继续可用，做法见[子包方向与旧路径](#子包方向与旧路径)；复用工具 ID、事件字段和跨代重试键；用已有会话、未结束租约和旧回放验证兼容性。出现权限范围扩大、同一副作用重复、已提交输入丢失或回放差异时，回退对应批次并用原数据复核。v2 合入 main 时，被移动的文件会放大冲突：main 上对这些文件的后续修改，需要手工带到新位置。

**本稿不推进、仍需跟踪的事项。** 以下事项随计划 1 转为历史记录而没有活跃主稿，明细在[计划 1](../KERNEL_DSH_COMPARISON_20261128.md)第 27.7、28.4 和 29.5 节，恢复时逐项复核现状：

- 按第 29.5 节的记录，gw2 后端运行的是 11 月 29 日的 `19702f65` 构建。其后的两轮修复（PR #258、#260）和本稿各批都没有发布。
- 开关只对内部工作区打开，还没有真实会话。`tool_output_overflow_in_sandbox` 和 `unified_model_channel_rules` 未经评测。
- 桌面侧组件分发、搜索配额、子任务输出 schema 的正则检查、`resident_tool_promotion` 的去留，以及高德分支是否跟进。

每批完成后在本稿对应行补实际提交、测试环境及结果，并同步[计划索引](../README.md#计划状态)。已经生效的边界写回[内核架构](../architecture.md)、[插件契约](../kernel-refactor/plugin-interfaces.md)或[工具流水线](../kernel-refactor/tool-pipeline.md)。下面按实现提交记录本地验证，部署状态单独跟踪。

### 评审记录

- **2026-11-30，`v2@bc3679a3`。** 现状一节的陈述逐条对照代码，全部属实。本稿的相对链接全部有效，`make check-kernel` 25 项通过，`97a8637b` 的实现与[续跑绑定验收](run-continuation-binding.md)一致。评审补充了现状中的度量、各批预期的上层导入、三项只减不增的检查、批次 4 的前置步骤与写路径、批次 9 和待拍板事项。批次 1、2 的范围不变，也不依赖待拍板事项。

### 实施与验收记录

本地环境为 Python 3.12.9、SQLite，模型调用使用测试替身。两批均独立运行 `make check-kernel`，每次 25 项通过，覆盖导入方向、单轮 SQL 预算和回放。

| 日期及提交 | 定向验证与结果 |
|---|---|
| 2026-11-30 · `d071ce7c` | 154 项通过，覆盖流中断、历史过滤、旧二进制读取、压缩候选、事件范围与 Fork。另在独立 Python 进程中分别导入压缩、候选估算、共享投影及两个编排入口。 |
| 2026-11-30 · `373a7d9a` | 172 项通过，覆盖普通请求、逐块及最终摘要、跨会话预算、重试与租约接管、报告来源变化及工具准入。仅实现基本预算协议时，普通请求重新投影且只扣一次；报告绑定、运行代次或任一前缀摘要变化会阻止复用。[预算回归](../../backend/tests/unit/test_assistant_budget.py) · [摘要用量](../../backend/tests/unit/test_compaction_usage.py) |

两批完成后另跑[摘要的工作区归属](../../backend/tests/unit/test_summary_call_workspace.py)，Cron、压缩及跟进建议的 3 项回归通过。

批次 2 后，`_Run` 和 `_Step` 的槽位分别为 148、50，注册表为 35 个挂载点。按计划原统计口径，登记的方法及可选成员合计 154 项（103 个必需方法、51 个可选成员）。下一批先评审[子包依赖方向](#子包方向与旧路径)，再把这些计数纳入自动检查。
