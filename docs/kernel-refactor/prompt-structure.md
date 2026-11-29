# 提示词结构（第二轮 B1、B2、B6，2026-11-29）

> 2026-11-29 第二次审查之后的改动：B1 补回了各家族共有的几条规则；B6 把伪造的 `<platform_context>` 转义，系统提示词在修复和助理模式下也保持稳定；A4 的 Skill 目录移出工具定义，放进提示词。细节见 `docs/KERNEL_DSH_COMPARISON_20261128.md` 第 29 节，本文其余部分是当时的记录。

依据：`docs/KERNEL_DSH_COMPARISON_20261128.md` 第 4、20、21 节（表 B 的 B1、B2、B6），第 26 节。代码在分支 `worktree-agent-a9478e47c2c3bfe7d`，从 `main@75b6af0f` 开出。

## 三个开关

都在 `core/config.py` 的 `AgentTuningConfig`，默认全关，和第一轮的开关共用 `workspaces` 名单（非空时只对名单里的工作区生效），环境变量前缀 `AGENT_TUNING_`。

| 开关 | 对应 | 打开后 | 关着时 |
|---|---|---|---|
| `unified_base_prompt` | B1 | build、plan 两个 agent 不再按模型家族选六份提示词之一，改用一份基础提示词（`agent/prompts/base.py`）加按工具生成的段落（`agent/prompts/sections.py`）；人设由产品形态的提示词段落给出（`light/persona.py`） | `get_system_prompt` 返回原来的 `PROMPT_*` 常量；人设段落什么都不输出 |
| `browser_prompt_on_demand` | B2 | 浏览器和验证码那 4,307 字符的操作手册离开基础提示词（统一版和六份旧版都适用），换成一段短的浏览器说明，只在有能操作网页的工具时出现；细节在 `dev-browser` Skill 里 | 手册原样保留 |
| `stable_prompt_prefix` | B6 | 引导制作、修复、恢复、续跑、助理汇报、简报、沙箱不可用这几类"本次运行的状态"片段，不再写进系统提示词，改为请求末尾的一条平台上下文消息（`agent/prompts/layout.py`） | `place_step_fragments` 按今天的顺序原样返回 |

`unified_base_prompt` 打开时，`relaxed_prompt`（A1）和 `consistent_prompt_rules`（A2）对 build、plan 不再起作用：统一版本身就没有 A1 去掉的规则，也满足 A2 的两条。

## B1：一份基础提示词

**基础提示词**只写三件事，2,947 字符（工具段落另计，build 约 1,500）：

- 身份：OpenBox 是在用户自己的云工作区里替用户做事的 Agent。不写"编程代理"，不写产品形态。
- 做事方式：直接做、合理假设并说明、只在确实无法继续时才问；先看有没有现成的工具或 Skill；独立的调用并行，慢的、花钱的先全部发起；一次有界的修正，失败就报告具体缺什么；路径可以是相对路径。来自 A1 放开后的 QWEN 版和 `<task_execution>` 之外的通用规则，和循环里追加的 `<task_execution>` 不重复。
- 边界：工具和 Skill 要求的确认（付费生成、发布、删除、他人账号）、删除要明确授权、不猜 URL、不泄露密钥、拒绝恶意代码、不跑破坏性和交互式命令。第 21 节"不改的部分"都保留了；验证码交给用户放在浏览器段落里。

去掉的：编程专用规则（代码规范、提交、`file_path:line_number` 引用格式，挪进专业工作台的人设）、命令行时代的简短规则和示例、六份之间相反的自主性指令、浏览器手册（B2）。

**工具段落**：每个平台内置工具自己带一两句说明，只在它属于这个 agent 的有资格集合时出现。输入和 A2、A3 一样，是静态白名单经权限过滤后的集合，不是某一步收窄后的集合，所以逐步不变。段落：文件工具与 `bash`、`skill`、`task`、`todo_write`、`question`、`cron`、`web_search`/`web_fetch`、`computer`，加浏览器段落。每段只点名自己要求的工具，测试检查提示词里点名的每个工具都在有资格集合里。产品工具（`light_*`、`video_*`、记忆工具）不在这里，由各自的包注册提示词段落。

**模型家族的差异**：只保留经过验证的补丁。现在只有一条：`system.ONE_TOOL_PER_MESSAGE_MODELS` 里的模型把"并行调用"那句换成"每条回复一个工具"。名单是空的，和 A1 一致。

**人设按产品形态**（`light/persona.py`，`LightPromptPlugin` 在 `main.py` 注册，`order = 10`）：

| 产品形态 | 怎么判定 | 人设 |
|---|---|---|
| 商家创作 | 账号的界面模式是 Light（`light.mode.ui_mode`） | 替小店老板做营销内容和日常运营，对方不是技术人员，要能直接用的成品（103 字符） |
| 专业工作台（含编程） | 其余 build、plan 会话（普通和定时） | 直接和用户一起做资料、文档表格、数据、媒体、网站和软件；软件工作的那几条规则（553 字符） |
| 个人助理 | 助理 agent | 不变。助理的提示词由 `assistant/runtime.py` 的 `ASSISTANT_PROMPT` 组装，本来就是个人助理的人设，内核不对它渲染插件段落 |

为什么放在 Light 包：界面模式（`light`/`pro`）是 Light 包定义和读写的；内核不能 import 产品包，按第 0 步的规则由产品通过提示词段落接入。人设是段落而不是基础提示词的一部分，所以基础提示词在三种形态之间逐字节相同，是共享的前缀。Task 预设（冻结的子 agent）带着自己的人设，人设段落对它不输出。

## B2：浏览器说明按需出现

`agent/prompts/sections.py` 的 `browser_section` 对 build 是 1,233 字符，有三条路由之一才出现：`browser_action`（连同它需要的 `bash`、`view_image`）、`dev-browser` Skill（`skill` 加 `bash`）、`computer`。内容按可用的工具拼：网页里的事用 `browser_action` 或加载 Skill，不要按截图坐标点；需要用户自己的登录态时先问；没有浏览器就 `open_browser`；验证码交给用户（有 `desktop_takeover` 就调用它，否则请用户自己完成）。验证码这条留在提示词里，因为模型可以不加载 Skill，直接经 `browser_action` 或桌面碰到验证码。

六份旧版在 B2 下也去掉手册；A2 没开时，`_TOOL_FIRST` 里浏览器和桌面那两行、Trinity 工具行里的 `dev-browser` 也按工具出现。

`container/dev-browser/SKILL.md` 本来就覆盖了手册的大部分（两种浏览器、浏览器自己弹的对话框、没有浏览器时、验证码），补了两段：网页里的事走页面结构而不是像素，以及需要用户自己的登录态时先问。**上线注意**：这个 Skill 装在云桌面的 `/opt/openbox/skills/dev-browser/`，经浏览器运行时修复包（`sandbox/browser_runtime.py`）下发；`RUNTIME_VERSION` 没改，已有桌面不会自动拿到新的 `SKILL.md`。打开 B2 之前按 `docs/WUYING_SANDBOX.md` 的手册同步，或在发布时一起升 `RUNTIME_VERSION`。

## B6：前缀逐步稳定

系统提示词是每个请求开头的一条消息，它一变，供应商对其后全部历史的缓存都用不上。循环在系统提示词末尾追加的片段里，下面这些描述的是"这一次运行的状态"，会在回合之间、甚至同一回合的两步之间变化：

| 片段 | 什么时候变 |
|---|---|
| 引导制作的回合指令（`light.production_form.turn_instruction`） | 每回合（prepare、render 不同，表单保存后内容不同） |
| 引导制作的 Light 片段里的表单、所选样例、当前成品 | 表单保存、成品出来时；render 的第 1 步带 `look_context` |
| 修复模式（`assistant.review_repair.instruction`） | 同一回合内，随工具结果出现、切换、消失 |
| 恢复模式（`assistant.task_recovery.instruction`） | 同上 |
| 暂停后续跑、助理的 report_only 和简报 | 每次运行（带 command_id、result_id） |
| 沙箱不可用 | 每次运行 |

打开开关后，这些片段合成一条 `<platform_context>` 消息，放在请求的最后（历史之后、步数用尽等收尾提示之前），每次请求重建、不落库，和记忆召回一样。于是系统提示词和它之后的每一条历史消息逐步不变，只有最后这一条在变。用用户角色而不是系统角色：第 4 节说过，历史中间放系统消息依赖 DeepSeek 的接口，不通用；循环里步数用尽、运行时提醒也是这样追加的。这些模式对工具的收窄在代码里执行，不依赖文字放在哪里。

记忆召回不在此列，照旧是最新用户消息前的临时前缀（9.1）。工具可见性片段和结构化输出说明仍在系统提示词的最后，原生工具搜索那条路径按位置改写可见性片段，位置不变。

**在本地跑通过的接线**：开关和布局代码都已提交，但追加片段的代码在 `agent/loop.py`，这一轮由另一组在拆，我没有提交对它的修改。下面的补丁在本分支上临时打过：`make check-kernel` 22 项通过（开关关时回放逐字节相同）；用真实循环跑 `multi_step_tools` 回放用例，让修复模式从第 2 步起出现，开关关时第 2 个请求和第 1 个共享 0 条消息（系统消息变了），开关开时 4 个请求只有 1 种系统消息，每个请求都完整重复上一个请求除最后那条平台上下文之外的所有消息。

```diff
--- a/backend/agent/loop.py
+++ b/backend/agent/loop.py
@@ -1997,4 +1997,8 @@ async def run_loop(
                 prompt_tool_ids=frozenset(prompt_tools),
             )
+            # Run-state fragments: in the system prompt, or with stable_prompt_prefix
+            # in one trailing platform-context message (agent/prompts/layout.py).
+            from agent.prompts.layout import place_step_fragments, stable_prefix_enabled
+            step_fragments: list[str] = []
             try:
                 from light.prompt import light_mode_fragment
@@ -2002,7 +2006,9 @@ async def run_loop(
                     user_id, session, lang=device_locale.language,
                     look_context=ctx if step == 1 and guided_action == "render" else None,
+                    step_parts=step_fragments if stable_prefix_enabled(session.workspace_id) else None,
                 )
             except Exception as exc:  # the guided chrome is optional; the chat must still run
                 light_fragment = ""
+                step_fragments.clear()
                 log.warning(f"light prompt fragment skipped: {type(exc).__name__}")
             if light_fragment:
@@ -2012,11 +2018,11 @@ async def run_loop(
                 system.append(output_language_line(device_locale.language))
             if guided_action:
-                system.append(turn_instruction(session, guided_action))
+                step_fragments.append(turn_instruction(session, guided_action))
             if revision_repair:
-                system.append(repair_instruction(revision_repair))
+                step_fragments.append(repair_instruction(revision_repair))
             if task_recovery:
-                system.append(recovery_instruction(task_recovery))
+                step_fragments.append(recovery_instruction(task_recovery))
             if task_continuation is not None:
-                system.append("Platform control: the user explicitly resumed this original task after a pause. "
+                step_fragments.append("Platform control: the user explicitly resumed this original task after a pause. "
                     "Continue from its saved messages and completed work. This is a control event, not new human input. "
                     "Re-observe current resources before acting. Preserve completed effects; never repeat an external "
@@ -2024,5 +2030,5 @@ async def run_loop(
                     "Control command ID: " + task_continuation.payload["command_id"])
             if assistant_view and assistant_view["mode"] == "report_only":
-                system.append("This turn is report_only for result_id=" + assistant_view["result_id"]
+                step_fragments.append("This turn is report_only for result_id=" + assistant_view["result_id"]
                     + "; task_id=" + assistant_view["task_id"]
                     + ". The input already contains the task facts and the task session's final reply. Report directly "
@@ -2034,21 +2040,24 @@ async def run_loop(
             if assistant_view and assistant_view.get("briefing"):
                 from assistant.briefing import SYSTEM as BRIEFING_SYSTEM
-                system.append(BRIEFING_SYSTEM)
+                step_fragments.append(BRIEFING_SYSTEM)
             if memory_bundle is not None:
                 from memory.orchestrator import render_memory_context
                 memory_fragment = render_memory_context(memory_bundle)
             if sandbox_error:
-                system.append("Sandbox availability: " + sandbox_error["detail"]
+                step_fragments.append("Sandbox availability: " + sandbox_error["detail"]
                     + " Answer ordinary conversation normally. Do not claim to have executed sandbox tools."
                     + " Cloud tools that need no desktop (video_generate, video_compose, image_gen, question)"
                     " still work: use them when the task only needs them.")
-            system.append(build_tool_visibility_fragment(
+            system_tail = [build_tool_visibility_fragment(
                 tools.keys(),
                 strategy=runtime.provider_plan.strategy,
                 deferred_count=len(runtime.provider_plan.deferred_ids),
                 listing=tool_listing,
-            ))
+            )]
             if output_schema:
-                system.append(STRUCTURED_OUTPUT_SYSTEM_PROMPT)
+                system_tail.append(STRUCTURED_OUTPUT_SYSTEM_PROMPT)
+            prompt_layout = place_step_fragments(system, step_fragments, system_tail,
+                                                 workspace_id=session.workspace_id)
+            system, step_context = prompt_layout.system, prompt_layout.step_context
 
             # Provider-visible tool names are request bindings, never stable
@@ -2319,4 +2328,9 @@ async def run_loop(
                 if not for_compaction:
                     result = await _insert_todo_pacing(result, session_id)
+                if step_context and not for_compaction:
+                    # After the history, so the system prompt and every earlier
+                    # message stay byte-identical from step to step.
+                    from agent.prompts.layout import with_step_context
+                    result = with_step_context(result, step_context)
                 if (not for_compaction and follow_through_nudge is not None
                         and step == follow_through_nudge[0] + 1):
```

补丁没有新增内核对上层的 import（`agent.prompts.layout` 属于内核，`light.prompt` 的那条 import 本来就有），所以不用改依赖基线。拆分之后如果组装挪到别的文件，原样搬过去即可：要点只有三处——片段收进 `step_fragments`、可见性和结构化输出作为 `tail`、请求末尾追加 `step_context`（压缩请求不加）。

## 体积

在内存里组装、不读指令文件和数据库，只算基础提示词、环境、`<task_execution>` 和人设段落；Light 片段、记忆段落、项目简介、工具可见性片段都不在内。build 和 plan 用各自的有资格工具集。单位：字符。

| 产品形态 | 开关全关 | 只开 B2 | 只开 B1 | B1 + B2 |
|---|---|---|---|---|
| 商家创作，build（基础 / 人设 / 组装后） | 14,108 / 0 / 15,202 | 11,242 / 0 / 12,336 | 8,576 / 103 / 9,775 | 5,689 / 103 / 6,888 |
| 专业工作台，build | 14,108 / 0 / 15,202 | 11,242 / 0 / 12,336 | 8,576 / 553 / 10,225 | 5,689 / 553 / 7,338 |
| 专业工作台，plan | 14,108 / 0 / 15,202 | 9,694 / 0 / 10,788 | 4,659 / 553 / 6,308 | 3,794 / 553 / 5,443 |
| 个人助理 | 39,686（`ASSISTANT_PROMPT`，各开关下不变） | 同左 | 同左 | 同左 |

上表"全关"是 QWEN 版（生产默认模型落在这一版）。其余家族全关时的基础提示词：ANTHROPIC 14,822，CODEX 14,662，GEMINI 18,544，OPENAI 21,250，TRINITY 8,098；打开 B1 后所有家族都是同一份，数字同上表。

行为评测的假模型跑法（`--fake-model`，脚本化回复，不代表行为）：24 道题 72 次，开关全关每次 20,314 token，三个开关全开 13,490 token，步数相同，60/60 完成。

## 验证

- `make check-kernel`：22 项通过（依赖方向、SQL 门槛、回放逐字节相同）。
- 新测试 `tests/unit/test_prompt_structure.py`：每种产品形态的人设、开关关时不出人设、Task 预设不加人设、每个工具段落只在工具有资格时出现、提示词点名的工具都有资格、没有浏览器工具时没有浏览器文字、Skill 覆盖了移出去的内容、六种运行状态下两步之间系统提示词和历史逐字节不变（关开关时则不然）。
- 开关测试 `tests/unit/test_agent_tuning_config.py` 补了三项。
- 评测脚本装上了人设插件，Light 入口的题用 Light 模式的账号（和生产一致）；开关全关时 72 次请求的 token 和改动前逐次相同。

## 没做的，和原因

| 事项 | 原因 |
|---|---|
| 把上面的接线提交进 `agent/loop.py` | 这一轮 `loop.py` 由另一组在拆，不归我改。接线已验证，见上 |
| 用真实模型跑评测集 | 本地没有模型密钥。B1 会改变所有会话的行为，第 21 节要求先过评测集：`--tuning unified_base_prompt --tuning browser_prompt_on_demand`，按 25.5 的规则和两轮基线比 |
| 用 Light 入口开的会话、但账号在专业模式时给商家人设 | 人设段落只看得到 `PromptRequest`，里面没有会话的 `light_entry`。这种会话会拿到专业工作台的人设，同时有 Light 片段，后者更具体。要补就给 `PromptRequest` 加 `session_id`（通用字段），由 `_build_system_prompt` 的调用处传入，人设段落据此读 `light_entry`；这也要改 `loop.py` |
| 产品工具的说明按可见性出现（例如 Light 片段里的 `example_pick`、`<local_files>` 里的 `share_file`） | 同一原因：`PromptRequest` 不带有资格工具集。给它加 `tool_ids`，由 `_build_system_prompt` 传 `prompt_tool_ids`，产品段落就能按工具出现 |
| 普通 Light 对话里的样例片段、视频的产出语言行 | 留在系统提示词里。它们按会话基本不变，只在挑样例、改语言时变；B6 只搬按运行变化的片段 |
| 助理的提示词并入基础提示词 | 助理没有 shell、浏览器和文件，基础提示词的做事方式大半不适用；它的人设本来就是按产品写的 |

## 需要别处改的

1. `agent/loop.py`：上面的补丁（B6 接线）。合并时已接到拆分后的 `loop._build_step_system`，见 `round2-wave1.md`。
2. 可选，`agent/extensions.py` 的 `PromptRequest` 加 `session_id`、`tool_ids`，`loop.py` 的 `_build_system_prompt` 传进去（补上两处缺口）。
3. 发布 B2 时同步云桌面上的 `dev-browser/SKILL.md`。
