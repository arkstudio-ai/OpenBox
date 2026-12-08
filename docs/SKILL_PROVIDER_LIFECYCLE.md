# Skill Provider lifecycle and scope contract

OpenBox resolves Skills through lifecycle-owned providers. Agent/session paths
must construct a `ScopeKey(user_id, project_id, workdir)` from already-resolved
session state; providers never infer a project from the backend process cwd.

## Provider contract

The public `skill.provider` entry point assembles a registry from the registered sources. The registry defines the `SkillProvider` contract. [Assembly](../backend/skill/provider.py) · [Registry](../backend/skill/registry.py)

- stable `id` and integer `rank`;
- `revision(scope)` and `observe(scope)` for body-free discovery;
- `list(scope)` as the provider-level listing API;
- `load(scope, candidate, revision=...)` for on-demand bodies;
- explicit `invalidate(scope)` and `dispose()` lifecycle hooks.

Every observation carries `complete`, `revision`, `diagnostics`, and
`available`. A cold provider failure produces an explicitly unavailable
catalog. An incomplete observation never replaces the registry's last-known
good (LKG) snapshot.

Explicit selection, model discovery and loading share the invocation view of the
workspace catalog. When a desktop source goes offline, this view exposes only
host entries whose precedence and identity the registry can still establish.
A successful Skill listing remains usable within its cache lifetime, including on desktops with separate legacy listing endpoints. A failed refresh or an invalidation racing with the read removes that proof. The desktop provider checks availability and revision before and after loading the body. User and model invocation flags are checked against the corresponding caller.
Loading a workflow leaves authorization of its tools with the normal dispatch
path. [Invocation view](../backend/skill/skill_tool.py) · [Source precedence](../backend/skill/precedence.py)

The system prompt recommends the desktop `dev-browser` workflow only when
both `skill` and `bash` are executable and the prepared catalog includes
that name among Skills the model may invoke. This uses the complete authorized
name set even when the visible catalog is truncated. Portable discovery can
establish the catalog on a later step. Independent desktop and browser tools
retain their own visibility rules. [Prompt assembly](../backend/agent/prompts/system.py)

The provider implementations own their source reads and revisions. The registry owns selection, scope checks and invalidation. [Host filesystem](../backend/skill/providers/host.py) · [Sandbox catalogue](../backend/skill/providers/sandbox.py) · [Personal library](../backend/skill/providers/personal.py)

A source is registered with `skill.providers.register_provider(create)`.
`create_default_skill_registry` calls every registered factory in
registration order for each registry it builds, the host registry
(`sandbox=None`) and each sandbox's. A factory gets the sandbox and the
providers made before it for that registry, and returns a provider or `None`.
Registering the same factory again keeps its place, and the returned call
removes it. A registration reaches registries built after it; a registry
already cached on a sandbox keeps its providers. The Skill package keeps this
list itself: it is not a kernel extension point. [Source list](../backend/skill/providers/__init__.py)

The production plugins register four standard sources, in this order
(`register_standard_providers`, called by `BuiltinToolsPlugin` in
[tool/catalogs/builtin.py](../backend/tool/catalogs/builtin.py)): `host-global`,
`host-builtin`, then, for a sandbox's registry only, `wuying-scoped` and
`personal-user-library`, which reads through that sandbox provider:

| Provider | What | Candidate scope | Rank | Layer | Trust |
|---|---|---|---:|---|---|
| `host-builtin` | the backend checkout's built-ins (cwd `.openbox/skills`, ...) | project (user without a project) | 200 | `platform` | host |
| `personal-user-library` | owner-filtered personal library, projected through the sandbox | user | 200 | `user` | sandbox |
| `wuying-scoped` | tenant-scoped Action Server catalogue | user | 400 | `user` | sandbox |
| `host-global` | operator dirs (`~/.config/openbox/skills`, ...) | global | 600 | `global` | host |

The former `host-project` source scanned the session's workdir on the backend
host. That directory lives in the sandbox, so in production the scan read a
path that does not exist there, and a path that did resolve would have turned
workspace files into trusted host text. It was removed on 2026-12-08.

Each candidate states its `trust` and `resource_base`. Only `host` rows can
serve while a desktop is offline. For a checkout built-in, `resource_base` is
`/opt/openbox/skills/<name>`, where the sandbox has its runtime files; another
host Skill's files are not reachable from the agent's tools. A desktop row's
base directory is known when its body is loaded.

Override rule (`skill/precedence.py`): built-in names are reserved
(`platform` layer first), then `project` > `user` > `global`. Inside a layer
the nearest scope wins, then the lower rank, the provider id and the provider
candidate stable id. A project-directory Skill named like a built-in therefore
does not replace the built-in. The agent's listing, `skill_search` and the
loader read the same snapshot, so all three follow the rule. Every discarded
duplicate is reported as a deterministic conflict diagnostic.

## Management view and the Skill page

`SkillCatalogSnapshot.for_management()` lists every package of the same
snapshot, the rows neither surface may invoke included. Each name's winner
comes first, followed by the copies it shadows, each with the winner's
provider id in `shadowed_by`. Every row names its provider and owner:
`platform` (a reserved built-in), `operator` (another backend host directory),
`personal` (the user's library) or `desktop` (installed without a library
record). `for_invocation()` stays the agent's view: winners that may be
invoked.

The Skill page (`GET /api/agent/skill`) and the Assistant status tool read
the management view. The page lists rows by name, each name's winner before
the copies it shadows. A desktop package that a built-in shadows keeps its own
row marked `shadowed_by: "builtin"`, so the user can still remove it. Host
copies that lose are left out because they are not the user's to manage.
Library rows that never reached the desktop come first. Each row carries its
`provider`. Reading the page does not write to the desktop.

`POST /api/agent/skill/sync` restores personal packages whose durable archive
is restorable and whose directory and name are free on the desktop. It then
removes experience copies whose grant was retired or revoked, and returns
`{"restored": [...], "removed": [...]}`. Web and mobile call it before each
listing, so a replaced desktop recovers when the page opens. A failed sync
still lists, and a lost package then shows as a library-only row. The sync is
an explicit request, not a desktop-ready hook, because the local Docker, WUYING
and pool backends share no ready event. Running it on every activation would
also upload archives on runs that never open the page. [Page and
sync](../backend/api/metadata.py)

One ownership rule, `skill/ownership.py`, decides which record owns a desktop
package. The personal provider and the page annotation that publish, download
and uninstall rely on both use it. The install directory is the identity;
only a row reported without a directory is matched by name. Only a user
install (desktop source `container`) can be owned, and a recorded store
install beats a library row for its directory.

## Snapshot and loading invariant

The model-facing listing and loader share one `SkillCatalogSnapshot`. The
snapshot retains the selected provider id, provider revision, locator, and
scope without loading Skill bodies. At tool execution, the registry verifies:

1. the calling scope is the selected scope or its safe descendant;
2. the selected provider registration still exists;
3. provider revision is unchanged before and after body loading;
4. loaded name/install identity still matches the selected candidate.

Any mismatch returns a refresh-required error instead of loading from another
provider or tenant. This closes the catalogue/body TOCTOU gap.

## User selection and autonomous discovery

The winning package can declare two independent YAML frontmatter flags. Omitting both keeps existing Skills callable from either surface.

| SKILL.md frontmatter | Model directory, search and autonomous load | User mention and explicit selection |
| --- | --- | --- |
| Neither flag | Yes | Yes |
| `disable-model-invocation: true` | No | Yes |
| `user-invocable: false` | Yes | No |
| Both of the above | No | No |

The flags accept booleans and the case-insensitive spellings `true/false`, `yes/no`, `on/off` and `1/0`. An invalid flag closes both invocation surfaces. The installation management list retains restricted packages. The Assistant picker uses the host providers available to its fixed session and project. Personal packages that require desktop loading remain in workspace management. Older personal snapshots recover omitted policy metadata from the archived SKILL.md without contacting the desktop. Old desktop directories with a package digest obtain the flags from the matching manifest generation once per changed catalogue. Body loading rechecks the policy before returning instructions.

Web and mobile send an optional `selected_skills` list of up to 32 names alongside the user's text. Acceptance binds the selection to an authenticated human message. Quoted names, tool output and text such as `@skill:poster-maker` carry ordinary text semantics. Removing a selection before sending removes it from the request. If the Inbox claims several messages at one step boundary, each selected workflow in that batch is projected once.

For an explicit selection, each model dispatch checks the active tool scope and authorization. The projection loads the same catalogue winner as the `skill` tool. The first successful load pins the winning provider, installation identity and rendered instructions, including inline references, on the human part under the run fence. Each dispatch rechecks access and the selected source. Editing another Skill can refresh the directory while preserving this pin. After automatic compaction, the projection finds the latest consumed input batch for the active Driver turn and checks its selection again. A new human turn starts its own selection. Historical pins migrate when their original proof still matches and covers the instructions. Other historical pins require reselection. The active run retains a previously authorized copy for the exact input and tenant. If its desktop catalogue temporarily goes offline, a fresh permission check can release that same copy. A working file added to the selected package preserves the original instructions and file listing when the detail endpoint proves every original member still has the same digest. Older desktops and packages beyond the archive member limit require an exact package match. A changed instruction, missing original resource, new winner, or revoked grant requires verification before any further use. A new run verifies the persisted pin against a live source. The projection adds its copy of the body only to the model request and excludes it from conversation history and compaction input. An approval requirement goes through the ordinary `skill` call before releasing the instructions. That call records its result through the tool pipeline. A successful approval for this input can satisfy the current turn without another prompt. A new turn checks permissions again. A repeat load of identical instructions in the same step uses the body digest. [Projection](../backend/skill/selection.py) · [Loader](../backend/skill/skill_tool.py)

Before summarizing history, the projection checks the combined size of the authorized selected bodies against the current model’s input allowance. If the bodies alone reach the limit, the turn returns `SELECTED_SKILLS_TOO_LARGE` with the selected names. The user can reduce the selection and send again. [Selection budget](../backend/skill/selection.py)

For ordinary language tasks, portable and native tool search offer a permission-filtered catalogue of common built-ins. The directory is budgeted with the other prompt material and capped at 3,000 characters. Installed workflows remain searchable by name or description through the bounded `skill_search` tool. Chinese queries also match adjacent character pairs in the permitted names and descriptions. The model can load a result with `skill(name=...)` or answer an ordinary question directly. The loader publishes `name` in its schema. Old calls using `skill` resolve the same target for permissions, history and reloads. A call supplying conflicting values fails validation. Sandbox catalogues without an explicit generation use the same directory fingerprint during discovery and loading. [Discovery and catalogue bounds](../backend/skill/skill_tool.py) · [Desktop provider revisions](../backend/skill/providers/sandbox.py)

Loading `dev-browser` reads its instructions without starting Chrome or taking the desktop lease. A permitted `browser_action` or the documented dev-browser shell invocation prepares the selected browser before sending the script. The relay status command can check the effective identity first. Use `computer(action="open_browser")` for an explicit open request or before running a custom shell wrapper. The loader replaces an eager-start factory copy's body with the managed runtime's and appends the platform's startup and workflow notes ([dev-browser contract](../backend/skill/dev_browser.py)). [Desktop workflow](../container/dev-browser/SKILL.md)


## Cache and lifecycle

Completed cache keys contain the full `ScopeKey`, registry epoch, and every
provider revision. Concurrent observations for one key share a single in-flight
task. Each request can reuse its complete scoped snapshot. For fixed host installation directories, a process-local LRU holds up to 2,000 SHA-256 digests keyed by absolute path, device, inode, change time, modification time and size. Each revision check enumerates directories and obtains fresh file metadata. The host revision includes root precedence and, within each root, the sorted relative paths and content digests of Skill manifests. Adding an unrelated README or changing directory enumeration order preserves an existing selection. The first hash verifies the open file's identity before and after reading. A scan error marks the revision incomplete and blocks loading against it until a complete scan succeeds.

The desktop provider validates each catalogue row on its own. A row whose name or installation directory the registry would reject is dropped with a `sandbox_skill_rejected` diagnostic naming the package, and the other rows stay listed. The Action Server refuses such names at install time. [Desktop provider](../backend/skill/providers/sandbox.py)

The personal library reads ownership, invocation policy and linked experience grants in one metadata query. Each observation rechecks the evidence for enabled experience-backed Skills. Experience Skills (`experience-<id>`) reach the Agent only through the personal provider while their grant is live; the desktop provider omits those directories, so a retired or revoked copy left on a desktop is not loadable. Retiring an experience uninstalls its desktop copy in the background, and the Skill page sync (`POST /api/agent/skill/sync`) removes copies whose grant was revoked. [Experiences](../backend/memory/experiences.py) Saving a new or changed draft records its effective invocation flags. For an older draft missing those flags, the reader fetches the matching draft ZIP on demand and caches only the flags by digest and installation directory. [Personal library](../backend/skill/user_library.py)

Simultaneous revision checks share work for the same scope, registry generation and supplied desktop observation. A subsequent check reads current revisions again. Disposal cancels and joins pending revision and catalogue reads before releasing the providers. [Lifecycle regressions](../backend/tests/unit/test_skill_provider_lifecycle.py)

Project workdirs, files changed within the last second and hosts without a usable POSIX inode or sub-millisecond change timestamp use the request-local memo, which closes before tool execution. Explicit fixed-provider invalidation clears the shared digests. Directory membership, granted permissions and selected bodies are resolved again at their usual scope and lifecycle boundaries. These checks also run when no filesystem change notification arrives. [Cross-step measurement](plans/agent-step-context-refactor.md#p3-跨步目录指纹实测)

Explicit installation/removal invalidates the sandbox catalogue and the
two sandbox-backed Skill providers. The bounded TTL is only a fallback for
external filesystem or remote changes without a mutation notification.

Both completed-cache and LKG scope maps use the same bounded LRU limit.
Provider revisions, candidate counts, names, descriptions, sources, stable
ids, locators, paths, tool declarations, diagnostics, and metadata all have
hard bounds. Remote LKG rows retain only a body-free field allowlist; arbitrary
remote fields and Skill bodies are never copied into the provider cache.
Filesystem observations recheck their revision after every candidate has been
read, so a mixed pre/post-edit scan is incomplete and cannot replace LKG.

Each tenant-scoped `SandboxClient` carries its own registry
(`skill_registry_for`), and host-only callers share one process registry;
there is no process-global tenant map. A client's registry lives as long as
that client object. No runtime client teardown disposes it:
`dispose_skill_registry_for` and `SkillRegistry.dispose()` serve test teardown.
The resident built-in catalogue reads the step snapshot's `host` rows; a
deferred step without a snapshot reads the host-only registry. The former
process cache of host Skills (`skill/skill.py`) was removed on 2026-12-08.
Agent resolution always uses the scoped provider API; a `skill` tool resolved
without a scope offers no Skills and loads none.

## 工具和技能的维护边界

内置技能及其资源由 [backend/.openbox/skills](../backend/.openbox/skills) 提供；工具可见性、延迟加载和调用准入分别由[工具注册](../backend/tool/framework/registry.py)与[工具流水线](kernel-refactor/tool-pipeline.md)承接。涉及口播视频的交互、素材与交付要求见[视频技能](../backend/.openbox/skills/video-production/SKILL.md)。已移除的 SkillJob 设计保存在[当时的移除决定](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/archive/SKILL_SCRIPT_RUNTIME_REBUILD_PLAN.md)。

内置 Skill 可在前置元数据的 `inline-references` 列出要随正文展示的 Markdown 文件名。主机提供方在加载时从该 Skill 的 `references/` 读取这些文件，并列出包内文件名；加载器只负责排版，不读主机文件。MiniMax H3（云端或已部署的 ComfyUI）通过此声明提供提示词和 API 指南，两份 ComfyUI 运行工作流 JSON 随视频适配器打入 wheel。调整指南或停用 Skill 后，供应商仍可构图并处理已有作业。[H3 声明](../backend/.openbox/skills/minimax-h3/SKILL.md) · [主机提供方](../backend/skill/providers/host.py) · [运行资源](../backend/video/providers/workflows/)

## 商店发布与已安装副本

- 商店条目支持新增 Skill / MCP、编辑展示名称/描述/图标及 SKILL.md 或 MCP 配置、删除和回收站恢复。
- 展示图标支持 Emoji 或 HTTPS 图片地址，图片加载失败有回退；不接收可执行 HTML / data URL。
- 批量上传支持多选 ZIP、连续追加文件、移除待上传项、逐文件结果、仅重试失败项。普通用户的原有上传窗口也支持多选压缩包。
- 每个管理端 ZIP 对应一个技能，SKILL.md 在根目录或一个包装目录内；保留脚本与附件。拒绝路径穿越、链接、重复路径、加密/损坏文件；清理 Finder 元数据，不执行导入包内的脚本。
- 每批最多 20 个文件、单文件 32 MiB、整批 128 MiB；每个包最多 1,000 个条目，单个成员解压后不超过 10 MiB，合计不超过 50 MiB，路径不得含 `:`。新条目默认下架，同名不覆盖。
- 管理端上传、个人归档入库（`upsert_personal_snapshot`）以及把已存归档装到桌面（个人恢复、社区安装、商店安装）都经过同一套[归档策略](../backend/skill/archive.py)。不合规的旧归档在安装时返回 409，不会写到桌面。从桌面下载归档时读到 32 MiB 即停止；用户直接上传到自己桌面的压缩包按 50 MiB 流式读取，由 Action Server 解压检查。
- `skill_manage(action="export")` 只在工作区生成 ZIP 供下载，不写个人归属。发布和社区上架仍以 Skill 页面记录的归属为准。
- 编辑使用 revision 校验，过期表单返回 409；替换 SKILL.md 保留原包其他文件，公开版本不覆盖作者个人归档和已安装副本。
- 删除是可恢复的商店删除，不自动卸载用户副本；恢复默认下架。批量删除按项报告结果，写入操作原因和审计。
- 「用户安装」默认展示「虚拟机实际安装」，保留「平台安装记录」作为历史视图。安装流水不能作为当前文件存在的证据。
- 先选择具体桌面及空间成员，再手动扫描 Skill / MCP，包括手动安装和技能合集。合集以实际安装目录为单位卸载，并显示影响范围。
- 扫描和卸载不经过 sandbox 自动分配入口，不新建/启动桌面。只使用已分配桌面的既有连接，绑定 workspace 与 user scope；离线、超时或部分扫描失败明确显示未知状态。
- 卸载前重新确认目标与来源；内置/未知来源 Skill 不允许删除。卸载后重新读取确认，失败或结果不确定不报告成功；保留个人归档并暂停该归档的自动恢复，避免删除后重新出现。
