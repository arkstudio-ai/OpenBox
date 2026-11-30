# Agent 重构计划 3 · 工具执行、产品插件与内核结构

- 状态：实施中，共 14 个批次
- 负责模块：Agent、工具框架与平台加载器、Session、MCP、Assistant、Light、资产、图片与视频、Skill，以及提供工具目录的产品包
- 基于：`v2@e84b891f`，2026-11-30。前序：[已完成的内核重构计划 2](agent-kernel-refactor.md)。兼容约定：[Python 模块迁移 ADR](../decisions/0002-kernel-module-compatibility.md)。

## 现状与问题

1. **Light 读取面向模型的文案来决定是否付费提交。** 视频校验在成功、失败时都返回 `metadata["valid"]`，Light 翻拍却检查输出是否以 `valid=true` 开头。视频回复换语言或调整行序，可能让已经通过校验的镜头停在提交之前。[校验结果](../../backend/video/tools/production.py) · [翻拍提交](../../backend/light/remake.py)
2. **视频工具模块也是多个调用方的业务实现。** 后台恢复从工具模块调用私有函数定位供应商、查询作业、更新状态。Light、合成和素材分析也直接依赖工具入口。恢复已有原路由指纹核验，前台和后台必须对同一笔已付费任务得出一致结果。[作业恢复](../../backend/video/job_recovery.py) · [素材分析](../../backend/video/tools/analyze.py) · [Light 镜头生成](../../backend/light/pipeline.py)
3. **图片工具的装配依赖模块导入顺序。** 图片工具由通用内置目录注册，导入生成模块时顺带登记恢复器。同一模块还区分即时出图和 RunningHub 异步作业。副作用账本找不到恢复器时会将任务转为人工处理。[内置目录](../../backend/tool/catalogs/builtin.py) · [图片生成与恢复器](../../backend/image/tools/generate.py) · [副作用账本](../../backend/agent/effect_ledger.py)
4. **业务规则和运行资源有双重归属。** Agent 直接查询视频制作、审批和作业三张表，工具选择器内写有两个 Light 工具名。意图开关的两条路径各维护一份工具包规则。ComfyUI 从 H3 Skill 目录读两个工作流 JSON，通用 Skill 加载器也按 H3 名字拼接指南。[状态查询](../../backend/agent/tools/exposure_signals.py) · [工具选择](../../backend/agent/tools/exposure.py) · [ComfyUI](../../backend/video/providers/comfyui.py) · [Skill 加载](../../backend/skill/skill_tool.py)

5. **步内绑定和文件系统在三个真实入口仍有差异。** 同一 `image_gen` 子调用，前次本地复核中以标准名计算批量超时为 1800 秒，以供应商别名计算为 660 秒。`read` 从 `ctx.files` 读取正文，却从宿主当前目录找指令，回合结束还会清空全进程的指令去重记录。两个 MCP 工具入口都把超长结果写入 `ctx.sandbox`，当它和 `ctx.files` 指向不同后端时，返回路径可能无法读回。[批量超时](../../backend/tool/framework/batch.py) · [文件读取](../../backend/tool/builtin/read.py) · [目录指令](../../backend/session/instruction.py) · [MCP 两个写入点](../../backend/mcp/mcp_tool.py)
6. **计划 2 已经收拢工具绑定和供应商尝试，整轮和单步的其他状态仍混在一起。** 本基线的 `loop.py` 有 3,382 行，`_Run` 有 128 个槽位。通用内置目录还登记图片、发布、热点和自动营销，平台插件换代也由框架注册表协调。内部方向检查记录了 3 条逆向边，`agent/` 顶层 31 个实现模块中有 24 个尚未登记层级。一个具体例子是 `hooks` 创建 `NestedToolRuntime`，后者又导入 `hooks.ToolDispatchOutcome`。[回合状态](../../backend/agent/loop.py) · [平台注册表](../../backend/tool/framework/registry.py) · [内部方向检查](../../backend/tests/unit/test_kernel_structure.py) · [嵌套派发](../../backend/agent/tools/nested_runtime.py)

计划 2 收尾时，内核向上层的导入共 41 处。分层检查把 `db` 列为基础层，因而这项统计看不到视频和资产查表的耦合。既有 17 处工作区与快照绑定、副作用围栏和空闲前 Cron 注入继续保留，其余按调用的业务含义逐项处理。本基线曾通过工具选择、视频恢复与 ComfyUI 的 100 项定向测试，以及 `make check-kernel` 的 43 项检查。新增批次的结果在实施后另记。[逐类处置](agent-kernel-refactor.md#各批预期的上层导入) · [导入基线](../../backend/tests/unit/kernel_import_baseline.txt)

## 目标与范围

同一步内，标准名和供应商别名应获得同样的超时、预算和授权结果。正文、工作区指令和可读回的大结果应使用本步绑定的文件系统。产品包拥有工具清单与业务策略，内核负责复核时点、步内权限和事务顺序。

Agent 继续通过 `image_gen`、`video_generate` 等现有工具工作。用户在同一工作区选择模型，Light 可以直接读取校验结果、作业状态和资产 ID。增加一个提供相同能力的平台时，改动集中在对应媒体域，已有 Skill 和已提交作业都能继续使用。

沿用现有工具 ID、参数、回执、目录顺序、素材归属、计费和恢复语义。内核继续负责权限复核、租约、Inbox 事务与副作用围栏。工作限于 v2 后端及随包资源。新供应商采购、付费联调、上线放量和 main 合并各自跟踪。

## 方案与取舍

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
| 7 · 意图规则收尾 | 在批次 3 后，对照默认和内部配置下的意图命中、工具顺序、预算及可执行集合。两组回放和行为评测相符，且部署配置确认已采用插件声明时，移除旧表并处理旧开关配置。若仍有部署依赖旧语义，记录具体差异、适用工作区与重启条件，将清理标记为待决。[双路径对照](../../backend/tests/unit/test_domain_intent_packs.py) · [行为评测](../kernel-refactor/eval-set.md) |
| S1 · 产品目录与平台换代 | 图片目录随批次 4 交付，发布、热点和自动营销各自提供工具清单。将平台插件版本替换、失败回退和退役协调移入已有 `tool/platform_loader/`。框架注册表持有唯一活动映射，保留原子切换、在途保护和旧导入入口。生产内核插件继续在启动时装配。[内置清单](../../backend/tool/catalogs/builtin.py) · [换代协调](../../backend/tool/framework/registry.py) · [版本生命周期](../../backend/tool/platform_loader/lifecycle.py) |
| S2 · 依赖检查覆盖根模块 | 先把 `ToolDispatchOutcome` 放到双方可依赖的模块，解除 `hooks ↔ NestedToolRuntime` 循环，保留旧类型入口。按真实依赖方向登记剩余根模块，检查新增实现必须归层，区分新发现的历史逆向边与新增违规。批次 6 处理既有的模型窗口逆向边。[依赖检查](../../backend/tests/unit/test_kernel_structure.py) · [结果消费方](../../backend/agent/tools/nested_runtime.py) |
| S3 · 回合与单步状态 | 把本步输入、提示与历史投影归入请求材料，把本步结果与待提交内容归入结算材料，按步骤创建和释放。`_Run` 持有跨步状态，`_ProviderStep` 继续持有供应商尝试。保留 `run_loop` 入口和冻结、复查、派发、提交顺序。[回合编排](../../backend/agent/loop.py) |

先交付 A1–A3，再迁移 Light、视频及其他产品规则。批次 7 在批次 3 之后单独核实部署开关。结构整理放在产品边界明确之后，最后收拢 `_Run`。每个批次都可以独立核对调用入口和行为变化。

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
| 7 · 新旧规则判定 | 对同一输入比较显式请求、已有作业、多个工具包竞争和缺少插件等情形。逐项解释预期差异，记录旧配置去向后再决定退役。 | [意图规则](../../backend/tests/unit/test_domain_intent_packs.py) · [双配置回放](../../backend/tests/replay/test_replay.py) |
| S1 · 产品装配与平台替换 | 生产工具 ID、顺序和旧入口一致。换代前已开始的调用完成，尚未开始的旧调用受到拒绝，替换失败继续使用原版本。 | [生产装配](../../backend/tests/unit/test_kernel_plugins.py) · [平台换代](../../backend/tests/unit/test_platform_plugin_lifecycle.py) |
| S2 · 根模块分类与循环 | 逐项核对原先未登记的 24 个根模块，记录新看见的历史边。加入一个未分类实现或一条新增逆向边应使检查失败；嵌套派发沿用同一结果类型。 | [方向检查](../../backend/tests/unit/test_kernel_structure.py) · [步内派发](../../backend/tests/unit/test_tool_runtime_loop.py) |
| S3 · 步骤结束、重试及接管 | 运行多步回合，在冻结后追加事件或中断首次尝试；下一次派发复查历史，旧步材料不会泄入新步，结算仅提交一次。记录迁移前后槽位及字段归属，与默认和内部回放比较。 | [请求重试](../../backend/tests/unit/test_agent_loop_retry.py) · [双配置回放](../../backend/tests/replay/test_replay.py) |

每批运行对应定向测试。涉及内核的批次另跑 `make check-kernel`。跨批最终用同一份旧 Skill 和一笔切换默认供应商前创建的作业，验证新请求可选另一平台、旧请求可恢复、提交结果未知时不会自动再次付费。供应商替身可完成此项分支验收。发布联调单独记录环境与结果。

## 交付与文档去向

每批以可独立回退的改动交付，在本页记录验证环境和结果，提交后补入提交号。沿用旧幂等键、路由指纹、供应商句柄及资产 ID。发现重复提交、跨会话读取、旧作业无法认回或回放权限扩大时，回退该批实现，按原记录核对在途任务。逐批记录进展及跨批验收结果。若第 7 批仍待部署确认，在索引注明其状态和下一步。

实施后把媒体调用与恢复契约写入[媒体手册](../media.md)，Light 的回执消费写入[Light 手册](../LIGHT_MODE_BACKEND.md)，工具注册和 Skill 资源归属分别更新到[插件接口](../kernel-refactor/plugin-interfaces.md)和[Skill 生命周期](../SKILL_PROVIDER_LIFECYCLE.md)。在[计划状态索引](../README.md#计划状态)区分分支验收、待决事项和实际发布。
