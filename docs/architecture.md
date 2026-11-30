# Agent 内核

请求进入后端后，Session Driver 取得本轮的执行权，Agent 循环构造模型请求并调度工具。生成的事件写入会话历史。产品能力在应用启动时装配；工具、模型、计费和恢复各有独立的执行边界。

| 要回答的问题 | 源码与约定 |
|---|---|
| 谁可以继续执行这一轮 | [Driver](../backend/agent/driver.py) 用 run id 与 generation 检查所有权。[Inbox](../backend/agent/inbox.py) 持久化 followup、steer、inject 输入及其消费状态。 |
| 一步怎样变成模型调用和工具结果 | [主循环](../backend/agent/loop.py) 编排步骤，[模型适配器](../backend/agent/model_adapter.py) 表达请求，[ToolRuntime](../backend/agent/tool_runtime.py) 承接工具调用。[调度器](../backend/agent/tool_scheduler.py) 只并行允许并发的工具，按模型请求顺序提交结果。 |
| Fork、压缩和恢复读什么 | [会话事件](../backend/session/agent_event_log.py) 保存可重建的历史。Fork 和压缩需要保留事件范围与未完成的交互。恢复从 [recovery_service](../backend/agent/recovery_service.py) 进入，外部操作按已持久化状态对账。 |
| 新的业务能力放哪里 | 在所属产品包实现协议，在 [production_extensions](../backend/kernel_plugins.py) 装配。接口顺序、事务和失败策略见[插件契约](kernel-refactor/plugin-interfaces.md)、[工具流水线](kernel-refactor/tool-pipeline.md)、[上下文提供者](kernel-refactor/memory-stage2-3.md)及[会话类型策略](kernel-refactor/assistant-session-kind.md)。 |
| 如何验证改动 | [开发约定](../backend/AGENTS.md) 定义内核目录和导入方向。`make check-kernel` 检查导入、单轮 SQL 预算及回放；提示词、工具暴露或开关效果另看[行为评测](kernel-refactor/eval-set.md)。 |

### 聊天和压缩的共享边界

聊天、摘要和压缩候选估算使用同一个历史投影入口，先过滤瞬时记忆、受限的会话读取和旧二进制工具输出，再构造模型消息。聊天和摘要共用可中断的流读取，停止回合时可以关闭仍在等待下一段数据的流。[历史投影](../backend/agent/context/history.py) · [流读取](../backend/agent/model/stream.py)

单候选路径的首次请求先检查上下文大小，再扣减额度。传输重试在重建前另行准入。每次摘要调用按其所属会话计入预算。Assistant 解释自己的额度与报告来源。主循环保留运行代次校验，并在派发前按当前事件前缀提交请求。[预算契约](kernel-refactor/plugin-interfaces.md#回合预算与请求复用) · [请求准备](../backend/agent/provider_request.py)

### 恢复和副作用

持有旧 generation 的执行者不能再代表当前任务写入结果。已发往远端的请求可能已经生效。图片生成使用[副作用账本](../backend/agent/effect_ledger.py)保存稳定操作标识、提交和对账状态；结果未知时进入人工核对。视频转存重试复用已付费任务的结果，详情见[媒体通道与恢复](media.md)。

### 继续重构

后续目标目录、迁移顺序及验收场景统一见 [Agent 内核重构计划 2](plans/agent-kernel-refactor.md)。计划 1 的实现及两次审查可查 [DSH 对照记录](KERNEL_DSH_COMPARISON_20261128.md)第 26 至 29 节。

11 月 30 日将[原任务续跑绑定](plans/run-continuation-binding.md)的三处读取移入既有运行参与者后，上层导入从 91 处降至 88 处，其中助理从 39 处降至 36 处。计划 2 的前两批使上层导入降到 83 处，其中助理 31 处。[导入基线](../backend/tests/unit/kernel_import_baseline.txt)
