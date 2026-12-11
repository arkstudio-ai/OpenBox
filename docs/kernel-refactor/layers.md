# 后端分层

<!-- 由 backend/scripts/kernel_docs.py 从 backend/layers.toml 生成，不要手改。改完 layers.toml 运行 `cd backend && uv run python scripts/kernel_docs.py --write`。 -->

后端的每个顶层包属于一层，层表只写在[分层数据](../../backend/layers.toml)里。`make check-kernel` 按它检查两个方向的导入，两份基线都只减不增：有「可导入」一栏的层，文件只能导入列出的层（[向上导入基线](../../backend/tests/unit/kernel_import_baseline.txt)）；内核以外的包只能导入[内核公开接口](#内核公开接口)列出的模块和名字，任何下划线开头的名字都不行（[进入内核的导入基线](../../backend/tests/unit/kernel_reverse_import_baseline.txt)）。函数内导入、`TYPE_CHECKING` 下的导入和字面量模块名的动态导入都计入。[检查规则](../../backend/tests/unit/test_kernel_import_direction.py) · [内核架构](../architecture.md)

## 层

自下而上排列。

| 层 | 包 | 职责 | 可导入 |
|---|---|---|---|
| 基础层（foundation） | `core` `db` `cache` `bus` `blob` `storage` `models` `audit` | 配置、日志、数据库引擎与 ORM 模型、缓存、事件总线、对象与文件存储、审计。 | 基础层 |
| 内核（kernel） | `agent` `session` `question` `permission` `command` `snapshot` | 回合编排、会话与事件、提问、权限、命令、快照，加上 `tool/` 的框架和平台插件加载器。 | 基础层、内核 |
| 执行与扩展（exec+ext） | `sandbox` `lsp` `mcp` `skill` | 沙箱、LSP、MCP、Skill，以及 `tool/builtin/` 的通用工具。 | 不检查 |
| 记忆（memory） | `memory` `wiki_compiler` | 记忆的抽取、召回、整理和 wiki 编译。 | 不检查 |
| 平台服务（platform-services） | `auth` `billing` `trajectory` `cron` `notifications` `project` `assets` `reseller` | 跨产品的账号、计费、轨迹、定时任务、通知、项目与工作区、素材、分销。 | 不检查 |
| 产品（products） | `assistant` `voice` `light` `image` `video` `platforms` `publish` `trends` `autopilot` `store` | 助理、语音、Light、图片、视频、第三方平台接入、发布、热点、自动营销、门店，以及 `tool/catalogs/` 的产品工具目录。 | 不检查 |
| 接口（interface） | `api` `main` `kernel_plugins` | HTTP 路由、进程入口和生产插件装配。 | 不检查 |

不分层：`tests` `scripts`。它们不是运行时代码，任何层都不导入。

## `tool/` 与按模块划分的层

`tool/` 按子目录分层，子目录里的文件都属于该子目录的层。下表之外的模块随所在顶层包。

| 位置 | 层 |
|---|---|
| `tool/` 根目录（`__init__.py`） | 内核（kernel） |
| `tool/framework/` | 内核（kernel） |
| `tool/platform_loader/` | 内核（kernel） |
| `tool/builtin/` | 执行与扩展（exec+ext） |
| `tool/catalogs/` | 产品（products） |
| `assets.agent_tools` | 产品（products） |
| `memory.agent_tools` | 产品（products） |

## 内核公开接口

内核以外的包可以导入的内核模块。标「全部公开名字」的模块，下划线开头以外的名字都可以导入；是包的，它的子模块也可以。其余模块只开放列出的名字，整模块导入也算越界。新增条目是为了给内核定接口，不是为了放行一条新导入。

| 模块 | 可导入的名字 |
|---|---|
| `agent.extensions` | 全部公开名字 |
| `tool.framework.tool` | 全部公开名字 |
| `tool.framework.registry` | 全部公开名字 |
| `tool.framework.permission_subjects` | 全部公开名字 |
| `agent.execution_space` | `PathTarget`、`SpaceRefusal`、`AssetDeliveryError`、`SpaceFiles`、`SpaceProcesses`、`space_of` |
| `agent.effect_ledger` | 全部公开名字 |
| `session.session` | `Session`、`create_session`、`get_session`、`get_session_in_workspace`、`list_sessions`、`search_sessions`、`get_messages`、`get_message_window`、`MessageWindow`、`HistoryCursorGone`、`project_id_for`、`plan_path`、`plan_path_for`、`delete_session`、`delete_session_locked`、`finish_session_deletion`、`DeletedSession` |
| `agent.run_fence` | `RunRevoked`、`LeaseLostError` |
| `question.runtime` | `assert_current`、`after_commit`、`admission_blocked_locked`、`turn_closed_locked` |
| `agent.inbox` | `accept_inbox_item`、`accept_inbox_item_locked`、`InboxError`、`InboxIdempotencyConflict`、`InboxAttachmentError`、`InboxAttachmentDeliveryPending`、`cancel_inbox_items` |
| `agent.driver` | `current_lease`、`assert_run_fence_locked` |
| `agent.loop` | `routed_step` |
| `agent.model.llm` | `provider_kwargs`、`complete`、`Completion`、`OutputLimitReached` |
| `agent.model.profile` | `ModelProfile`、`model_profile`、`get_model_context_limit` |
| `session.internal_parts` | `begin_session_write`、`lock_fenced` |
| `session.transcript_writer` | 全部公开名字 |
| `session.revert` | `revert_to_message`、`unrevert`、`RevertBusyError`、`RevertSupersededError` |
| `session.request_checkpoint` | `prune_model_request_contents` |
| `agent.context.compaction` | `clear_tool_copies` |

## 同属一个产品的包

同一产品内的包互相导入不算产品之间的依赖。

| 产品 | 包 | 说明 |
|---|---|---|
| 媒体制作 | `light` `video` | Light 编排海报、视频、商业片的引导式制作，视频包负责视频生成、合成、供应商和任务恢复。Light 直接调用视频的工具、时间线和供应商；视频的任务提交、交付和恢复按 Light 的制作规则（重拍、分镜编辑、模板、语言、配乐）分支。两边共用一套制作状态，按一个产品维护。要拆开，先定方向：视频只经 Light 注册的接口取得这些规则。 |

## 容易误解的名字

| 名字 | 实际 |
|---|---|
| `platforms/` | 产品层：抖音等第三方平台的授权、令牌和发布。与平台服务层、`tool/platform_loader/` 无关。 |
| `tool/platform_loader/` | 内核：发现、校验、按代际加载和退出管理员安装的平台插件（进程内的工具扩展）。与 `platforms/` 无关。 |
| 平台服务（platform-services） | 跨产品的服务层（账号、计费、轨迹等）。名字里的「平台」既不是 `platforms/`，也不是平台插件。 |
| `tool/` | 一个目录跨三层：根目录、`framework/`、`platform_loader/` 属内核，`builtin/` 属执行与扩展，`catalogs/` 属产品。 |
| `core/model_tiers.py` | 放在基础层的视频档位和模型选择规则，属于视频产品逻辑。 |
