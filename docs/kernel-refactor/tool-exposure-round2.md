# 第二轮：工具暴露与 Skill 注册表（B3、B4、B5，2026-11-29）

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 6、7、19、21 节（B 表），`docs/TOOL_SCHEMA_DEFERRED_LOADING_PLAN.md`（2.3、2.4、4.4–4.6、5.2）。四个新开关都在 `core/config.py` 的 `AgentTuningConfig`，默认关，可按工作区名单打开；开关全关时模型请求逐字不变（`make check-kernel` 通过）。

## 做了什么

| 项 | 开关 | 改了什么 | 在哪里 |
|---|---|---|---|
| B3 | `domain_intent_packs` | 意图包由领域包通过 `ToolPack.intent_packs()` 声明；内核只留机制：去掉知识加载指令后的路由输入、表内顺序、预算优先级、只预加载平台面内置工具。开关关时用内核原表（已改写成同一个 `IntentPackTable`），两份由一致性测试锁住，开关全开后删原表 | `agent/intent_packs.py`，`tool/domain_packs.py`，`video/tool_pack.py`，`main.py` |
| B4 | `batch_tool_fetch` | `capability_search` 的描述改为"一次按名字取全部需要的工具"；按名字请求时每个名字一行作答，按请求顺序揭示下一步预算装得下的那些，说明哪些没装下、哪些已可直接调用；未知、被拒、隐藏的名字只计数、措辞相同，不回显 | `tool/capability_search.py`，`agent/tool_resolution.py` |
| B4 | `resident_tool_promotion` | 领域包声明常驻候选（`ToolPack.resident_candidates()`：web_search、web_fetch、cron，按评测调用次数排）；预算器在其他选择之后才考虑它们，只在"常驻定义 + A3 清单 + 已升常驻"不超过 2.4 万、整次请求不超过 3.2 万时保留 | `agent/tool_exposure.py`，`agent/tool_exposure_budget.py` |
| B5 | `unified_skill_registry` | 一条覆盖规则：内置名保留（平台层最先），其余 项目 > 用户（个人库先于容器）> 宿主机全局；层内沿用旧顺序。注册表按规则分开缓存和 LKG；`skill`、`skill_search` 和加载读同一份快照 | `skill/precedence.py`，`skill/provider.py`，`tool/skill_tool.py` |
| B5 | 无（不改模型可见内容） | Action Server 按 stat 签名复用 Skill 包摘要，不再每次全量读文件做哈希 | `container/action_server.py` |

## 定下来的事

- **覆盖规则选"内置名保留"**。核对的三处：注册表里内置副本靠项目作用域、没有项目时靠 provider id 的字母序赢过用户副本；`docs/SKILL_PROVIDER_LIFECYCLE.md` 写的是四个提供方、内置排最后；应用的 Skill 页面是容器胜出。第 7 节建议 7 要求保留内置名，生产上 Agent 实际也是内置胜出，所以统一规则取这个结果并写明。它和旧规则只在"项目目录里的 Skill 和内置同名"时不同，生产上宿主机项目提供方恒为空，Agent 侧没有可见差异。文档表已按代码改正。
- **领域包的语义逐条复刻原表**，包括"一个工具属于多个被触发的包时归到表里靠后的那个"（`order`）和预算优先级（`precedence`）。唯一收紧：领域表只预加载 `source == "builtin"` 的平台面工具，原表只查平面。
- **批量取回不回显不可用的名字**，和原来"未知名字不出现在输出里"的约束一致。
- **升常驻单独计数**：`ExposureBudgetResult.promoted_chars`，不并进 `resident_chars`，所以不会新增预算告警。
- **摘要复用用 git 的 "racy" 规则**：只有全部文件都早于两秒前修改时才记住签名，同一时间刻度里的等长修改下一次请求仍会重读；记住的摘要十分钟过期。`OPENBOX_SKILL_DIGEST_MEMO=0` 可关。

## 数字

build agent，真实注册表，`resident_hard_chars` 2.4 万，`active_hard_chars` 3.2 万。

| 场景 | 常驻 | 空任务可见 | 视频任务可见 | 定时任务可见 | 查资料任务可见 |
|---|---|---|---|---|---|
| 记忆开（生产），开关全关 | 25,273 | 25,273 | 31,197 | 26,895 | 28,069 |
| 记忆开，B3–B5 全开 | 25,273（升常驻 0） | 25,273 | 31,197 | 26,895 | 28,069 |
| 记忆开，B3–B5 + A3 | 25,273 + 清单 809 | 同上 | 同上 | 同上 | 同上 |
| 记忆关，开关全关 | 16,263 | 16,263 | 27,638 | 17,885 | 19,059 |
| 记忆关，B3–B5 全开 | 16,263，升常驻 4,418 | 20,681 | 30,434（cron 没升，否则超 3.2 万） | 20,681 | 20,681 |
| 记忆关，B3–B5 + A3 | 16,263 + 清单 3,425，升常驻 2,796 | 19,059 | 30,434 | 20,681 | 20,681 |

- `batch_tool_fetch` 打开时 `capability_search` 的定义从 578 字符变成 734 字符（常驻，每次请求都带）。
- 内核对上层的 import：跨包 254 条、总 296 条，前后不变。意图包表本身没有 import；import 在工具注册（`tool/registry.py` 引入各领域工具，42 条）和 Skill 接线（`agent/tool_resolution.py` 6 条、`agent/deferred_tools.py` 1 条）。
- `--fake-model` 评测（24 个任务各一遍）：开关全关 2.92 步、20,314 token；四个新开关全开 2.92 步、20,307 token，工具序列逐题相同，只有四道商家题 `capability_search` 的结果变短。

## 没做的，和原因

| 事项 | 原因 |
|---|---|
| 删内核原表 | 等 `domain_intent_packs` 全部放开 |
| 降低内核 import 数 | 要把领域工具的注册从 `tool/registry.py` 搬进各领域包的 `tools()`、把 Skill 接线搬出 `agent/tool_resolution.py`；前者和别的代理同时改的文件冲突，后者要新增接口，这一轮没做 |
| 视频的产品状态探测（`VideoProduction`、`VideoJob` 查询）搬进 `video/` | 要先把 `ExposureSignals` 做成可扩展的 |
| 沙箱里用户目录的同名 Skill 压过镜像内置 | Action Server 只返回合并后的结果，后端看不到被压的那份；要改 Action Server 并加能力探测 |
| 沙箱项目目录里的 Skill | 要 Action Server 新接口，按约定走能力探测，这一轮没加 |
| 执行用户模式下的摘要复用 | 每次请求起一个新的工作进程，进程内缓存帮不上；这个边界目前在云桌面上是可选的、没有迁移 |
| 升常驻在生产上起作用 | 记忆开时常驻部分已经是 25,273，超过 2.4 万；`memory_prepare` 一个就 4,877 |
| 真实模型评测 | 按要求不跑 |

## 需要别处改的

1. `agent/loop.py` 约 1670 行：`collect_exposure_signals(exposure_user, session_id=..., user_id=..., workspace_id=session.workspace_id)`。不加时 `domain_intent_packs` 和 `resident_tool_promotion` 只能整个部署打开；配了工作区名单就保持关（等于原行为）。合并时已改（在 `loop._assemble_step_tools`），见 `round2-wave1.md`。
2. `api/metadata.py` 的 `list_skills`（workspace 那一支）：把"容器胜出"的合并换成 `skill.precedence.merge_listing(container, await list_skills(), precedence=precedence_for(workspace_id))`，Skill 页面就和 Agent 用同一条规则；被内置压住的用户包会带 `shadowed_by: "builtin"` 另列一行，前端可以据此提示。合并时已改，只在该工作区打开 `unified_skill_registry` 时用；关着时仍是原来的"容器胜出"代码。
3. `agent/prompt_visibility.py`：升常驻的工具仍会出现在 A3 清单里（无害的重复）；`batch_tool_fetch` 打开时清单的表头可以改成"一次按名字取全部需要的"。
4. Action Server 的改动要按 `docs/WUYING_SANDBOX.md` 的手册发到云桌面才生效；接口和响应字节不变，新旧桌面可以并存。
