# 通过运行参与者读取原任务的续跑绑定

- 状态：已完成（v2 本地实现与定向验收）
- 负责模块：Agent、个人助理
- 基线：`v2@e3e7e844`，内核到上层共有 91 处导入。

## 现状与问题

用户明确恢复暂停的原任务时，[助理控制模块](../../backend/assistant/control.py)在预约事务里记录 `assistant.control.resumed`，接管时为新一代重新绑定同一个命令。三个内核调用点各自直接导入它的查询，按 session、run 和 generation 取最早的一条匹配事件。

| 调用点 | 读取位置 | 实际用途 |
|---|---|---|
| [主循环](../../backend/agent/loop.py) | 初始化本轮时，与其他起始事实共用事务 | 有绑定时放行首步，避免原先已停止的回复让循环提前退出。按原顺序把带命令号的续跑提示交给模型。 |
| [重启恢复](../../backend/agent/recovery.py) | 在判断原触发消息有效性、查找回答与附件的事务里 | 只用绑定是否存在。续跑时纳入原轮已领取或结算的输入，并限定回答必须由本 run、本代创建。旧 run 已中止的回复不能算本次回答。 |
| [附件交付](../../backend/agent/attachment_delivery.py) | 校验运行围栏后，与投递记录共用事务 | 核对原触发消息，使用原命令号构成投递键，并按原 Inbox 条目交付。换代接管后的失败与重试仍计入同一份预算。 |

## 目标与范围

移除这三处内核到助理的导入。保留原事件格式、查询范围、模型提示、附件归属和重试键。助理内部的命令写入、重新绑定、历史事件投影与其他产品依赖均不在本次改动范围。

## 方案与取舍

为已有的 `RunParticipant` 增加可选的只读方法 `read_continuation`，传入调用方的数据库会话和三元运行标识。产品参与者返回稳定的续跑标识、原触发消息标识和模型指令。查询沿用现有事务，不另取锁、不提交。未命中返回空；读取错误向上传播；多个参与者同时认领同一代时报错，避免误用另一个续跑命令。生产装配核对助理参与者实际提供读取能力。

同一个参与者已负责预约和接管，单独设一份插件注册表会拆散这三个职责。把 SQL 直接搬到内核则会让内核继续解释助理的私有事件与载荷。按会话类型分发也不足以区分普通运行和同一会话中的一次显式续跑。

## 验收

| 场景 | 起始条件与操作 | 可观察结果 | 定向验证 |
|---|---|---|---|
| 暂停后显式续跑 | 原任务已有停止回复，恢复命令持久化后丢失唤醒，再消费 outbox | 模型执行首步，收到含原命令号的既有控制提示 | [助理控制](../../backend/tests/unit/test_assistant_control.py) `test_resume_outbox_survives_wake_loss_and_continues_original_turn` |
| 重启恢复 | 在新预约产生回答前重启并接管 | 旧中止回复不算作新回答，新代绑定同一命令，错配的运行与代次查不到绑定 | [助理控制](../../backend/tests/unit/test_assistant_control.py) `test_reserved_resume_recovery_ignores_the_old_aborted_answer` |
| 原任务带附件 | 让同一续跑在三代驱动间重试，再分别模拟绑定缺少或错指原消息 | 原 Inbox 归属、投递键和尝试计数跨代保留。原消息缺失或错配时拒绝交付 | [附件恢复](../../backend/tests/unit/test_assistant_attachment_recovery.py) 的跨代预算和原消息校验用例 |
| 插件缺失或异常 | 分别运行尚未装配、显式空装配和缺少助理读取能力的生产配置，再模拟查询错误及重复认领 | 尚未装配时读取报错，显式空装配返回空，缺少必需能力的生产配置拒绝启动，查询错误或重复认领向上传播 | [运行参与者契约](../../backend/tests/unit/test_kernel_outcomes.py)与[生产装配](../../backend/tests/unit/test_kernel_plugins.py) |

## 交付与文档去向

事件写入、投递键格式和数据库结构均沿用已有协议，回退本次代码可以直接读取期间写入的事件。接口及事务约定已写入[内核插件契约](../kernel-refactor/plugin-interfaces.md)。

2026-11-30 在本地 v2 工作树使用 Python 3.12.9 验证，助理测试逐例使用独立 SQLite 数据库。助理控制、附件恢复、Agent 恢复、参与者契约、生产装配和插件机制六个测试文件共 154 项通过。三处读取全部移除后，[导入基线](../../backend/tests/unit/kernel_import_baseline.txt)从 91 降到 88，其中产品层从 46 降到 43。模型收到的续跑提示已与重构前逐字核对。

`make check-kernel` 的 25 项检查全部通过，覆盖导入方向、单轮 SQL 预算和既有回放样本。实现与本稿同次提交，提交标题为 `refactor(kernel): read resumed runs through their owning participant`。
