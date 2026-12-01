# Agent 重构计划 3 · 工具执行、产品插件与内核结构

- 状态：已完成 v2 分支验收。14 个批次均已实施，工具预加载在所有工作区统一使用产品插件声明。详见[实施与验收记录](#实施与验收记录)。
- 负责模块：Agent、工具框架与平台加载器、Session、MCP、Assistant、Light、资产、图片与视频、Skill，以及提供工具目录的产品包
- 基于：`v2@e84b891f`，2026-11-30。前序：[已完成的内核重构计划 2](agent-kernel-refactor.md)。兼容约定：[Python 模块迁移 ADR](../decisions/0002-kernel-module-compatibility.md)。
- 后续工作见[计划 4 · Skill、上下文与单步执行](agent-step-context-refactor.md)。

## 重构前的基线与问题

1. **Light 读取面向模型的文案来决定是否付费提交。** 视频校验在成功、失败时都返回 `metadata["valid"]`，Light 翻拍却检查输出是否以 `valid=true` 开头。视频回复换语言或调整行序，可能让已经通过校验的镜头停在提交之前。[校验结果](../../backend/video/tools/production.py) · [翻拍提交](../../backend/light/remake.py)
2. **视频工具模块也是多个调用方的业务实现。** 后台恢复从工具模块调用私有函数定位供应商、查询作业、更新状态。Light、合成和素材分析也直接依赖工具入口。恢复已有原路由指纹核验，前台和后台必须对同一笔已付费任务得出一致结果。[作业恢复](../../backend/video/job_recovery.py) · [素材分析](../../backend/video/tools/analyze.py) · [Light 镜头生成](../../backend/light/pipeline.py)
3. **图片工具的装配依赖模块导入顺序。** 图片工具由通用内置目录注册，导入生成模块时顺带登记恢复器。同一模块还区分即时出图和 RunningHub 异步作业。副作用账本找不到恢复器时会将任务转为人工处理。[内置目录](../../backend/tool/catalogs/builtin.py) · [图片生成与恢复器](../../backend/image/tools/generate.py) · [副作用账本](../../backend/agent/effect_ledger.py)
4. **业务规则和运行资源有双重归属。** Agent 直接查询视频制作、审批和作业三张表，工具选择器内写有两个 Light 工具名。意图开关的两条路径各维护一份工具包规则。ComfyUI 从 H3 Skill 目录读两个工作流 JSON，通用 Skill 加载器也按 H3 名字拼接指南。[状态查询](../../backend/agent/tools/exposure_signals.py) · [工具选择](../../backend/agent/tools/exposure.py) · [ComfyUI](../../backend/video/providers/comfyui.py) · [Skill 加载](../../backend/skill/skill_tool.py)

5. **步内绑定和文件系统在三个真实入口仍有差异。** 同一 `image_gen` 子调用，前次本地复核中以标准名计算批量超时为 1800 秒，以供应商别名计算为 660 秒。`read` 从 `ctx.files` 读取正文，却从宿主当前目录找指令，回合结束还会清空全进程的指令去重记录。两个 MCP 工具入口都把超长结果写入 `ctx.sandbox`，当它和 `ctx.files` 指向不同后端时，返回路径可能无法读回。[批量超时](../../backend/tool/framework/batch.py) · [文件读取](../../backend/tool/builtin/read.py) · [目录指令](../../backend/session/instruction.py) · [MCP 两个写入点](../../backend/mcp/mcp_tool.py)
6. **计划 2 已经收拢工具绑定和供应商尝试，整轮和单步的其他状态仍混在一起。** 本基线的 `loop.py` 有 3,382 行，`_Run` 有 128 个槽位。通用内置目录还登记图片、发布、热点和自动营销，平台插件换代也由框架注册表协调。内部方向检查记录了 3 条逆向边，`agent/` 顶层 31 个实现模块中有 24 个尚未登记层级。一个具体例子是 `hooks` 创建 `NestedToolRuntime`，后者又导入 `hooks.ToolDispatchOutcome`。[回合状态](../../backend/agent/loop.py) · [平台注册表](../../backend/tool/framework/registry.py) · [内部方向检查](../../backend/tests/unit/test_kernel_structure.py) · [嵌套派发](../../backend/agent/tools/nested_runtime.py)

计划 2 收尾时，内核向上层的导入共 41 处。分层检查把 `db` 列为基础层，因而这项统计看不到视频和资产查表的耦合。既有 17 处工作区与快照绑定、副作用围栏和空闲前 Cron 注入继续保留，其余按调用的业务含义逐项处理。本基线曾通过工具选择、视频恢复与 ComfyUI 的 100 项定向测试，以及 `make check-kernel` 的 43 项检查。本次分支结果见[实施与验收记录](#实施与验收记录)。[逐类处置](agent-kernel-refactor.md#各批预期的上层导入) · [导入基线](../../backend/tests/unit/kernel_import_baseline.txt)

## 目标与范围

同一步内，标准名和供应商别名应获得同样的超时、预算和授权结果。正文、工作区指令和可读回的大结果应使用本步绑定的文件系统。产品包拥有工具清单与业务策略，内核负责复核时点、步内权限和事务顺序。

Agent 继续通过 `image_gen`、`video_generate` 等现有工具工作。用户在同一工作区选择模型，Light 可以直接读取校验结果、作业状态和资产 ID。增加一个提供相同能力的平台时，改动集中在对应媒体域，已有 Skill 和已提交作业都能继续使用。

沿用现有工具 ID、参数、回执、目录顺序、素材归属、计费和恢复语义。内核继续负责权限复核、租约、Inbox 事务与副作用围栏。工作限于 v2 后端及随包资源。新供应商采购、付费联调、上线放量和 main 合并各自跟踪。

## 方案与取舍

### Agent 在付费生成前能查到什么

图片和视频沿用原工具名。提供 `action=models` 读取当前用户选择、部署可用的模型和有效参数；`model_scope=selected` 只展开当前选择，`available` 用于比较。图片默认查询当前选择，视频保留原有的完整目录默认值。查询不改变偏好。需要校验具体素材时，用 `action=validate` 复用生成前的参数解析、归属检查和供应商准备过程。只读操作不创建作业、不调用供应商生成，也不授予换模型或多次付费的权限。

模型限制随适配器维护，Skill 描述制作方法和查询时机。模型能力只在媒体工具可用时按需读取，内核无需在每个回合附上模型表。验收覆盖用户切换通道、无凭据的通道、图片参数组合与素材归属、视频模型目录与校验一致，以及只读操作的零次付费提交。

### 新能力放在哪里

| 遇到的变更 | 归属与调用方式 |
|---|---|
| 同协议、鉴权及结果语义的端点或模型 | 更新媒体域配置，沿用已有适配器。能力清单由后端提供。 |
| 图片或视频生成的另一家供应商 | 在 `image/providers/` 或 `video/providers/` 实现领域内的适配器。图片调用可返回即时成品，或返回供后续查询的供应商任务句柄。查询、取消等能力按平台实际支持情况声明。 |
| 新的制作方法、分镜或提示词指南 | 写 Skill，复用现有工具。视频 Skill 通过 `models` 获取当前模型能力，通过 `validate` 核对参数与素材归属。鉴权、提交、产物转存和恢复均由后端执行。[现有视频制作指南](../../backend/.openbox/skills/video-production/SKILL.md) |
| 有独立输入、产物和用户操作的能力 | 比照 DSH 的工具注册方式，在所属产品包通过现有 `ToolCatalog` 注册，按需用 `ToolPack` 声明何时加载。生产装配沿用现有入口。[视频插件](../../backend/video/tool_pack.py) · [生产装配](../../backend/kernel_plugins.py) |

Light 与 Agent 工具共享媒体域的业务操作。工具将结果格式化给模型，Light 从结构化结果推进流程。两条入口都要在付费提交前检查执行上下文、用户已确认的范围和素材归属。视频域管理作业、幂等键、原路由和交付，供应商适配器负责请求与响应。图片域复用已有副作用账本。按平台各注册一个同义生成工具，会让旧 Skill、工具选择规则和恢复入口都跟着供应商变化。[DSH 与 OpenBox 的插件对照](../KERNEL_DSH_COMPARISON_20261128.md)

### 实施批次

沿用首稿的批次 1–7。A1–A3 是优先交付的行为修复，P1 补齐 Assistant 的产品策略，S1–S3 覆盖目录装配、依赖检查和状态生命周期。参考 DSH `4b399c39a6` 时，采用了同一步共用工具身份、同一文件系统发现目录指令、统一处理过长结果和按生命周期持有状态的做法。OpenBox 使用自己的远端文件后端及付费账本。DSH 的本地溢出存储和进程内作业不能替代这两项能力。

| 批次 | 实施内容与完成条件 |
|---|---|
| A1 · 批量工具身份 | 复用冻结的 `StepToolBinding` 解析子工具，供超时求和、付费调用计数、权限和实际派发使用。保留别名冲突、递归及超范围调用的既有拒绝行为。[步内绑定](../../backend/agent/tools/runtime.py) · [批量工具](../../backend/tool/framework/batch.py) |
| A2 · 工作区目录指令 | `read` 通过本步 `ctx.files` 从所读文件向上查找到当前工作区根，保留目录指令优先级。显式配置的部署级指令继续由服务端加载。按回合及所属消息清理去重记录。[目录指令](../../backend/session/instruction.py) · [回合收尾](../../backend/agent/loop.py) |
| A3 · MCP 全文读回 | 合并普通 MCP 工具与动态执行入口的超长结果处理。全文写入本步 `read` 能访问的、按会话隔离的位置；同秒并发调用使用不同文件。只有保存成功才给出读取路径，保留截断上限、错误标记和独立录制语义。复用截断算法时保持 MCP 的宿主落盘边界。[MCP 工具](../../backend/mcp/mcp_tool.py) · [通用输出边界](../../backend/tool/framework/truncation.py) |
| 1 · Light 校验回执 | 将翻拍的提交判断改读现有 `metadata["valid"]`。只有明确为真才提交，保留帧校验错误提示。先交付这个可独立回退的小改动，再迁移共享业务操作。 |
| 2 · 视频作业与供应商适配 | 先从工具模块提取被前台和恢复共用的路由核验、查询、条件更新和资产交付，再让 Light、合成与分析的相应调用方使用域内入口。沿用已有平台实现，分次迁移请求构造、提交、状态和结果解析。完成时，恢复扫描能够独立运行，同一旧作业始终核对原供应商和执行机。[视频路由](../../backend/video/providers/router.py) · [合成调用方](../../backend/video/tools/compose.py) |
| 3 · 视频、资产与 Light 工作流 | 视频域一次查询本用户、本会话的制作、作业、审批及恢复状态，资产域提供可交付的 `FileAsset` 信号。意图谓词读取本步快照。Light 的 `ProductionTurn` 声明按钮必需工具和附件交付方式（云端引用或投递桌面）。Agent 执行预算及权限过滤，Inbox 负责资产归属、租约、重试与交付。[状态查询](../../backend/agent/tools/exposure_signals.py) · [Light 工作流](../../backend/light/workflow.py) · [附件分流](../../backend/agent/inbox.py) |
| 4 · 图片插件与供应商适配 | 图片域显式注册 `image_gen`、`image_to_pdf` 和恢复器，前台与恢复进程共用装配。用即时出图和 RunningHub 异步出图验证接口。将账本的图片专属轮询、任务号、资产和计费回执解释迁回图片适配器，作为独立提交。通用账本在同一事务内控制租户、幂等键、代次、认领与结算。[图片生成](../../backend/image/tools/generate.py) · [RunningHub](../../backend/image/providers/runninghub.py) · [锁内回执匹配](../../backend/agent/effect_ledger.py) |
| 5 · H3 执行资源与 Skill | 两份工作流 JSON 随 ComfyUI 适配器发布，各保留一个权威副本。H3 Skill 继续提供提示词和 API 指南，随 Skill 声明需要展示的资料，移除通用加载器对 H3 名字的特判。同步更新指南里的旧资源链接、打包规则与已安装 wheel 的检查。[H3 指南](../../backend/.openbox/skills/comfyui-h3/references/api.md) · [打包配置](../../backend/pyproject.toml) |
| P1 · Assistant 计划与工具授权 | 计划来源校验、复核提示、预算收尾文案和助理工具授权归 Assistant。先核对现有插件能否在原时点介入。内核在每次模型派发前复核，工具执行前先处理业务拒绝，再进入通用权限裁决。[请求构造](../../backend/agent/loop.py) · [工具准入](../../backend/agent/hooks.py) · [Assistant 计划](../../backend/assistant/plans.py) |
| 6 · 模型上下文窗口 | 将模型配置覆盖、模型族默认值和窗口查询放回 `agent/model/`，由压缩层读取。现有调用者仍能使用旧入口。完成后移除 `model.capabilities → context.compaction` 这一条逆向依赖，更新方向基线。[模型能力](../../backend/agent/model/capabilities.py) · [压缩](../../backend/agent/context/compaction.py) · [方向清单](../../backend/tests/unit/kernel_agent_directions.txt) |
| 7 · 意图规则收尾 | 依产品决定对所有工作区启用插件声明，移除内核静态规则、旧预算排序和灰度开关。存量配置须能直接启动。验收默认与内部配置的意图命中、预算和回放，以及空注册表和自定义工具。[意图路由回归](../../backend/tests/unit/test_domain_intent_packs.py) · [行为评测](../kernel-refactor/eval-set.md) |
| S1 · 产品目录与平台换代 | 图片目录随批次 4 交付，发布、热点和自动营销各自提供工具清单。将平台插件版本替换、失败回退和退役协调移入已有 `tool/platform_loader/`。框架注册表持有唯一活动映射，保留原子切换、在途保护和旧导入入口。生产内核插件继续在启动时装配。[内置清单](../../backend/tool/catalogs/builtin.py) · [换代协调](../../backend/tool/framework/registry.py) · [版本生命周期](../../backend/tool/platform_loader/lifecycle.py) |
| S2 · 依赖检查覆盖根模块 | 先把 `ToolDispatchOutcome` 放到双方可依赖的模块，解除 `hooks ↔ NestedToolRuntime` 循环，保留旧类型入口。按真实依赖方向登记剩余根模块，检查新增实现必须归层，区分新发现的历史逆向边与新增违规。批次 6 处理既有的模型窗口逆向边。[依赖检查](../../backend/tests/unit/test_kernel_structure.py) · [结果消费方](../../backend/agent/tools/nested_runtime.py) |
| S3 · 回合与单步状态 | 把本步输入、提示与历史投影归入请求材料，把本步结果与待提交内容归入结算材料，按步骤创建和释放。`_Run` 持有跨步状态，`_ProviderStep` 继续持有供应商尝试。保留 `run_loop` 入口和冻结、复查、派发、提交顺序。[回合编排](../../backend/agent/loop.py) |

先交付 A1–A3，再迁移 Light、视频及其他产品规则。批次 7 在批次 3 之后核对原部署范围并统一路由。结构整理放在产品边界明确之后，最后收拢 `_Run`。每个批次都可以独立核对调用入口和行为变化。

## 验收

| 批次与场景 | 操作与可观察结果 | 定向验证 |
|---|---|---|
| A1 · 同一子工具的两种名字 | 标准名和模型别名算出同一超时、同一付费调用数；超限整批零提交，未暴露和歧义别名不能执行。 | [批量安全](../../backend/tests/unit/test_batch_parallel_safety.py) · [步内绑定](../../backend/tests/unit/test_tool_runtime.py) |
| A2 · 远端目录和并发回合 | 让规则只存在于工作区文件系统；同目录宿主文件不能代替它。两个会话各自可读到指令，结束其中一轮后另一轮仍保有去重状态。显式部署规则仍生效。 | [指令范围](../../backend/tests/unit/test_runtime_instruction_scope.py)，补真实 read 入口与两个回合交错用例。 |
| A3 · MCP 超限与保存失败 | 让桌面沙箱与本步文件系统互不可见，两种 MCP 入口各返回大结果；从提示路径用 read 取回完整内容。保存失败只返回有界预览，并发调用互不覆盖。 | [MCP 边界](../../backend/tests/unit/test_mcp_security.py) · [工具输出截断](../../backend/tests/unit/test_tool_output_truncation.py) |
| 1 · 更改展示文案 | 用不同语言或行序返回成功文案，`valid=true` 时同一镜头提交一次。传入假值或缺失字段时提交次数为零，帧错误仍能提示。 | 在翻拍提交入口加回归，用替身记录提交次数；保留[视频校验](../../backend/tests/unit/test_video_comfyui.py)用例。 |
| 2 · 付费提交后重启 | 提交后切换默认平台，再分别从前台和后台查询同一 `job_id`。路由相符时认回原任务；指纹冲突时不向新平台查询或提交，沿用既有处置。包含无指纹旧记录、提交结果未知、转存重试和重复交付，核对提交、计费和附件各自次数。 | [视频作业恢复](../../backend/tests/unit/test_video_job_recovery.py) · [RunningHub](../../backend/tests/unit/test_video_runninghub.py) |
| 3 · 状态、按钮与附件 | 视频状态正常为一次 SQL，故障时仅复用同范围内未过期的状态。其他用户和会话的任务或资产不会激活工具。Light 准备和渲染只引用本用户的云端资产；普通交付按原方式投递。按钮声明仍受本步权限约束。 | [暴露信号](../../backend/tests/unit/test_exposure_signals.py) · [Light 流程](../../backend/tests/unit/test_light_production.py) · [单轮 SQL 预算](../../backend/tests/unit/test_kernel_turn_sql_budget.py) |
| 4 · 即时出图与异步恢复 | 分别走两类供应商替身。即时出图返回原有格式的资产；异步提交后在新进程按原句柄取回。重复装配、重试或缺少可核实回执时，核对无重复付费、无跨用户资产，人工处理路径仍可达。 | [图片生成](../../backend/tests/unit/test_image_gen.py) · [批量恢复](../../backend/tests/unit/test_image_batch_recovery.py) · [装配](../../backend/tests/unit/test_kernel_plugins.py) |
| 5 · 安装包独立运行 | 从已安装 wheel 加载两种执行图，只改变 Skill 指南时构建出的图保持一致。单独停用该指南后，适配器仍能构图，已有作业仍可查询。启用指南时模型能读到原有参考内容。 | [安装包](../../backend/tests/integration/test_kernel_wheel.py) · [ComfyUI 图](../../backend/tests/unit/test_video_comfyui.py) |
| P1 · 计划或权限在重试前变化 | 让计划来源失效、修改权限或耗尽本轮预算。派发前能复核最新证据，业务拒绝仍先于权限提问；复核提示和预算文案只在原条件下出现。 | [计划校验](../../backend/tests/unit/test_assistant_plans.py) · [助理预算](../../backend/tests/unit/test_assistant_budget.py) · [工具流水线](../../backend/tests/unit/test_tool_pipeline.py) |
| 6 · 压缩与模型读取同一窗口 | 对指定配置、已知模型族和未知模型，通过模型能力、压缩与旧入口读取相同上限；压缩回放保持一致。 | [模型能力](../../backend/tests/unit/test_model_capabilities.py) · [压缩上限](../../backend/tests/unit/test_compaction_output_limit.py) |
| 7 · 插件规则统一 | 对同一输入验证名单内、名单外和无工作区时均使用插件声明，覆盖已有作业、工具包竞争、缺少插件和读取旧配置。 | [意图规则](../../backend/tests/unit/test_domain_intent_packs.py) · [双配置回放](../../backend/tests/replay/test_replay.py) |
| S1 · 产品装配与平台替换 | 生产工具 ID、顺序和旧入口一致。换代前已开始的调用完成，尚未开始的旧调用受到拒绝，替换失败继续使用原版本。 | [生产装配](../../backend/tests/unit/test_kernel_plugins.py) · [平台换代](../../backend/tests/unit/test_platform_plugin_lifecycle.py) |
| S2 · 根模块分类与循环 | 逐项核对原先未登记的 24 个根模块，记录新看见的历史边。加入一个未分类实现或一条新增逆向边应使检查失败；嵌套派发沿用同一结果类型。 | [方向检查](../../backend/tests/unit/test_kernel_structure.py) · [步内派发](../../backend/tests/unit/test_tool_runtime_loop.py) |
| S3 · 步骤结束、重试及接管 | 运行多步回合，在冻结后追加事件或中断首次尝试；下一次派发复查历史，旧步材料不会泄入新步，结算仅提交一次。记录迁移前后槽位及字段归属，与默认和内部回放比较。 | [请求重试](../../backend/tests/unit/test_agent_loop_retry.py) · [双配置回放](../../backend/tests/replay/test_replay.py) |

每批运行对应定向测试。涉及内核的批次另跑 `make check-kernel`。跨批最终用同一份旧 Skill 和一笔切换默认供应商前创建的作业，验证新请求可选另一平台、旧请求可恢复、提交结果未知时不会自动再次付费。供应商替身可完成此项分支验收。发布联调单独记录环境与结果。

## 交付与文档去向

每批以可独立回退的改动交付，在本页记录验证环境和结果，提交后补入提交号。沿用旧幂等键、路由指纹、供应商句柄及资产 ID。发现重复提交、跨会话读取、旧作业无法认回或回放权限扩大时，回退该批实现，按原记录核对在途任务。逐批记录进展及跨批验收结果。本地分支的完成状态与实际部署分别登记。

实施后把媒体调用与恢复契约写入[媒体手册](../media.md)，Light 的回执消费写入[Light 手册](../LIGHT_MODE_BACKEND.md)，工具注册和 Skill 资源归属分别更新到[插件接口](../kernel-refactor/plugin-interfaces.md)和[Skill 生命周期](../SKILL_PROVIDER_LIFECYCLE.md)。在[计划状态索引](../README.md#计划状态)区分分支验收、待决事项和实际发布。


## 实施与验收记录

2026-11-30 在 `v2` 实施。设计基线为 `e84b891f`，完整计划提交为 `7da094bc`。以下结果属于分支验收。供应商和对象存储使用替身，任务、回执、资产及计费断言使用测试环境。生产操作仅限读取 gw2 当前生效的灰度配置。

| 批次 | 提交与分支验收结果 |
|---|---|
| A1 | `485fe4bb`。批量超时、付费计数、准入和派发共用冻结的名称绑定。相同工具的别名与规范名得到相同超时，超过付费计数上限时整批零提交。 |
| A2 | `0951fe08`。目录指令与正文在同一文件后端读取，检查工作区根、规范路径和权限。用两个独立回合及并发读取验证去重，显式部署规则仍可加载。 |
| A3 | `b53fab54`。两种 MCP 入口均把超长结果存到本步可读的会话目录。已覆盖分段还原单行 JSON、并发写入、保存失败和独立录制。 |
| 1 | `8a04fd1b`。更换成功文案仍正常提交。缺字段、假值和字符串 `"true"` 均在付费提交前停止。 |
| 2 | `10ee5a27`、`0cd92369`。作业、供应商、每日额度和口播文本比较归视频域。通过生产目录加载原有 `video-production` Skill，使用其公开工具与真实路由解析，将同一镜头分别提交到切换前的 SD2 和切换后的 Ark。HTTP 替身各收到一次提交。前台、后台均只轮询旧任务的原平台，最后取回原资产。 |
| 3 | `429270e9`。视频域一次 SQL 读取本用户、本会话的四类视频状态。资产域提供可交付 ID。Light 声明按钮唯一工具和附件引用方式，缺少权限的工具继续排除。 |
| 4 | `4acd5056`。图片插件提供工具与恢复器。冷启动进程按原句柄对账，重复恢复只下载、上传和计费一次。即时与异步供应商均有覆盖。 |
| 5 | `ebe5f904`。两份执行图原样随适配器发布。已安装 wheel 移除 Skill 指南后仍能读取两图，旧视频导入入口的 17 个符号保持兼容。 |
| P1 | `6a64703a`。Assistant 拥有计划复核、预算提示和工具授权。请求构造与重试沿用原复核时点，业务拒绝先于通用权限提问。 |
| 6 | `9a1bb837`。模型与压缩读取同一窗口计算，保留压缩模块旧入口并移除一条内部逆向导入。 |
| 7 | `1ddefa55`。全部工作区使用插件声明。已移除内核静态表、重复触发器及旧开关，预算沿用规划时的注册表快照。见下段的升级与验证记录。 |
| S1 | `4acd5056`、`8f2124dd`。图片、热点、发布和自动营销拥有各自的工具目录。默认工具顺序以及分别停用这四项时其余工具的顺序均已验证。平台版本切换、失败回退和在途调用保护由平台加载器与注册表协作。 |
| S2 | `03ec1574`。31 个顶层实现及全部 5 个一级子包均已登记层级，含包初始化文件。嵌套派发和 hooks 共用结果类型。目前记录 6 条内部逆向边，其中 2 条沿用、4 条由扩大覆盖后显现，已移除原模型窗口逆向边。 |
| S3 | `26ba70a6`。单步请求持有 16 个字段、单步结算持有 8 个字段。`_Run` 从 128 个槽位降到 105 个，供应商尝试仍有 17 个。多步、重试、早退与终态回归均通过。 |

### 全部工作区统一使用插件声明

首次验收时，gw2 的旧程序仅对 4 个工作区开启插件规则。随后确定新版统一替换全部工作区的实现。新版根据已安装工具包的 `intent_packs()` 决定本步预加载哪些工具，预算使用同一步保存的规则及顺序。自定义和 MCP 工具继续遵守发现和权限流程。未声明或声明失败的插件不贡献预加载项，其他插件照常参与。[意图路由](../../backend/agent/tools/exposure.py) · [预算排序](../../backend/agent/tools/exposure_budget.py) · [工具包声明](../../backend/tool/catalogs/domain_packs.py)

升级时可直接读取带旧 `domain_intent_packs` 布尔值、名单或环境覆盖的配置，这些值对预加载均无效。共享工作区名单仍作用于其他独立开关，包括 `resident_tool_promotion`。这项决定已在 v2 代码中生效，生产环境以实际替换的版本为准。[配置兼容](../../backend/tests/unit/test_agent_tuning_config.py) · [路由覆盖](../../backend/tests/unit/test_domain_intent_packs.py)

本次退役验收使用当前代码和既有回放样本。意图、常驻工具和产品入口的 192 项定向测试通过，配置回归 40 项通过，`make check-kernel` 44 项通过。默认与内部配置回放均与仓库样本一致。三项受控行为评测（菜单评审、代码修复、定时差评汇总）在默认配置和其余 13 个内部开关开启时各完成 3/3。默认配置下逐任务工具序列和指标与退役前两条路径的受控基线一致。[回放](../../backend/tests/replay/test_replay.py) · [行为评测说明](../kernel-refactor/eval-set.md)

### 整合验证

| 环境与范围 | 结果 |
|---|---|
| `make check-kernel`，含两套配置的回放、每轮 SQL 预算、执行空间和分层检查 | 44 项通过。内核上层导入从 41 降到 37，其中执行与扩展 24、平台服务 9、产品 4。17 处已有保护性绑定和围栏按原决定保留。 |
| 回合、Assistant、Inbox、上下文窗口、工具装配与暴露策略 | 一次整合运行 18 个文件、448 项通过。另跑 Light 按钮、工具名清单和意图开关 85 项通过。 |
| 工具与媒体定向回归 | 批量绑定、目录指令和 MCP 相关测试 159 项通过。视频与 Light 组合 35 个文件、763 项通过。图片、平台换代、账本与插件结构另一次组合 124 项通过。最后的原有 Skill、视频、Light 和 wheel 组合 144 项通过。不同组合有重叠。 |
| 已安装 wheel 和实际数据库 | 独立 wheel 安装检查通过。临时 PostgreSQL 18.6 实例的视频提交与拒绝归属回归 14 项通过。 |
| 退役前的受控行为基线 | 默认与插件配置各跑一次菜单评审、代码修复、定时差评汇总。两组均完成 3/3，逐任务工具序列和指标相同。平均步骤加提问 3.67、平均每步 0.90 次工具调用、格式错误 0。使用 `--fake-model`，未执行线上付费生成。 |


### 媒体模型能力查询与预检验收

以合并后的 `v2@6bd7fac5` 为基线。图片工具增加模型目录、只读预检和 `expected_model`；视频工具可只展开当前会话模型，目录按部署声明、产品档位和供应商协议共同限制可选参数。批量调用只对实际出图计数。图片制作 Skill 使用运行时查询获取参数，菜单 Skill 保留版式所需的尺寸建议。[媒体手册](../media.md) · [查询、预检与换模型回归](../../backend/tests/unit/test_media_capability_discovery.py) · [批量准入回归](../../backend/tests/unit/test_batch_parallel_safety.py)

2026-11-30 在 v2 工作树完成 582 项定向测试与 45 项内核检查。复用主仓库虚拟环境，并在禁用外部网络、使用内存数据库的进程中读取主仓库配置。两个图片通道完成预检，视频目录识别三个已配置模型，按当前选择查询只返回一个。两组 question 回放共四个请求只更新了视频工具查询范围的参数和说明。供应商线上可用性和真实付费出片需独立验证。
