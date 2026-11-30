# Agent 内核重构计划 2 · 模块边界与目录迁移

- 状态：草案（待评审，以下批次尚未实施）
- 负责模块：Agent 内核、工具运行时、Light、Assistant、Skill、视频
- 基于：`v2@97a8637b`，2026-11-30。后续范围、批次和验收在本页更新。[计划 1 与 DSH 对照记录](../KERNEL_DSH_COMPARISON_20261128.md) · [现行内核架构](../architecture.md)

## 现状与问题

### 计划 1 已交付什么

| 已有基础 | 证据与本轮起点 |
|---|---|
| 内核护栏、主循环分步、模型通道适配、工具执行流水线 | 计划 1 第 26、27 节记录实现，第 29 节记录第二次审查后的修复与评测。沿用现有回合和单步入口、适配器、导入检查、单轮 SQL 预算和回放样本。[原执行记录](../KERNEL_DSH_COMPARISON_20261128.md) · [工具流水线](../kernel-refactor/tool-pipeline.md) |
| 生产插件显式装配，轨迹、记忆、计费及部分助理逻辑已迁出 | 继续使用单一生产注册表及启动校验。记忆已有按权限投影的提供者，助理已有会话类型策略和运行参与者。[生产装配](../../backend/kernel_plugins.py) · [插件契约](../kernel-refactor/plugin-interfaces.md) · [记忆契约](../kernel-refactor/memory-stage2-3.md) |
| 原任务续跑绑定已完成 | `97a8637b` 移除主循环、重启恢复和附件交付对 `resume_binding_locked` 的三处导入。该提交记录 154 项定向测试、25 项内核检查通过，范围限于本地 v2。[续跑绑定验收](run-continuation-binding.md) |
| 文档归类和模板已就位 | `e3e7e844` 整理了设计、ADR、现行契约及历史入口。计划 1 留在原路径供源码及历史章节引用，其执行清单由本稿接续。[文档规范](../../AGENTS.md) |

计划 1 的主要代码工作已落在 v2。旧记录中的开关放量、桌面组件分发和发布决策保留其原日期与适用环境；需恢复跟踪时先复核现状。第 28 节的发现须与第 29 节的修复对读。[历史验收](../history.md) · [部署手册](../DEPLOY.md)

### 当前仍能从代码看到的问题

- **压缩反向调用编排层。** `processor → context_pressure → compaction → processor` 形成循环。压缩还在两个入口向 `loop` 借用私有消息投影函数。摘要通过 `budget.lease.session_id` 判断归属，而公开的 `TurnBudget` 没有声明 `lease`。此前用只实现协议的预算对象走摘要入口，复现了 `AttributeError`。[压缩](../../backend/agent/compaction.py) · [预算协议](../../backend/agent/extensions.py)
- **接口可替换，真实工具仍有旁路。** 此前给 `ctx.files` 和 `ctx.sandbox` 设置不同实现，真实 `glob` 调用了后者。现有 `ToolRuntime` 已保存本步工具绑定，进入单步处理后又拆成多组参数。需要从真实文件工具、直接工具调用和 `batch` 三条路径检验。[glob](../../backend/tool/glob_tool.py) · [执行空间](../../backend/agent/execution_space.py) · [本步绑定](../../backend/agent/tool_runtime.py)
- **状态与产品规则跨越多个阶段。** 基线中 `_Run` 有 148 个槽位，`_Step` 有 50 个。Light 的按钮动作、工具范围、提示和回执结束条件分布在主循环多个阶段。Assistant 的业务写入分布在 Inbox、附件和恢复服务中，各自依赖不同的锁和提交时点。[回合](../../backend/agent/loop.py) · [单步](../../backend/agent/processor.py) · [Inbox](../../backend/agent/inbox.py)
- **目录尚未表达依赖方向。** `agent/extensions.py` 的 2,906 行同时承担协议、校验、注册与分发。`tool/` 顶层有 68 个 Python 文件，导入检查靠 12 个文件名识别框架。当前共有 **88 处**内核到上层的导入，执行与扩展 36、平台服务 9、产品 43（其中 Assistant 36）、记忆和接口层各 0。包内循环和直接查询产品数据表的耦合需要另查。[导入基线](../../backend/tests/unit/kernel_import_baseline.txt) · [扫描规则](../../backend/tests/unit/test_kernel_import_direction.py)

## 目标与范围

1. 同一份历史投影供聊天和摘要使用。换入一个只实现公开协议的预算、文件系统或进程执行器，对应的真实调用会走该实现。
2. 每一步的可发现目录、模型看到的工具、可执行工具及供应商名称映射都从同一个步内绑定取得。模型派发前按同一段已持久化历史校验请求。
3. 修改 Light 制作完成规则、Skill 目录内容或 Assistant 结果交付时，业务实现能在所属包内完成。内核继续掌握权限裁决、租约代次、输入认领、提交与副作用的先后顺序。
4. 兼容已有 Python 入口、模型看到的工具 ID 和 schema、旧会话事件及未完成任务。本轮范围为 v2 后端结构整理。部署、开关放量及存储引擎迁移各有独立决策。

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
  session/  question/  permission/  snapshot/   延续现有领域边界
```

`agent/tools/` 决定某一步给模型哪些工具及本步允许调用哪些 ID。`tool/framework/` 负责选定工具的参数、授权、执行和结果。Skill、MCP 及产品包提供候选定义。后台平台工具允许换代，旧版本要等在途调用结束才退出。生产内核插件则在进程启动时装配、校验并封存。两个生命周期分别维护。[本步工具运行时](../../backend/agent/tool_runtime.py) · [工具定义](../../backend/tool/tool.py) · [平台换代](../../backend/tool/registry.py)

模型通道沿用适配器，预算和执行空间使用调用方需要的窄协议，流读取和消息投影使用共享函数。新能力先找现有参与者能否在正确时点承接。提交后观察适合轨迹和通知，能阻止提交的业务写入使用显式事务方法并传入同一个数据库会话。长期改变依赖方向、事务或持久化协议的决定，采纳后按仓库规范单列 ADR，并在本页关联。[现行插件契约](../kernel-refactor/plugin-interfaces.md) · [开发约定](../../backend/AGENTS.md)

### 实施批次

以下为建议提交顺序。先解决可复现的问题，再沿已经验证的调用路径迁目录。

| 批次 | 范围与交付边界 |
|---|---|
| 1　断开压缩循环 | 将可取消的流读取下沉到 `agent/model/`，将带历史过滤的消息投影放入 `agent/context/`。聊天、摘要和压缩候选校验改用共享入口。沿用旧入口的调用约定，保留权限过滤和旧二进制工具输出的处理。 |
| 2　修正预算协议 | 摘要通过公开协议查询本次调用的预算归属。Assistant 解释报告模式、报告来源与预算回执；内核保留计量时点、租约及事件前缀校验。独立提交，便于确认预算修复本身的行为。 |
| 3　拆插件模块 | 将 `agent.extensions` 从单文件逐步拆为包，先迁协议和值类型，再迁注册校验和按能力分组的调用函数。旧导入路径重导出同一类型，进程内只有一份注册状态。`SessionKindPolicy` 按实际消费者逐步收窄。[会话类型策略](../kernel-refactor/assistant-session-kind.md) |
| 4　让通用工具走执行空间 | 从真实 `glob` 开始，再迁 `grep`、`read`（含修改时间）。路径授权和 I/O 选用同一后端。物理桌面适配器继续记录路径探测并检查资源。只读路径通过后单独迁 `bash` 的流式输出、取消与终止。随实际工具迁出 `framework/`、`builtin/`，平台换代实现归 `platform_loader/`。 |
| 5　统一步内工具与权限 | 从候选目录生成一次 `ToolRuntime`，传给提示构建、`processor`、直接调用和 `batch`。Skill、MCP 各自提供目录、说明与可用性。工具提供补丁路径、MCP 资源等授权对象，内核执行权限过滤、名称冲突检查、准入与派发前复查。延迟发现从下一步生效。[工具选择](../../backend/agent/tool_resolution.py) · [权限调用点](../../backend/agent/hooks.py) |
| 6　迁移一条完整产品流程 | 用 Light 的海报或视频按钮贯通输入、工具限制、输出语言、提示、已提交回执和回合结束。核对旧会话标题，再将 Light、视频及 Assistant 的专属工具按所有者注册。图片渠道偏好随渠道归属整理；简单配置查询沿用普通函数。[制作回执](../../backend/light/production_form.py) · [图片偏好](../../backend/session/image_pref.py) |
| 7　按生命周期收拢状态和请求 | 运行持有租约、取消信号和预算，每步持有工具绑定与步骤结果，每次派发持有 `FrozenProviderAttempt`。统一投影、大小检查、请求冻结、事件前缀校验和重建位置。权限变化后重新投影记忆与受限正文。按上述消费者迁入 `model/`、`context/` 和 `agent/tools/`。[冻结请求](../../backend/agent/provider_request.py) · [步骤结果](../../backend/agent/step_result.py) |
| 8　拆 Assistant 的 Inbox 和恢复 | 依次处理锁内输入准入与命令状态、事务内结果写入与提交后交付、分阶段恢复。接收时复查 Task 关联和暂停；相同 `client_id` 返回原回执。附件续跑即使本次没有 Inbox 行，终止消息和 Task 结果也须同事务落库。七处助理恢复导入按原时点迁给产品方，保持各阶段失败隔离、计数和唤醒顺序。[附件结算](../../backend/agent/attachment_delivery.py) · [恢复扫描](../../backend/agent/recovery_service.py) |

**暂留的依赖与职责。** 附件传输和桌面错误解释可以归适配器；用户与工作区归属、原触发消息、重试次数和终止裁决仍由内核核对。外部副作用派发前的资源围栏、工作区与快照的对应关系、回滚执行环境继续显式传递。Cron 的待处理结果在运行仍有所有权、会话进入空闲前注入。以后出现第二个需要这个时点的调用方，再评估共用接口。[副作用账本](../../backend/agent/effect_ledger.py) · [快照](../../backend/snapshot/snapshot.py) · [回合收尾](../../backend/agent/loop.py)

## 验收

下表列出各批要验证的行为。测试链接是起点，替代预算、替代文件系统和跨入口授权等缺少真实调用覆盖的场景，随相应实现补用例。

| 批次 | 起始条件与操作 | 可观察结果 | 定向验证 |
|---|---|---|---|
| 1 | 分别中断聊天流和摘要流，用含受限内容与旧工具输出的历史运行压缩 | 中断能关闭流，聊天与摘要遵循同一套过滤规则；压缩模块对编排入口的反向导入为零 | [摘要流](../../backend/tests/unit/test_compaction_stream_completion.py)、[事件范围与 Fork](../../backend/tests/unit/test_event_range_compaction_fork.py)、压缩回放 |
| 2 | 换入只实现公开协议的预算，走普通请求、分块摘要、跨会话调用和租约接管 | 预算只记录属于本轮的调用，已花额度跨接管保留，报告重建仍校验来源 | [助理预算](../../backend/tests/unit/test_assistant_budget.py)、[摘要用量](../../backend/tests/unit/test_compaction_usage.py) |
| 3 | 从兼容入口注册插件，再从拆分后的模块读取；尝试缺少必需能力的生产装配 | 新旧入口共享类型与注册表，错误配置仍在启动时报告 | [生产装配](../../backend/tests/unit/test_kernel_plugins.py)、[插件机制](../../backend/tests/unit/test_plugin_mechanism.py) |
| 4 | 为执行空间和默认沙箱提供可区分的实现，走真实工具与授权；执行中取消命令、切换工具版本 | 授权、文件内容与修改时间均来自选定后端；取消终止正确进程，旧工具在途调用可完成 | [执行空间](../../backend/tests/unit/test_execution_space.py)、[平台换代](../../backend/tests/unit/test_platform_plugin_lifecycle.py) |
| 5 | 在同一模型响应里发现工具、直接调用它，再通过 `batch` 调用；下一步再试，覆盖供应商别名 | 两条执行路径遵守同一已冻结的本步权限，下一步才使用更新的目录；别名在回放中解析到原工具 | [步内绑定](../../backend/tests/unit/test_tool_runtime.py)、[工具与主循环](../../backend/tests/unit/test_tool_runtime_loop.py) |
| 6 | 用海报和视频按钮分别触发成功、暂停、错误工具及动作不匹配的回执 | 指定工具发出的匹配回执才可成功结束；暂停保留原原因。修改制作回执规则只涉及 Light 及其测试 | [Light 制作](../../backend/tests/unit/test_light_production.py)、[回合结束](../../backend/tests/unit/test_agent_loop_terminal_steps.py) |
| 7 | 模型派发前插入新事件或触发压缩，再重试；下一请求撤销原有读取权限 | 旧请求被重建，消息、工具和事件前缀一致，撤权后的内容从新投影消失 | [循环重试](../../backend/tests/unit/test_agent_loop_retry.py)、[记忆权限复查](../../backend/tests/unit/test_memory_provider_rechecks.py)、既有回放 |
| 8 | 在独立 PostgreSQL 测试库并发认领或重放输入，模拟过期代次、附件终止回滚与提交后丢失唤醒 | 输入只认领一次；Task 结果与终止消息共同提交或回滚；下次扫描能补交付。资源租约过期检查先于 Driver 恢复，结果、控制与审批恢复先于 Inbox 唤醒，通用恢复钩子后才扫描外部副作用 | [Inbox](../../backend/tests/unit/test_agent_inbox.py)、[附件恢复](../../backend/tests/unit/test_assistant_attachment_recovery.py)、[恢复扫描](../../backend/tests/unit/test_assistant_recovery_scanner_acceptance.py) |

每一批运行对应定向测试。改动内核时运行 `make check-kernel`，核对导入方向、单轮 SQL 预算与回放。移动文件时对照迁移前后的扫描文件集、模块分层和每条引用，先让检查器识别新路径，再更新基线。若改变提示词或工具暴露策略，按现行行为评测比较默认配置与变更配置。[依赖扫描器](../../backend/tests/unit/test_kernel_import_direction.py) · [行为评测](../kernel-refactor/eval-set.md)

## 交付与文档去向

各批可独立提交和回退。目录迁移期间从旧路径导出同一对象，复用工具 ID、事件字段和跨代重试键；用已有会话、未结束租约和旧回放验证兼容性。出现权限范围扩大、同一副作用重复、已提交输入丢失或回放差异时，回退对应批次并用原数据复核。

每批完成后在本稿对应行补实际提交、测试环境及结果，并同步[计划索引](../README.md#计划状态)。已经生效的边界写回[内核架构](../architecture.md)、[插件契约](../kernel-refactor/plugin-interfaces.md)或[工具流水线](../kernel-refactor/tool-pipeline.md)。本次交付仅建立计划 2；评审从批次 1 的压缩调用边界开始。
