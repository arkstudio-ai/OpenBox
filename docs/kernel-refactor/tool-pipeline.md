# 工具流水线、目录与执行空间

## 一步内共用的绑定

[工具选择](../../backend/agent/tools/resolution.py)合并代理声明的目录、已安装的 Skill 和当前快照中的 MCP 工具，再应用权限与产品范围。[ToolRuntime](../../backend/agent/tools/runtime.py) 导出本次请求的 `StepToolBinding`，含可执行 ID、执行查找表、provider 名称映射、绑定摘要与方言。直接调用和 [batch](../../backend/tool/framework/batch.py) 中的子调用使用相同范围，解析别名后再做权限检查。便携模式下一步开始时才接纳本步搜索发现的工具，回放按持久化的规范 ID 和 provider 身份重建。[真实回合回归](../../backend/tests/unit/test_tool_runtime_loop.py)

Skill 和 MCP 的目录带作用域：`tool_ids` 列出它替换的已声明工具，`scope()` 在读目录前核对调用方的作用域，`bind()` 把本步的工具绑定到这一步读到的目录。内核按能力找这类目录（实现了 `bind` 的目录），不按名字，按注册顺序绑定（MCP 在 Skill 之前），每次绑定前后都去掉被整工具拒绝的工具。Skill 生成会话权限过滤后的说明和索引，MCP 加入当前快照中的工具。延迟加载的步里，读目录的工具（`exposure` 为 `discovery` 或 `loader`）被调用时才读目录，描述取自在 `tool_ids` 里列出它的目录。Light、Assistant、视频各在产品插件注册静态工具。注册目录通过锚点保留工具在请求中的迭代顺序；编排层只消费有效定义。Light 的按钮工具必须交付与本次动作、规范工具 ID 和状态一致的回执，产品工作流才会结束回合。[Skill 目录](../../backend/skill/tool_catalog.py) · [MCP 目录](../../backend/mcp/tool_catalog.py) · [Light 工作流](../../backend/light/workflow.py)

批量调用按本步绑定解析模型传来的子调用。付费计数、运行环境准备和超时计算采用同一套参数解析规则。每个子调用先校验本地参数模型再授权，整批通过后才派发。如果授权期间工具改为独占，调度器先等待在途工具提交结果，再使用已取得的授权执行该工具。控制异常会停止派发并取消在途任务，已取得回执、未开始和结果未知分别落库；媒体工具按当前输入和持久化业务记录确认已提交的作业，接管运行可以继续核对作业。批次分别报告已返回的调用、已完成、失败、等待供应商完成和结果未知的数量。平台换代由加载器协调，注册表原子替换活动版本并保护已经开始的调用。[批量调度](../../backend/tool/framework/batch.py) · [平台换代](../../backend/tool/platform_loader/reconcile.py)

图片插件负责付费调用的计数规则和模型可见上限。生产启动校验图片目录提供的 `check_batch` 与 `batch_guidance`，独立装配的图片工具也携带同一计数规则。顶层调用和 `batch` 子调用先按本步绑定解析别名，再校验整个响应。模型查询和参数预检不占付费额度。批量子调用共用预检规则，按模型顺序发布终态，已超时的调用保留结果未知标记。[图片策略](../../backend/image/batch_policy.py) · [批量回归](../../backend/tests/unit/test_batch_parallel_safety.py)

`read` 在本步的 `ctx.files` 上查找所读文件的目录指令，向上止于工作区根，读取记录按回合、消息及文件后端隔离。部署显式配置的指令仍由服务端加载。路径无效和读取失败都是失败的调用。[目录指令](../../backend/session/instruction.py)

MCP 的普通工具、`mcp_call_tool` 和 `mcp_read_resource` 都由 `define_tool` 定义，只提供三样：参数模型、权限目标（规范 ID 和发出的参数，另带旧名字作别名），以及把结果渲染成文本的函数（工具结果是原样的 JSON，资源只取正文字段）。校验、授权、限长和溢出文件都走下文的统一流程：超长结果按 `bound_tool_output` 截断，开关 `agent_tuning.tool_output_overflow_in_sandbox` 打开时整份写成会话目录里的 `tool_<ULID>.txt`，由同一处定期清理；不再写入的会话，其目录由同一沙箱上其他会话的清理一并处理。调用超时、服务端失败和没有沙箱都是失败的调用；运行被撤销、租约丢失或阶段拒绝时，异常原样抛出。[MCP 工具](../../backend/mcp/mcp_tool.py) · [MCP 回归](../../backend/tests/unit/test_mcp_security.py)

### 同一响应中的调用边界

显式 `batch` 接受 1 至 25 个独立子调用。派发前逐项校验参数，再检查外层权限，以及 MCP 实际工具按规范 ID 和规范化参数所需的权限。任一项被拒时，新子调用的派发次数为零。工具体使用校验后的参数，动态 MCP 在发送前仍核对当前发现凭据。每个调用只授权这一次，工具体内不再授权。工具声明中的对象数组和本地引用按服务端契约向模型公布。外部服务在派发后仍可能失败，批次按子调用保存和返回结果。[MCP 回归](../../backend/tests/unit/test_mcp_security.py) · [事件回归](../../backend/tests/unit/test_tool_pipeline.py)

持久化批次在执行守卫和预算准入通过后才写入 `running`，然后发布 `tool.running` 并交给工具执行。中断时，恢复代码用 `recovery_code=tool_not_started` 标记已证明未派发的位置，下次接管仍需重新授权。可能已经派发的位置继续核对业务回执。已有结果和结果未知的位置都不会再次提交。已发布运行事件的子调用，在当前代次仍有效时按实际回执发布完成或错误事件。[中断与恢复回归](../../backend/tests/unit/test_tool_pipeline.py) · [付费回执回归](../../backend/tests/unit/test_image_batch_recovery.py)

模型在一个响应中原生发出的多个独立调用，各自校验和提交。一个调用参数无效时，另一个有效调用仍可成功。要在本地参数全部通过后才开始一组操作，使用显式 `batch`。后一个操作依赖前一个的结果时，分步调用。[原生调度回归](../../backend/tests/unit/test_processor_tool_concurrency.py)

恢复已持久化的图片批次时，调度器按原用户、会话、消息和父调用定位子调用，再核对工具、位置及输入。已经返回的回执沿用原结果，运行中或结果未知的条目通过已有业务记录对账。图片上限收紧时，仅待派发的条目进入本次限额计算。相同位置的输入发生变化会报冲突。[图片批次恢复回归](../../backend/tests/unit/test_image_batch_recovery.py)

显式 `batch` 只经持久化调度执行，每批只检查一次子项；没有持久化调度的调用（没有会话或消息）得到「Batch unavailable」。模型整条回复的限额仍在响应层计算。恢复时沿用已保存的回执，按当前规则检查新增位置。原生工具执行中遇到任务暂停时，处理器先按当前运行代次保存错误卡，再为同一调用发布一次 `tool.error`。尚未发布 `tool.running` 的位置只保存卡片；等待用户回答由提问流程接管。轨迹中每个子调用以自己的卡片 ID 为 `call_id`，`parent_call_id` 指向 batch 调用；子调用不带 batch 的供应商调用 ID，batch 自身的轨迹上下文保持不变。[批次入口](../../backend/tool/framework/batch.py) · [持久化调度](../../backend/agent/tools/nested_runtime.py) · [原生暂停回归](../../backend/tests/unit/test_processor_tool_concurrency.py) · [子调用轨迹回归](../../backend/tests/unit/test_batch_parallel_safety.py)

MCP 的目录模块按沙箱作用域和目录版本缓存规范工具标识、搜索索引与参数模型。目录过滤和每次调用的授权用同一条规则（`agent.tools.permission.aliased_rules`）：规则既可写规范 ID，也可写旧名字；几个工具共用的旧名字只认 deny 和通配规则。搜索后调用在校验参数时就核对该作用域中的发现记录，未发现的调用不会询问任何人。[目录和缓存](../../backend/mcp/catalogue.py) · [工具执行](../../backend/mcp/mcp_tool.py)

## 审批和实际执行

工具调用选择一次 `BoundExecutionSpace`。路径检查、读取、写入、修改时间和补丁使用同一文件后端。命令执行、输出流、取消和终止使用绑定的进程后端。物理桌面通过沙箱插件提供对应适配器，继续记录路径探测、资源与运行围栏；测试可绑定本地或内存实现且无需云桌面。除 `computer` 操作它准备好的物理桌面外，工具的命令都经 `ctx.processes` 执行。[执行空间](../../backend/agent/execution_space.py) · [沙箱插件](../../backend/sandbox/plugin.py) · [执行空间守卫](../../backend/tests/unit/test_kernel_execution_space.py)

执行空间由提供者 `ExecutionSpaceProvider`（`KernelExtensions.set_execution_space`，生产注册沙箱）打开、准备、收尾和释放，内核不导入沙箱模块。运行开始时 `open` 带上会话打开空间：沙箱先核对订阅，取客户端时不准备目录，池桌面仍在完成分配时拒绝。打开失败由 `refusal` 读成 `SpaceRefusal`（代码、说明、证据、能否重试），运行继续普通对话，证据记为本次运行的沙箱错误，本步指令说明沙箱不可用；工具执行中抛出的同类异常以同一说明结束该调用。读不出拒绝的异常照旧：资源准备被拒记为 `RESOURCE_PREPARATION_UNAVAILABLE`，其余原样抛出。第一个用到空间的步骤之前 `prepare` 准备会话目录。回合正常完成后 `finish` 收尾（沙箱释放托管缓存），失败只记日志，保留缓存。Inbox 和附件补投经 `transfer` 把附件放入空间，失败时抛 `AssetDeliveryError`。删除会话时 `release` 释放空间。快照、回退在调用方没给空间时也经 `open` 取得，空间的 `bounded_snapshots` 为真时（沙箱开着托管缓存）只存有上限的代码快照；其余空间的默认存储每天在一次快照的请求里清理超过回退期（`snapshot.REVERT_WINDOW_DAYS`，7 天）且不再被引用的对象，回退只能回到这段时间内的快照。工具的文件和进程服务由 `files(ctx)`、`processes(ctx)` 给出。沙箱给出窄适配器 `SpaceFiles`、`SpaceProcesses`，只有 `FileSystem`、`ProcessRunner` 的方法，从工具拿不到客户端的其他方法；真实客户端的文件系统 `SandboxFiles` 另带桌面读取要过的两道围栏（权限路径探测、读取时的目录指令），仍由客户端自己执行。路径探测、目录指令、沙箱不可用时的拒绝、溢出文件的写入与清理和浏览器准备都要知道调用在哪个空间运行，它们比较 `space_of(服务)` 与 `ctx.sandbox`：包着本次沙箱的适配器算作沙箱，其他空间无论是否包装都不算。还在直接调用客户端的只有 `computer` 的两处，登记在 `test_kernel_execution_space.py` 的 `_LEGACY`。没有注册提供者时运行没有空间，附件投递失败。[提供者分派](../../backend/agent/extensions/spaces.py) · [拒绝与运行开始](../../backend/tests/unit/test_execution_space.py) · [适配器背后的空间](../../backend/tests/unit/test_execution_space_adapters.py) · [桌面分配中的运行](../../backend/tests/unit/test_desktop_activation.py)

每个工具调用（顶层、`batch` 和 `browser_action` 的子调用）都由 [ToolHooks](../../backend/agent/hooks.py) 按同一顺序执行：

| 顺序 | 阶段 | 位置 |
|---|---|---|
| 1 | `tool.before`、提问跳过、桌面准备 | `prepare_execute` |
| 2 | 按工具定义的参数模型校验（含修复）；失败即结束，不询问、不发布 `TOOL_RUNNING` | `prepare_execute` |
| 3 | 授权：工具本身，以及委托参数的实际目标（`DelegatedToolArguments.permission_target` 和 `permission_aliases`），用校验后的参数各一次 | `prepare_execute` |
| 4 | 再次 `tool.before`，运行围栏、提问跳过之后 `tool.admit` | `dispatch_execute` |
| 5 | `TOOL_RUNNING`、`tool.started`（记录校验后的参数）、工具体计时开始 | `dispatch_execute` |
| 6 | `tool.around` 包住的工具体 | `dispatch_execute` |
| 7 | `tool.output` 记录限长前的结果，然后 `bound_tool_output` 限长并写入 `duration` | `dispatch_execute` |
| 8 | `TOOL_COMPLETED` 或 `TOOL_ERROR`：结果带 `error` 或 `blocked` 即为失败 | `finalize_execute` |

插件经 `ToolHook`（`add_tool_hook`）参与工具调用，每个方法可选，各是一个有序的钩子。没有 `db` 参数，都不在调用方事务里执行；异常原样到调用方、拒绝这次调用，按插件的结局分类决定对运行的影响，结局为 ABORT 或 END_TURN 的由通用捕获处原样抛出（`stops_tool_call`）。

| 钩子 | 方法 | 时机与顺序 | 生产实现（按顺序） |
|---|---|---|---|
| `tool.before` | `before(call)` | 第 1 步和第 4 步开头各一次，先问挂起检查的 `HoldPoint.TOOL`，再按注册顺序；只能拒绝 | 挂起检查 `assistant.scheduling`；`assistant.budget`（回合预算用尽即拒绝） |
| `tool.admit` | `admit(call)` | 第 4 步，运行围栏和提问跳过之后、工具体计时开始之前，一次；按注册顺序 | `assistant.budget`（计一次工具调用）；行为评测另加 `eval.external_actions` |
| `tool.around` | `around(call, proceed)` 与 `order` | 第 6 步包住工具体，`order` 小的在外，同序按注册顺序 | `sandbox.resource_scope`（100，资源围栏）→ `assistant.budget`（200，回合截止时间） |
| `tool.restrict` | `restrict(parts)`、`admits(mode, tool_id, arguments=None)`、`instruction(mode)`、`refusal(mode)` | 本步工具集只留 `admits` 放行的工具，本步消息带 `instruction`；处理器准备调用时、授权之前逐个问 `admits`，拒绝的调用以 `refusal` 的标题、文字和失败代码结束 | `assistant.review_repair`、`assistant.task_recovery` |

这四个钩子由 2026-12 合并的四个接口而来（`ToolGuard`、`ToolAdmission`、`ToolWrapper`、`ToolRestriction`），助理原来单独注册的 Task 挂起守卫并入挂起检查的 `HoldPoint.TOOL`，阶段的 `propagates` 声明由结局分类取代。各实现的顺序和失败策略不变。[钩子定义](../../backend/agent/extensions/contracts.py) · [分发](../../backend/agent/extensions/tools.py)

`define_tool` 只提供工具体：调度器把校验后的参数经 `staged_tool_call` 交给它。延迟目录和 Light 的包装器把原始参数转交给内层工具时，内层不再记录 `tool.started`、不再限长；内层的参数模型不同时只重新校验。没有调度器的直接调用（测试、工具体自己发起的调用）由 `define_tool` 自己走第 2、4 至 7 步，委托参数经 `ctx._authorize_tool` 授权。[工具框架](../../backend/tool/framework/tool.py) · [流水线回归](../../backend/tests/unit/test_tool_pipeline.py)

内核不按工具 ID 分支，读的是工具定义上的声明（`ToolInfo`，与定义写在一起）。第 3 步规则匹配的对象来自 `permission_subjects`：目标、检查所用的权限名（编辑类共用 `edit`，`grep`、`glob` 另查 `read`）、先在工具自身权限名下检查的选择参数，以及调用要碰的路径。调用有执行空间时，这些路径先在该空间解析，规范路径的几种写法一并参与匹配，符号链接藏不住目标。没有声明的工具整体对 `*` 匹配；参数里有 `file_path` 或 `path` 却不声明的工具在构造时就被拒绝，否则 `.env` 之类的按路径规则永远不会生效。`view_image`、`share_file` 从 2026-12 起按文件路径匹配，此前是 `*`。其余声明：`interaction`（会弹出提问或审批卡片的调用，其他提问等待时仍可运行）、`persisted_metadata`（结果元数据里随调用保存的该工具的键；结局与重试状态的键对所有工具保留，见 `KERNEL_RESULT_METADATA`）、`needs_nested_runtime`（子调用走持久化调度）、`desktop_input`（物理桌面先准备输入再审批），以及暴露类别、是否列入提示词和伴随工具（`companions`，调用时必须在同一请求里的工具，如 `browser_action` 的 `bash`、`view_image`：请求或本轮复用该工具时一并加入可用的伴随工具，预算放不下伴随工具时该工具也改为可发现，原因记为 `companions_unavailable`），以及 `agents`（除 [Agent 定义](../../backend/agent/agent.py)自己列出的平台工具外，还有哪些内置 Agent 提供它，按注册顺序排在列出的工具之后；产品和记忆工具都这样声明，内核不列它们的 ID）和 `build_only`（只有 build 提供：配置定义的 Agent 默认复制 build 的工具时去掉它，子 Agent 也不能被委派它，因为这类 Agent 可能在 Task 下运行；配置里显式的 `tools` 仍可列入）。只有内置注册（`source` 为 `builtin`）的工具的 `agents` 生效，平台插件不能把自己加进内置 Agent。查不到本步定义时，按注册表和已安装目录的定义判断。[权限主体](../../backend/tool/framework/permission_subjects.py) · [各工具族的匹配对象](../../backend/tests/unit/test_permission_subjects.py)

确认卡片上的「始终允许」只在会话所属的项目、同类执行空间内生效，授权行写入 `permission_rules.project_id` 和 `execution_space_kind`。执行空间类型由 `execution_space_kind(ctx)` 每次调用算一次：已登记的执行空间用可选的 `kind(ctx)` 给出，沙箱插件对绑定用户云电脑的客户端（带 `desktop_id`）给 `desktop`，其余给 `sandbox`；调用既没有文件系统也没有进程执行器时是 `none`。普通询问记住整个工具；询问的目标含 `.env`、`.ssh` 或 credentials 时只记住这次的确切目标，目标含 `*` 时不记住。Assistant Task 的审批按同样的范围、同样的模式保存：项目取 Task 的项目，执行空间类型在登记请求时冻结。卡片按这三种情况说明范围，会话与 Task 的卡片文案相同。此前保存的授权照旧生效：无项目的在所有项目生效，无执行空间类型的在其项目的所有类型生效。[授权记录](../../backend/permission/permission.py) · [记住什么](../../backend/agent/tools/permission.py) · [执行空间类型](../../backend/agent/execution_space.py) · [回归](../../backend/tests/unit/test_permission_monotonic.py) · [Task 审批](../../backend/tests/unit/test_assistant_permissions.py)

`read_file` 是给模型看的显示投影：带行号，每行截到 2,000 字符，无法解码的字节变成替换字符。`edit`、`multiedit`、`apply_patch` 改用 `read_text` 取得文件原文，改完整体写回，CRLF 文件保持 CRLF。Action Server 的 `/read_text` 拒绝非 UTF-8 和超过 10 MiB 的文件；含 NUL 的文件由工具按二进制拒绝。没有这个路由的旧镜像上，客户端退回显示读取，只要出现被截断的行、行数达到上限或替换字符就拒绝编辑，文件保持不变。[Action Server](../../container/action_server.py) · [精确读取](../../backend/sandbox/client.py) · [编辑回归](../../backend/tests/unit/test_edit_tools_exact_text.py)

`edit`、`multiedit` 依次用九种策略定位 `old_string`，匹配在工作线程中进行，不占用事件循环。空的 `old_string` 只能写入空文件，文件有内容时返回错误。按首末行定位的近似匹配，只在两行之间的内容与 `old_string` 中间几行的相似度达到 0.5 时替换，候选块多到比较量超出预算时按未找到处理。[编辑匹配回归](../../backend/tests/unit/test_edit_matching.py)

`apply_patch` 写入之前先核对全部目标：更新和删除的文件必须存在，更新的文件必须是文本，每个补丁块按上下文行和 `-` 行在文件中定位。没有 `@@` 定位行的补丁块必须恰好匹配一处；带定位行的取该行之后的第一处。任何一项不通过就返回错误，一个文件都不写。同一补丁里对同一路径的后续操作看到前面操作的结果。[补丁回归](../../backend/tests/unit/test_apply_patch.py)

`read` 记下文件的修改时间。之后 `edit`、`multiedit`、`write` 发现文件已被改过时照常写入，在结果里提醒重读，不拒绝；工具描述按此说明。这份记录只在当前进程内，按最近使用保留 512 个会话、每个会话 1,024 个路径，多 worker 时提醒取决于先前的 `read` 落在哪个进程。[修改时间](../../backend/tool/framework/filetime.py)

新增平台工具通过[加载器](../../backend/tool/platform_loader/)接入；产品工具在各自的包中维护定义。[生产装配](../../backend/kernel_plugins.py)

## 2026-11-29 的迁移记录


> 2026-12 起本节的守卫、准入、包装和工具限制合并为 `ToolHook` 的四个钩子，现行接口见上文「审批和实际执行」，`propagates` 和 `tool_control_exceptions()` 已删除。
>
> 2026-11-29 第二次审查之后的改动：工具阶段现在每次调用只跑一次，通用捕获处还会原样抛出结局为 ABORT 或 END_TURN 的异常。细节见 `docs/KERNEL_DSH_COMPARISON_20261128.md` 第 29 节，本文其余部分是当时的记录。2026-12-08 起校验和限长也由调度器负责，现行顺序见上文「审批和实际执行」；下表第 1、4、7 行只描述直接调用。

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 6、8 节，第 10 节"其余几个内核接口"里的三项（工具流水线的三个阶段和守卫；文件和进程两个执行接口；提问续跑的注册表），第 16 节。接口都在 `agent/extensions.py`（执行空间在 `agent/execution_space.py`），注册都在入口 `main._build_kernel_extensions`，测试用的同一套在 `tests/conftest.py`。

这一轮不改行为：顺序、事务和 SQL 都和改动前一样，`make check-kernel` 的 SQL 条数和回放逐字节不变。

## 1. 工具流水线

`define_tool` 包装器原来直接 import `assistant.scheduling`、`assistant.budget`、`sandbox.resource_operation`。现在它只做校验和内核自己的几步，其余按阶段调用注册表：

| 顺序 | 阶段 | 接口 | 内核调用点 | 现在注册的（按顺序） |
|---|---|---|---|---|
| 1 | 沙箱不可用、参数校验、`tool.started` | 内核 | `define_tool` | — |
| 2 | 守卫（只能拒绝） | `ToolGuard.check(ctx)` | `ToolContext.assert_dispatch_allowed()` → `check_tool_guards` | `assistant.scheduling`（Task 挂起，`require_runnable`）、`assistant.budget`（回合预算，`check_tool`） |
| 3 | 准入（pre-execute） | `ToolAdmission.admit(call)` | `admit_tool_call` | `assistant.budget`（计一次工具调用，`admit_tool`） |
| 4 | 工具体计时开始、`retain_full_output` | 内核 | `define_tool` | — |
| 5 | 包住工具体（execute） | `ToolWrapper.wrap(call, proceed)`，`order` 小的在外 | `run_tool_call` | `sandbox.resource_scope`（100，资源围栏）→ `assistant.budget.deadline`（200，回合截止时间）→ 工具体 |
| 6 | 录制输出、截断 | 内核 | `define_tool` | — |

- `ToolCall` 是一次调用的只读描述：`tool_id`、模型发来的原始 `args`、`ctx`、`part_id`。
- 守卫、准入按注册顺序；包装按 `order`，同序按注册顺序。名字重复报错，注册表装好后封口。
- 失败策略：阶段抛出的异常原样到调用方，从不当作放行。工具体之后的收尾接口（`ToolFinisher`）一直没有实现者，2026-12 删除；需要看结果的插件用包装。
- 事务：现在注册的五个阶段都自开事务（和改动前一样），没有一个在调用方事务里；它们的签名里也没有 `db`。
- 控制异常：阶段可以声明 `propagates`（它拒绝时抛的异常类型）。`tool_control_exceptions()` 返回已注册阶段声明的全部类型，通用捕获处据此原样抛出，不变成工具报错文字。`tool/batch.py` 已经改用它（原来直接 import 助理的两个异常类型）。
- 内核自己的运行栅栏 `ToolContext.assert_run_current()`（`question.runtime.assert_current`）不是阶段：`question` 是内核包，这道栅栏不能因为少注册一个插件就消失。
- 不注册任何插件时，`define_tool` 只做第 1、4、6 步。
- 顺序由 `tests/unit/test_tool_pipeline.py` 钉住；同一个顺序测试（把截止时间换成原来的 `run_tool_body`）在 `main@75b6af0f` 上也通过。

**`agent/hooks.py` 还在直接调用同样的函数**（它不在这一轮的改动范围里）。用上这些接口的改法，行为不变（合并时已按此改，见 `4bb0d546:docs/kernel-refactor/round2-wave1.md`）：

```python
# _dispatch_execute_body：准入和包装
from agent.extensions import ToolCall, admit_tool_call, run_tool_call
call = ToolCall(tool_id, args, ctx, part_id)
await admit_tool_call(call)                     # 代替 assistant.budget.admit_tool(ctx, part_id)
...
async def run_body():
    return await run_tool_call(call, lambda: prepared.execute_fn(prepared.args, ctx))
# 代替 run_tool_resource_scope(ctx, tool_id, args, lambda: run_tool_body(ctx, execute_fn, args))；
# 外层的 request_context 不动。

# 两处通用捕获（约 224 行的轨迹分类、约 526 行的原样抛出）
from agent.extensions import tool_control_exceptions
isinstance(e, (RunRevoked, LeaseLostError, *tool_control_exceptions()))

# _canonical_permission_patterns
from agent.execution_space import PathTarget    # 代替 sandbox.client.PathResolveTarget，字段相同
```

这样 `agent/hooks.py` 对上层的 import 还能再少 7 条（`assistant.budget` 3、`assistant.scheduling` 2、`sandbox.resource_operation` 1、`sandbox.client` 1）。`agent/processor.py` 按两种异常分出不同结局，这是"结局类型"的问题（`4bb0d546:docs/kernel-refactor/assistant-probe.md` 第 (ii) 节），这个接口不解决。

## 2. 内置工具目录

`tool/registry.py` 原来自己 import 42 个工具模块。现在这张表原样（同样的工具、同样的顺序、同样在 `register_builtin_tools()` 里才 import）放在 `tool/builtin_catalog.py`，由入口注册成 `ToolCatalog`。`register_builtin_tools()` 先注册各目录的工具，再注册工具包的。目录列不出工具时异常照样抛出，和原来 import 失败一样。

## 3. ToolContext 瘦身

`ToolContext` 只有内核字段，共 34 个，没有 `InitVar`，上限由[字段检查](../../backend/tests/unit/test_tool_context_fields.py)守住：调用身份 13 个（含 `chat_step`）；服务和控制 8 个（含 `sandbox`、`sandbox_error`、`_plugin_state`）；内核的每次调用状态 8 个；工具暴露 1 个；其余 4 个：`_resource_image_inputs`、`_image_input_uris`（`assistant/review_guard.py` 会读）、`_subagent_authority_snapshot`（task 工具）、`_history_view`（Skill 工具）。按"是否因产品而不同"算，还带产品色彩的是 `sandbox`/`sandbox_error`（执行空间，工具改用 `ctx.files`/`ctx.processes` 之后可以收起）和 `_image_input_uris`。

工具暴露是一个对象 `ctx.exposure`（[StepExposure](../../backend/tool/framework/step_exposure.py)）：本步的目录和发现范围、搜索计数、揭示回调、激活延迟目录的回调和原生 Tool Search 计划。本步的 `StepCatalogue` 建出并持有它（`new_exposure`），`capability_search`、`skill_search`、`mcp_find_tool` 和原生 Tool Search 都读写它。隔离执行的调用在它的 `fork()` 上计数，到结果游标处由 `merge()` 并回本步。它原来是 18 个字段，由派发器手工合并其中 3 个。

产品状态在 `_plugin_state` 里，各产品在自己的代码旁用 `plugin_state`/`set_plugin_state` 读写自己的键，内核不读：

| 键 | 读写函数 | 写入方 / 读取方 |
|---|---|---|
| `video.guided_render`、`video.output_language` | [video/tools](../../backend/video/tools/__init__.py) | Light 的工作流 / 视频工具 |
| `media.transient_output` | [assets/exposure.py](../../backend/assets/exposure.py) | Light / 出图、出视频 |
| `assistant.context` | [assistant/projection.py](../../backend/assistant/projection.py) | 助理 |
| `memory.turn`、`memory.read_budget` | [memory/read_contract.py](../../backend/memory/read_contract.py) | 记忆 |

写入一律换掉整个映射，所以 `copy.copy(ctx)` 的副本写入不会改到原上下文。运行失败时内核清空最后一步上下文的整个 `_plugin_state`，被拒的候选不会留作可复用的授权。

## 4. 提问续跑注册表

`question/continuation.py` 原来按 `continuation["kind"]` 写死分支，import 助理、记忆和桌面接管。现在：

- 内核只认 `question` 和 `plan_enter` 两种（`KERNEL_CONTINUATIONS`），其余种类由产品注册 `ContinuationHandler.apply_locked(db, session, row, answer)`，答复和拒绝都交给它。
- 答复了的 `question` 先按 `order` 交给 `AnswerInterpreter.interpret_locked`，第一个非 None 的结果生效；都不认领时用内核原来的文字。
- 卡片种类（`question/cards.py`）从注册表读；`cards.register()` 还在，只给运行时登记（测试）用。
- 哪些工具的调用能发普通提问（卡片、确认）由产品登记（`add_question_tools`），答复按 `question` 续跑。内核只列自己的 `question` 和 `plan_enter`；没登记的工具发提问会被拒绝。

| 注册 | 内容 | 谁注册 |
|---|---|---|
| 续跑种类 `plan_exit` | `assistant.plans.apply_review` + 切换 agent | `AssistantPlugin` |
| 续跑种类 `memory_proposal` | 确认、改写或拒绝记忆提议 | `MemoryPlugin` |
| 续跑种类 `memory_forget` | 用户在卡片上确认的遗忘 | `MemoryCleanup`（删除义务，不注册功能插件时也要生效） |
| 解读 100 / 200 / 300 | Task 准备的选择、放置位置、确认卡 | `AssistantPlugin` |
| 解读 400 | 桌面接管卡 | `ProductToolsPlugin`（`tool/product_plugin.py`） |
| 卡片种类 | `video_model_switch`、`light_example_pick` | `ProductToolsPlugin` |
| 提问工具 | 确认卡的 8 个工具；`example_pick`、`media_template` 和样例卡拦下的 `image_gen`、`footage_analyze`；`video_generate`；`desktop_takeover` | `AssistantPlugin`、`LightPromptPlugin`、`VideoToolPacks`、`ProductToolsPlugin` |

顺序就是原来分支的顺序。所有处理器都在锁住会话的那个事务里运行，拿到的是同一个 `db`，调用位置和原来完全一样；代码是原样搬过去的（`memory/continuations.py`、`assistant/plugin.py`、`tool/desktop_takeover.py`）。没注册的种类：拒绝时得到通用的"Question skipped"；答复时抛 `UnknownContinuation`，续跑 worker 记一行带种类名的日志，保留答案和 `resume_pending`，10 秒后重试，等认识这个种类的进程来应用（新旧进程重叠时新进程写下的种类，见[持久审批](../plans/durable-approvals.md#发布与迁移)），不把会话置为 `error`。

`question/` 里剩下的上层依赖都属于 `4bb0d546:docs/kernel-refactor/assistant-probe.md` 第 (iii) 节的"交互插件"：提问时绑定和刷新版本摘要、读时的可见性、回复的接管、应用前复核和应用后结算（`apply_guard`、`decision_for`、`finish_decision`、`emit_question_change`）、助理主会话经 Inbox 续跑，以及应用答案前在调用方事务里带锁的挂起检查（第 (i) 节的 `ANSWER_APPLY`）。这些涉及加锁顺序，验收要在 PostgreSQL 上跑锁竞争测试，这一轮没做。

## 5. 文件和进程两个执行接口

`agent/execution_space.py`：`FileSystem`（`read_file`、`read_file_if_exists`、`write_file`、`list_files`、`glob`、`grep`、`resolve_paths`）、`ProcessRunner`（`execute`、`execute_stream`、`kill_command`）、结果的结构类型和 `PathTarget`。方法名、参数和默认值和 `SandboxClient` 现有的方法逐一相同（测试逐个比对签名），所以沙箱客户端不改就符合，Action Server 协议不变。

工具通过 `ctx.files`、`ctx.processes` 取服务：注册了 `ExecutionSpace`（`KernelExtensions.set_execution_space`）就用它给的，没注册就是 `ctx.sandbox`，也就是现在每个工具在用的那个。资源围栏在沙箱客户端的传输层里，不属于接口，换别的实现要自带。（2026-12 起该接口改为 `ExecutionSpaceProvider`，还负责打开、拒绝、准备、收尾、投递附件和释放；沙箱给工具的服务也改成只有这两个接口方法的窄适配器。见上文「审批和实际执行」。）

这一轮没有改工具：用到沙箱文件和进程的都是通用工具（`bash`、`read`、`write`、`edit`、`multiedit`、`apply_patch`、`glob`、`grep`、`view_image`、`share_file`，加上 `image_gen`、`video_analyze`、`computer`、`mcp_tool`），不在这组改动的范围里。改法是把 `ctx.sandbox.<方法>` 换成 `ctx.files.<方法>` 或 `ctx.processes.<方法>`，行为不变。

## 6. 数字

| 指标 | 改动前（`main@75b6af0f`） | 本轮拆分完成时 |
|---|---|---|
| 内核对上层的 import（总数） | 296 | 237 |
| 其中跨包 | 254 | 237 |
| 其中 `tool/` 内部（registry 引工具） | 42 | 0 |
| 按层：exec+ext / memory / platform-services / products | 61 / 30 / 26 / 179 | 38 / 26 / 26 / 147 |
| `tool/` 框架文件对上层 | 49（registry 42、tool.py 4、batch.py 3） | 1（`batch.py` 对 `memory.transient_tools`，第一轮有意留在内核） |
| `question/` 对上层 | 37 | 26 |
| `ToolContext` 字段 | 57 | 34（2026-12，重构 13） |
