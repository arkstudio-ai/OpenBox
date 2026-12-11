# 部署说明（AWS 开发环境 / 阿里云生产环境）

两套线上环境跑的是**同一份 compose 与同一组配置文件**，只有域名、端口绑定和
少数 env 值不同。本文说明各自的拓扑、需要哪些配置文件、以及怎么发布与回滚。

Logto SSO 的取值另见 [LOGTO_PROD.md](LOGTO_PROD.md)。

无影云桌面组件的发布步骤见 [现有无影云组件更新：视频准备与交互延迟修复](WUYING_SANDBOX.md#wuying-latency-rollout)。
该手册说明目标盘点、执行服务补丁、视频技能同步、验收和回滚；须先完成旧桌面兼容更新，
再发布依赖新回执的 Web 后端。手册不是生产已发布记录。

## 服务商端上线顺序

1. 准备数据库备份和回滚方案，先停掉所有仍运行旧版本的后端进程及调度执行器，再启动迁移。旧进程写入的营销模板可能仍使用上一版预算单位，所以这次切换需要停机，避免滚动发布。完成迁移后才启动新版本及其 worker。若线上已有旧模板报 `AUTOPILOT_TEMPLATE_VERSION_UNSUPPORTED`，升级完后暂停旧任务，按视频积分重新确认预算并重建任务。
2. 首次执行 `rm04a1b2c3d4` 前，将外部价目文件 `BILLING_RATES_FILE` 的 `credits_per_cny` 和外部套餐文件 `BILLING_PLANS_FILE` 的 `topup.credits_per_yuan` 都设成 `300`。迁移会在改写余额前核对两个值。该次余额换算使用迁移快照回滚。`rf07a1b2c3d4` 把旧营销预算乘 300 并标记版本 2，回退该迁移会还原为按元保存的版本 1。回退 `rf06a1b2c3d4` 会移除尚未接受的销售邀请，已确认的成员仍存于成员表。
3. 同步现有云桌面上的 `footage-edit/SKILL.md`、`marketing-autopilot/SKILL.md` 和 `marketing-autopilot/references/recipes.md`。文件在仓库的 `backend/.openbox/skills/` 下。
4. `OPENBOX_REQUIRE_PRODUCT_CHAT` 默认值是 `1`。托管的消费端检查固定对话模型的本地供应商配置，具体槽位由 `openbox.json` 里的模型声明确定。仅提供 `/v1` 的部署在后端的环境文件中设 `OPENBOX_REQUIRE_PRODUCT_CHAT=0`，启动日志会提示此时消费端对话的可用性无法保证。发布前由操作人员验证网关实际提供固定对话模型，并确认凭据可用。启动检查读取本地配置。
5. 刷新已打开的账单和服务商管理页。旧版 App 1.2.13 的购买目录遇到 426 时显示通用加载失败，订阅与充值可从 Web 办理。包含 426 处理的新版本会提示更新应用。

## 2026-12-08 11:18 gw2 → `20261208-template-attachments-d28487fb`（backend / Android）

- `main@d28487fb` 包含两项修复。固定视频模板由后端解析镜头、任务和切点，并记录工具失败。移动端试做的高级自定义会话支持只发送附件。发布前通过 188 项后端和 8 项 Flutter 定向测试。
- 在生产镜像 `openbox-backend:20261208-reseller-db77d82b` 上覆盖与该提交一致的 10 个运行文件。构建前校对生产底版文件，切换后逐文件校对 SHA-256。Compose 仅替换 backend 镜像，RDS 的 Alembic 版本为 `rf06a1b2c3d4`。
- 按优先发布指令，于 11:17:49 暂停新对话和制作请求并重启 backend，11:18:30 恢复接单。首页在切换期间的采样均为 200，登录配置接口从 11:17:49 的 502 样本到 11:18:12 恢复 200。新容器 healthy，固定模板探针通过，香港 GPT 6.2 探针返回 200 和 `response.completed`。
- [Android 1.2.19（146）](https://ai.bossipai.com.cn/#download) 已切换到正式签名包。官网版本清单、OSS 跳转和 206 范围下载已验证。公开 ZIP 解出的 APK SHA-256 为 `af0c5ca7f1c20fa27e9e8524e844ca99963a36cba940ff57a2e6288b3fd9e06a`。
- 配置和经校验的业务库备份位于 `/opt/openbox/releases/20261208-template-attachments-d28487fb/before-20261208T030130Z.j4HsNI`。回退时持发布锁，恢复备份的 `.env` 并单独重建 backend。

## 2026-12-08 08:47 gw2 恢复香港 LLM 中转（backend 配置）

- 生产已挂载 `config/openbox.hk-newapi.json`。旧 `config/backend.env` 中非空的 `OPENBOX_BASE_URL` 和 `OPENBOX_API_KEY` 覆盖了香港地址与凭据，流量进入上海 New API 的 `openbox` 分组。该分组缺少 `gpt-6.2-sol` 上游，返回 503 `model_not_found`。
- 将 [香港中转 Compose 配置](../deploy/gw2/docker-compose.hk-llm.yml)放到 `/opt/openbox`，追加为 `COMPOSE_FILE` 最后一项。它将后端的两个覆盖项同时置空，由挂载文件提供 `uee` 的地址与凭据。生效路由为 `host.docker.internal:18155/v1` → SSH 隧道 → 香港 New API。
- 持有发布锁，配置与 RDS 业务库备份经校验。候选 Compose 与切换前的差异仅为后端清空这两个环境变量。执行租约和通话均为 0 后，使用原镜像 `openbox-backend:20261208-reseller-db77d82b` 单独重建后端。前端与轨迹 worker 保持原容器。
- 候选和正式容器都从香港模型清单找到 `uee` 的 4 个已配置模型。GPT 6.2 Responses 流式探针均返回 200 和 `response.completed`。公网登录配置接口在 08:46:42 采样到 502，08:47:02 已恢复 200，官网首页探针返回 200。
- 备份位于 `/opt/openbox/releases/20261208-hk-llm-restore/activation-20261208T004443Z.YJqgSR`。回滚时持发布锁，恢复备份的 `.env` 后单独重建 `backend`。恢复的是切换前的上海路由，GPT 6.2 仍需可用的上游渠道。后续发布的配置检查、模型探针与回滚见 [gw2 运维手册](../deploy/gw2/RUNBOOK.md#hong-kong-llm-relay)。

## 2026-12-08 00:55 gw2 → `20261208-reseller-db77d82b`（backend / frontend / Android）

- `main@db77d82b` 干净归档全量构建，后端和前端不再叠补丁。服务商端、双计量计费、成片水印和扫码建联首次上线。轨迹 worker 未动，仍是 `20261125-chat-retry-5b822d02-worker`。
- 停机切换，后端不可用约 2 分 40 秒（00:51:50 至 00:54:34）。顺序：停旧后端，`pg_dump -Fc` 备份并用 `pg_restore -l` 校验，换镜像和价目文件，单独执行 `alembic upgrade head`，启动后端到 healthy，再换前端。切换前活跃执行租约和进行中的视频作业均为 0。
- 数据库从 `mt9c5e7f2a4b` 升到 `rf06a1b2c3d4`，13 步迁移 3 秒完成。视频余额按 300 积分/元换算：82 个工作区合计 149,297.083807 变为 44,789,125.142215，与快照乘 300 逐位一致。
- 价目文件以线上原文件为底，只把 `credits_per_cny` 改为 `300`，并补入仓库有、线上缺的 4 个对话模型和 `footage` 条目，线上原有价格未改。套餐文件未单独配置，使用镜像内置的 `billing/plans.json`。新文件在 `releases/20261208-reseller-db77d82b/billing-rates.json`。
- 切换后：后端和前端 healthy，公网首页、`/get-app`、登录配置、环境接口和安卓版本清单均返回 200，未登录访问账单和服务商接口返回 401，启动后无 5xx。
- 内置视频技能用 `ensure_desktop_video_skill` 推到现有云电脑，结果见 `releases/20261208-reseller-db77d82b/skill-sync.log`。`footage-edit` 和 `marketing-autopilot` 的说明由后端镜像提供，随后端生效。
- Android 1.2.18（145）正式签名包已发布，APK SHA-256 为 `842e069ddf78b90ddf728e5b8925f37f60517a2912f60c571a159a394338f793`。
- 备份位于 `releases/20261208-reseller-db77d82b/before-20261207T165150Z`（数据库转储、三份 compose 文件、环境文件）。回滚需要停后端，用新镜像执行 `alembic downgrade mt9c5e7f2a4b`（余额换算在切换后没有新账务时才允许回退），或直接恢复转储，再恢复备份里的 `docker-compose.override.yml`，启动 `openbox-backend:20261207-template-review` 和 `openbox-frontend-v2:20261207-template-review`。
- 没有验证的：真实支付宝下单与退款、带券购买后的分润、成片水印、对话额度用尽提示，需要登录账号在线上走一遍。切换后日志里有 5 个工作区反复报 `Desktop activation failed … retained desktop missing from ECD`，是这些工作区留存的云电脑在云上已不存在，待排查是否为切换前就有。

## 2026-12-07 16:34 gw2 → `20261207-template-review`（backend / frontend / Android）

- `main@e4b5b780` 支持从原有模板草稿入口直接送审或确认试做后送审。管理员使用自己的试做会话，确认成品后可决定是否上架。
- 生产镜像在当时运行的后端和前端镜像上叠加本次改动。RDS 从 `mw1a2b3c4d5e` 升至 `mt9c5e7f2a4b`，仓库中的分销迁移分支未在本次应用。切换按授权中止等待。第一次切换的探针误把需登录接口的 401 判为失败，自动回滚，随后改用公开样片探针重新发布。最终 backend 和 frontend 均 healthy，公网登录配置和样片接口回 200。
- 定向回归通过后端 34 项、Web 6 项、Flutter 35 项。官网 [Android 1.2.15（142）](https://ai.bossipai.com.cn/#download) 已切到正式签名包，下载 ZIP 解出的 APK SHA-256 为 `592514644f702177d72d7740d10d0fbb66b8b49936e8c941fcd89137c00c5491`。
- 备份位于 `/opt/openbox/releases/20261207-template-review/before-20261207T082441Z`。回滚时保留新增表和可空字段，后端使用认识新迁移版本的 `openbox-backend:20261207-template-review-rollback`，前端回到 `openbox-frontend-v2:20261207-android-oss-zip`。持发布锁逐个切换服务。

## 2026-12-07 15:33 gw2 → `20261207-android-oss-zip`（frontend）

- `main@074ed256` 将官网安卓安装包切换为 [OSS 公网 ZIP 直下](https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com/android/BossIP-1.2.13-140.zip)。新 ZIP 链接和旧 APK 链接都返回 302，ECS 仅处理跳转和版本清单。解压后的 APK 与原签名包 SHA-256 一致。
- 已验证手机尺寸的下载入口、旧链接跳转、OSS 范围请求和公网登录配置。切换期间 15:32:20 至 15:33:24 的抽样仍返回 502，15:33:31 确认首页恢复，新 frontend 已 healthy。
- 回滚时持有 `/opt/openbox/.deployment.lock`。恢复 `/opt/openbox/releases/20261207-android-oss-zip/before-20261207T073003Z/docker-compose.override.yml`，再运行 `docker compose up -d --no-deps --timeout 70 frontend`。上一镜像为 `20261207-homepage-android-r2`。

## 2026-12-07 14:57 gw2 → `20261207-homepage-android-r2`（frontend）

- 首页采用 [12 月 7 日设计稿](design/landing-redesign/README.md)的内容运营布局，接入三条线上剧情广告视频、两张图片模板和安卓下载区。首页代码在 `main@3685b41b`、`main@58abb583`。生产构建以 `78a80777` 的前端为基线，叠加本次首页和下载路由改动。
- 正式签名包 BossIP Android 1.2.13（140）首次公开发布。专用 OSS 桶只对安装包与版本清单开放对象读取，官网通过 VPC 源站提供 [匿名下载](https://ai.bossipai.com.cn/api/downloads/android/BossIP-1.2.13-140.apk)。二维码固定指向 [官网安卓版下载区](https://ai.bossipai.com.cn/#download)。后续通过 [APK 发布脚本](../deploy/gw2/scripts/publish-android-apk.sh)上传新版并更新清单。
- 前端切换前在回环候选实例验证静态资源与下载范围请求，并在发布锁下备份 Compose 配置和 RDS 业务库。只替换 frontend，切换期间出现过短时 502，最终所有现有服务均 healthy。
- 公网 Chrome 实播三条样片、加载两张图片模板、检查二维码和下载安装入口。匿名下载整包 142,749,050 字节与正式签名包一致，SHA-256 为 `a22a11f774236ba007636a586e91e245d3ab24c9441475e1961c9dd642c97b57`。
- 回滚时持有 `/opt/openbox/.deployment.lock`。恢复 `/opt/openbox/releases/20261207-homepage-android-r2/before-20261207T065448Z/docker-compose.override.yml`，再运行 `docker compose up -d --no-deps --timeout 70 frontend`。上一镜像为 `20261207-homepage-android`。

## 2026-11-29 01:46 gw2 → `20261129-hotfix-33b2dd48`（只发 backend），找回 19 日热修，修项目目录回收

当前 gw2 的拓扑、预检、发布、备份与回滚命令见 [gw2 运行手册](../deploy/gw2/RUNBOOK.md)。按日期查镜像、开关、发布验证及回滚标签，见[历次部署流水（含 2026-11-29 内核发布）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/DEPLOY.md)。11 月 29 日 01:46 的 gw2 后端紧急发布及其回滚步骤见[该次发布记录](https://github.com/arkstudio-ai/OpenBox/blob/321a120fde2523fa76911615a9f32c1c1b9d239f/docs/DEPLOY.md)。无影平台及单桌面 dev-browser 修复命令也可在历次部署流水的 2026-09-07 小节回查。

## 一、两套环境

> **环境定位（2026-09-07 拍板）**
> - **AWS（`ai.ueejavelin.org`）= 开发环境**：给开发者自测，随时可能重部署、重置数据，不承诺可用性；执行面走上海共享桌面（`WUYING_MODE=shared`）。
> - **阿里云 gw2（`ai.bossipai.com.cn`）= 生产环境标识（`APP_ENV=prod`）**：2026-09-07 用户测试确认后切换；数据与桌面池按生产标准管理（备份、迁移、回滚、告警）。当前付费套餐仍使用 0.10 元测试价格，计费模式仍为 `shadow`；环境标识切换不自动修改价格或访问控制。
> 两边都从 `main` 构建；先发 AWS 再发 gw2，gw2 部署前看一眼 `.env` 当前 tag，避免互相覆盖。

| | 开发（AWS） | 生产标识（阿里云） |
|---|---|---|
| 域名 | https://ai.ueejavelin.org | https://ai.bossipai.com.cn |
| 主机 | EC2 `i-0eaae88c8b67d9bb5` `OpenClaw-NewAPI` | ECS `i-uf66pcsepxpc23v5qsts` `openbox-gw2-sh` |
| 地址 | `54.254.36.226`（ap-southeast-1） | `106.15.105.236` / 内网 `10.100.1.83`（cn-shanghai） |
| 入口 | 本机 caddy（:80/:443，含 TLS） | 腾讯 Lighthouse `106.52.167.53` 回源到 :80 |
| 前端端口 | `127.0.0.1:18081:80`（只给 caddy） | `80:80`（安全组只放行 Lighthouse 回源） |
| 远程执行 | AWS SSM（`AWS-RunShellScript`） | 阿里云云助手（`ecs RunCommand`） |
| 源码 | 有 `/opt/openbox/src`（git checkout），可就地构建 | **无源码**，镜像从外部装载 |
| 沙箱 | `SANDBOX_PROVIDER=wuying` | `SANDBOX_PROVIDER=wuying` |

在 v2 中，本地 Docker 使用 `SANDBOX_PROVIDER=docker`（默认值），无影桌面使用 `wuying`。升级前请检查实际部署环境的配置。旧值 `kubernetes` 会在后端加载配置时触发校验错误。仍有工作区留在旧集群时，先用原版本导出并核对数据，再切换执行环境。

发布 v2 前，在每个部署的后端进程环境核对以下四项。

- 模型目录的 `models[].max_tokens` 是单次输出额度，按声明原样发送，可以高于内置值，须在供应商上限之内。上游模型 ID 精确匹配时，旧的 4096、8192 等低值会缩短回复。未声明时取产品档位或按模型 ID 推断的额度，且不超过上下文窗口的一半。单独用 `context_limit` 设置上下文窗口。Anthropic 启用思考预算时，实际输出额度还要给思考预留空间。可在已加载目标环境变量的 `backend/` 中查看默认请求额度，命令只打印模型 ID 和 token 数。
- 模型名不再决定请求通道。未声明 `channel` 的模型一律走 Chat Completions，固定对话模型也走 Chat Completions。原先依赖 `gpt-5.x` 自动走 Responses API 的网关，须在该模型的 `models[]` 条目里声明 `"channel": "responses"`。仓库内的 `deploy/` 配置和示例配置都没有列出 `gpt-5.x` 模型。
- `SANDBOX_PROVIDER` 接受 `docker`、`wuying`，忽略首尾空白和大小写。空环境变量保留配置文件的选择。
- `AGENT_TUNING_WORKSPACES` 如有设置，须至少列出一个工作区。要将已打开的某项开关放到所有工作区，可显式写 `AGENT_TUNING_ROLLOUT_<开关>=all`。单开关名单优先于全局名单。
- 以下开关已删除，对应改动在所有工作区生效：`relaxed_prompt`、`consistent_prompt_rules`、`tool_name_listing`、`skill_reload_dedupe`、`prune_stale_skill_copies`、`unified_base_prompt`、`batch_tool_fetch`、`resident_tool_promotion`、`unified_skill_registry`。配置文件 `agent_tuning` 下的同名布尔值和 `AGENT_TUNING_<开关>` 变量会被忽略，可在下次改配置时删除。`agent_tuning.rollout` 中的同名条目和 `AGENT_TUNING_ROLLOUT_<开关>` 变量会使配置加载失败，发布前须删除。

```sh
python -c 'from core.config import get_config; from agent.model.llm import request_output_tokens; print(*[(m.id, request_output_tokens(m.id)) for m in get_config().models], sep="\n")'
```

v2 审查修复（[第五次](plans/v2-review-fixes.md)、[第六次](plans/v2-review6-fixes.md)、[第七次](plans/v2-review7-fixes.md)、[第八次](plans/v2-review8-fixes.md)、[第九次](plans/v2-review9-fixes.md)的修复计划）随 v2 一起发布，另按下面几项准备。

- **迁移。** 相对 main，v2 多 10 个修订，`alembic upgrade head` 一次升到位：
  - `va719d3c82ef`、`im24a7c9e31f`、`cb24e8a7d319`、`fx07a3b562cd`，媒体计费；
  - `mx08d1a4c7e9`、`mg09c4e7a2b1`，合并 main 的分支；
  - `mr6d2b9e4a17`，新表 `model_request_contents`；
  - `pg5e2c8a1f93`，`permission_rules.execution_space_kind`；
  - `rl7c4e1a9d35`，Driver 行记下运行服务的回合与进展；
  - `ix791c1803e3`，给 `video_jobs`、`memory_index_state`、`model_request_contents` 各加一个查询索引，并把 `model_request_contents` 已有行的保留期从升级时刻重新算起。PostgreSQL 上并发建立索引，不阻塞写入，建索引前先提交此前修订的事务。

  两个已有修订的注意事项（只记在这里，不改迁移）：
  - `cb24e8a7d319` 加列时对 `usage_events` 持排他锁，直到它的两次回填和一次非并发建索引所在的事务提交。期间所有计费读写等待，时长随 `usage_events`、`video_jobs`、`external_effects` 的大小增长。`ix791c1803e3` 建索引前先提交，这把锁在该修订提交时就释放。
  - `im24a7c9e31f` 的降级直接删除 `image_charge_reservations`，未结算的预留随之丢失：正在生成的图片不再扣费，预留额度也不再计入余额和上限。只在该表为空时降级。

  按[发布可用性要求](#发布可用性要求)停机切换，活跃执行租约为 0 时新旧进程不重叠。改用蓝绿之前，先读[单租约的新旧版本混用](plans/run-single-lease.md#新旧版本混用)和[持久审批的发布与迁移](plans/durable-approvals.md#发布与迁移)。
- **桌面镜像。** Action Server 升到 `2026.12.11-skill-aliases-yield-to-installs`，含 `2026.12.10-serial-skill-installs-fixed-mcp-deadline`、`2026.12.10-bounded-installs-mcp-deadline`、`2026.12.09-linear-command-guard` 和 `2026.12.08-exact-read-cancel-kill` 的改动，需重建镜像。新后端也能在旧桌面上工作，见[无影沙箱](WUYING_SANDBOX.md)的同名五节。快照脚本要用桌面上的 `pgrep`、`awk`、`find`、`touch`。
- **客户端。**
  - 新 Web 随后端发布。
  - 权限审批改成提问卡片。新 App 上架前，旧 App 照样能按选项文字回答，只是看不到工具和范围。
  - 被拒绝的重新生成和忽略返回 409。详情现在是 `{code: "TRANSCRIPT_CONFLICT", message}`，新 Web 和新 App 据此提示并重新加载记录，旧 App 照旧显示通用文案。撤销被新消息取代时返回 409 `REVERT_SUPERSEDED`。
  - 第六次审查的 App 修复要等新 App 上架才生效，包括：发送时清空输入框（K1）、管理员试用模板（K2）、审核队列与用量卡片（K8–K11）、暂停卡片的倒计时（A3）。审批标题改成纯文本显示（A6）是安全修复，因为标题是模型写的 bash 命令。新 App 上架前，旧 App 仍按 Markdown 渲染它。
- **第七次审查修复带来的变化**，发布前逐项核对：
  - **API 密钥只在 `/v1` 接受。** `/api` 上带密钥（`Authorization: Bearer obx_sk_…`）的请求返回 401「API keys are accepted only by the /v1 API」。发布前和持有密钥的合作方确认他们只调用 `/v1`。
  - **刷新 Cookie。** 每次刷新都会轮换，旧 Cookie 30 秒后失效。`PUBLIC_BASE_URL` 是 https 的部署 Cookie 才带 `Secure`：gw2 已设置，AWS 发布前确认。`RATE_LIMIT_LOGIN` 不再读取，可以删除。
  - **存储配额生效。** 每人每工作区默认 5 GiB（`OSS_USER_QUOTA_BYTES`，设为 0 关闭），按 OSS 实际大小统计本人已就绪、非临时的文件，超出返回 413 `STORAGE_QUOTA_EXCEEDED`。发布前在生产库统计超过配额的用户，他们发布后无法再上传。确认上传多一次桶内复制，OSS 单次复制上限约 1 GB，接近 1 GB 的文件可能在确认时返回 409。新 Web 和新 App 有配额文案，旧 App 显示通用错误。
  - **删除的路由。** 容器预览代理、预览令牌和 `/api/assets/{id}/download` 都已删除，没有客户端调用它们。
  - **定时任务。** 运行中的标记改为租约，每 60 秒续期，5 分钟失效；启动时不再清除标记。旧进程不续租，所以先停旧进程再启新进程，否则旧进程运行超过 5 分钟的任务可能被新进程重跑。被重启打断的运行记为 skipped（`SERVER_SHUTDOWN`），重启后重跑同一槽位。
  - **推送清理。** 内部任务 `push_prune` 每 10 分钟运行一次，每次最多 3 秒，按主键继续上次停下的位置，每天从头扫一遍，删除过期 30 天以上的推送。发布后第一遍要分几次运行才能清完积压。
  - **语音通话（计费强制模式）。** 通话期间预留尾量加最多 1 元。尾量是两次回复的费用，按最近一次回复的用量估算。滚动发布时，旧进程上超过 5 分钟没有进度的通话会被标记失败，按最后保存的用量计费，不会重复扣费。
  - **快照。** 默认快照仓库每天清理 7 天前的对象，超过约 7 天的快照不能再回退或查看差异。项目里任一会话有运行时，回退返回 409。
  - **项目删除。** 删除项目会一并删除其中的会话和定时任务；有运行中的会话或助手会话时拒绝删除。
- **第八次审查修复带来的变化**，发布前逐项核对：
  - **登录锁定生效。** 同一账户连续输错 5 次锁定 15 分钟，期间返回 423 `AUTH_ACCOUNT_LOCKED`，输对密码也被拒绝。v2 采用 main #406 的做法，只在 SQLite 上多一句 `BEGIN IMMEDIATE`。把 v2 合入 main 时：`auth/routes.py`、`db/repository/user_repo.py` 取 v2 的版本；`db/repository/interfaces.py` 在 v2 上已删除，保持删除。
  - **上传链接上限。** 每人每工作区同时最多 50 个未确认的上传链接（6 小时有效），超出返回 429 `CONCURRENT_UPLOAD_QUOTA_EXCEEDED`。每日内部任务 `asset_upload_sweep` 处理链接过期 6 小时到 2 天 6 小时之间的上传：仍未确认的放弃并删除，已确认的删除上传键。发布前就有的、更早的未确认上传不会被清理。
  - **`/v1/files` 计入配额。** 超出配额返回 413 `STORAGE_QUOTA_EXCEEDED`。发布前告知合作方，合作方文档下一版要补上这个错误码。
  - **语音通话准入。** 余额要够尾量才能接通，否则拨号前返回 4029。尾量约为 Audio 模型 56.5 积分、Omni 12.6 积分。余额低于尾量的用户以前能接通（结束后可能透支），发布后无法接通。
  - **新错误文案。** `AUTH_ACCOUNT_LOCKED` 的文案在新 Web、新 App 和 main #406 之后的 App 里，更早的 App 显示服务端返回的英文原句。`CONCURRENT_UPLOAD_QUOTA_EXCEEDED` 的文案在新 Web 和新 App 里：Web 的资源中心一直显示；聊天框在第九次 S1 之前只显示「上传失败」，现在显示原因。没有这条文案的旧 App 显示「请求过于频繁，请稍后再试。」
- **第九次审查修复带来的变化**，发布前逐项核对：
  - **上传失败归还名额。** 新 Web 和新 App 在上传或确认失败后删除这次的上传记录，不再占着上限 6 小时；Web 每个标签页同时最多上传 4 个文件，其余排队。聊天框里失败的文件显示原因，移除后才能发送。旧 App 上传失败仍占名额，直到新 App 上架。
  - **删除会话的通知。** `session.deleted` 发给会话所在工作区中在线的成员，由出站过滤逐人判断。删除共享会话后，其他成员的侧栏实时去掉它，不必刷新。
  - **定时任务与助理。** 已归档任务的运行在 Driver 结算时结束；还没开始的运行连同输入一起取消，原因记为 `ASSISTANT_TASK_ARCHIVED`。用户停止的运行释放后，停止期间完成的定时结果随即追加。「任务完成」「任务失败」的通知与以前相同。
  - **模糊编辑。** 去掉 `indentation_flexible` 策略。`replace_all` 不再采用只剩一个词或只有空白的宽松匹配，这时报「找不到 oldString」，模型要改用原文。
  - **语音通话。** 建立失败时结束通话和释放预留在一个事务里；清扫已结束的通话，挂断时保留清扫的记录与扣费，不再改写。
- **平台插件。** 工具模块的旧路径 `tool.<旧名>` 已删除（[ADR-0003](decisions/0003-import-moved-modules-by-owner.md)）。在每台主机后端工作目录的 `.openbox/plugins/`、`.openbox/tools/`、`.openagent/tools/` 里查 `from tool.`、`import tool.`，按旧路径导入的改成所属包的路径，例如 `tool.tool` 改为 `tool.framework.tool`。漏改的插件加载失败并记警告，其余插件照常加载。
- **发布时数两个数**，写进本页的发布记录：
  - gw2 上 `permission_rules` 里 `project_id IS NULL` 的规则数，以后是否清理以它为依据；
  - 非终态的 `task_handoffs` 行数。代码已删，表还在。
- **可选配置。**
  - `MAX_ACTIVE_SUBAGENTS_PER_TREE`：一棵子 Agent 树上同时执行的子 Agent 上限，默认 10。
  - `TRANSCRIPT_PARITY_SAMPLE_RATE`：会话记录抽样比对的比例，默认 0.001，0 关闭。
  - `MODEL_REQUEST_RETENTION_DAYS`：`model_request_contents` 里的请求正文在最后一次被引用后保留的天数，默认 30，最少 2。每日的内部任务 `model_request_contents_prune` 按它删除。迁移 `ix791c1803e3` 让已有行从升级时刻起算，第一次运行不会删掉升级前的请求还在引用的正文。
- **回退。**
  - 退回上一版之前，先把未应用的审批卡片标为取消，做法见持久审批的[发布与迁移](plans/durable-approvals.md#发布与迁移)。回退信号见单租约的[回退](plans/run-single-lease.md#回退)。
  - 数据库升到这些修订后，旧镜像不认识它们。照 12-07 的做法，用认识新修订的回滚镜像，或恢复发布前的转储。
- **所有环境换完之后**再做三件事：单租约步骤 5（停止镜像写入、删旧列）、重构 15 的第 5 步、持久审批 D2（删旧接口和关闭扫描）。

### 2026-09-08 19:30：A5 二期 P2（desktop_login 工具 + dev-browser 技能前置检查）

- AWS：`20260908-a5p2-499e8a9`（backend + frontend）；gw2：backend `20260908-a5p2-499e8a9`，frontend 未动（同上一条）。无迁移。
- 桌面侧：`/opt/openbox/skills/dev-browser/SKILL.md` 已按 main 同步到 15 台桌面。

### 2026-09-08 19:10：A5 二期 P1（云电脑登录态卡组 + 定时探活）

- AWS：`20260908-a5p1-9848834`（backend + frontend）。gw2：backend `20260908-a5p1-9848834`，**frontend 未动**（仍为队友钉的 `20260908-landing-8b80e28`，其提交 `8b80e28` 不在 main）。
- 无新迁移（仍 `b8e3f5a7c9d1`）。新增内部任务 `desktop_login_probe`（6h）。
- 两边 `docker-compose.override.yml` 的 backend 行已改到本 tag；gw2 的 frontend 行未改。

### 2026-09-08 18:20：A5 二期 P0（云电脑登录态）

- 两边 backend `20260908-a5p0-f160cf7`（`main@f160cf7`），迁移 `b6d1e2f3a4b5 → b8e3f5a7c9d1`（`platform_accounts` 加 `desktop_id`、`probe_detail`）。gw2 发布前备份 `backups/pre-a5p0-20260908181953.sql.gz`。
- **两边现在都有 `docker-compose.override.yml` 钉 backend 镜像**（AWS 的钉在 `20260908-d1-a0fd70a`、gw2 的钉在 `20260908-browser-4a9725f` 之后又被改过），`.env` 的 `OPENBOX_IMAGE_TAG` 对 backend 已不生效；本次把两边 override 的 backend 行改到本 tag（各留 `.bak-<戳>`）。gw2 的 override 还钉了 frontend `20260908-landing-8b80e28`，本次未动前端。
- EC2 → gw2 传镜像改为 `docker save | gzip > /tmp/x.tgz` → `scp` → `docker load`（管道直传会卡）。
- 验证：gw2 容器内对用户工作空间跑桌面登录态探活 1.4 秒返回，三站 `bound`，`desktop_events` 有 `platform.probe`。

### 2026-09-08：A5 技能同步到全部云桌面

- 15/15 台（含共享桌面与 prewarm）`/opt/openbox/skills/{video-production,douyin-publish}` 已同步到 `origin/main` 版本；旧目录备份在各桌面 `/opt/openbox/backups/`。下发方式见 `4bb0d546:docs/A5_AUTHORIZATION_CENTER.md` §9.5。
- 库里 4 条 `running` 桌面在阿里云已不存在（`InvalidDesktopId`）：`ecd-iu2s0ki7ez79l46sm`、`ecd-ahkizte0nthlevmrn`、`ecd-ghjuuilmgiylybv0u`、`ecd-ahkizte0nsxv3r30i`。

### 2026-09-07：A5 授权中心（抖音开放平台 OAuth + H5 投稿）

- **17:05 第三版（P2）**：两边 `20260907-a5p2-4667a8c`（`main@4667a8c`，含队友 `4a9725f` 的浏览器运行时修复），新增 `douyin_publish` 工具与 `douyin-publish` 技能，后端依赖加 `segno`。**注意**：gw2 上多了一个 `docker-compose.override.yml`（队友 16:48 用它把 backend 镜像钉在 `20260907-browser-4a9725f`），`.env` 的 tag 对 backend 不再生效；本次把 override 里的 backend 镜像改成本 tag（备份 `docker-compose.override.yml.bak-<戳>`）。后续发 backend 要同时改 override 或删掉里面的 `image:` 行。
- **16:30 第二版**：两边升到 `20260907-a5-12ad18f`（`main@12ad18f`，无新迁移）——投稿 schema 对齐抖音官方序列化、优先 `get_share` 短链、账号行显示预计到期。
- 两边统一标签 `20260907-a5-a043dea`，源码提交为 `main@a043dea`（含 origin/main 的订阅桌面工作 `129e758`/`579b3af`）。EC2 `/opt/openbox/build-main` 构建，`docker save | gzip | ssh gw2 docker load` 传输（约 47s）。
- 数据库迁移 `a4b6c8d0e2f5 → a5c0d1e2f3a4`（新表 `platform_accounts`、`publish_jobs`、`notifications`），启动时自动执行；两边发布前均有 `backups/pre-a5-<戳>.sql.gz`。
- gw2 `config/backend.env` 新增 `PUBLIC_BASE_URL`、`DOUYIN_CLIENT_KEY`、`DOUYIN_CLIENT_SECRET`（15:42 追加，随本次重启生效）；AWS 未配抖音键，`/api/platforms` 上该平台 `configured=false`，`/api/webhooks/douyin` 返回 503 `douyin not configured`，属预期。
- 公网验证：`POST https://ai.bossipai.com.cn/api/webhooks/douyin` 的 `verify_webhook` 回 `{"challenge":…}`；错签名事件 401；`/api/platform-accounts/douyin/callback?state=bad` 302 到 `/app/auth-center?platform=douyin&error=PLATFORM_STATE_INVALID`；前端 `index-Bg0WoWVO.js` 含 `auth-center` 路由。
- 顺带：`backend/.openbox/skill_jobs.db` 已从仓库移除并忽略（`d1f8bdc`）。

### 2026-09-06：支付宝 App Pay 服务端签名接口（上一版本记录）

- 阿里云生产后端已更新为 `openbox-backend:20260906-app-pay-f9247f1`；在本机以 `--platform linux/amd64` 构建，镜像 manifest ID 为 `sha256:1094bd9f7cfa1092e5c34c75350983f7ccad5aa42bdafbd02da177f45849654f`。
- 构建基线不是单独的 `main@49ba4ff`：发布复核发现生产旧标签还包含 `c8fea7f` 的预热池购买门禁与续费保护，因此先将该分支相对 main 的 14 个后端文件逐文件恢复并用 `git diff c8fea7f` 核对完全一致，再叠加 App Pay。中间镜像 `20260906-app-pay-6310856` 已被本标签纠正替换，不能作为后续基线。
- 前端代码未改。线上 compose 使用统一 `OPENBOX_IMAGE_TAG`，因此将原 `openbox-frontend-v2:20260906-a3-c8fea7f` 的同一 image ID 仅追加新 tag 后重建；没有重新构建或替换前端内容。
- 后端增加 `POST /api/billing/orders/{order_id}/app-checkout`，为 Android/iOS 官方支付宝 SDK 生成服务端 RSA2 签名 payload。商户私钥继续只从服务器 secret 读取；App SDK 返回值不作为到账证据。
- 本次无数据库迁移，发布前后均为 `f3a5b7c9d1e4 (head)`；未修改 `backend.env`、支付密钥或业务数据。
- 发布前 billing + fleet + migration 相关回归 `183 passed`；全量 unit 为 `1457 passed / 5 failed`，剩余 5 项全部位于本次未改动且依赖本机私有配置的 video 模型断言，已保留为既有测试债，不影响本次支付/舰队回归。
- 生产 `backend/frontend/postgres/redis` 均 healthy；公网首页与 Logto config 为 200；新 App Pay 路由未登录请求由发布前 404 变为 401，证明路由已在公网生效，容器内路由断言同时通过。
- 最终发布备份：`/opt/openbox/backups/20260906-app-pay-f9247f1/activation-223456/`，含 `.env`、后端配置、两份 compose 与 PostgreSQL custom-format dump；中间切换的备份也保留在 `backups/20260906-app-pay-6310856/`。回滚标签为 `20260906-a3-c8fea7f`，旧镜像仍保留。OSS 中转对象已在每次发布结束后删除。

### 2026-09-06：正式价格与项目名称修复（上一版本记录）

- 阿里云前后端镜像已更新为 `20260906-project-prices-4cd8725`，源码提交 `4cd8725`；数据库升级至 `f3a5b7c9d1e4`。
- 清空 `config/backend.env` 的 `BILLING_PLANS_FILE`，恢复专业版 599 元/月、7188 元/年，旗舰版 2100 元/月、25200 元/年。`BILLING_MODE=shadow` 保持不变。
- 注册创建的默认项目统一命名为“默认空间”，补修 1 条遗留 `Default` 记录；项目列表按创建时间倒序，时间相同时按 ID 倒序。
- 以本次发布前实际容器为准，保留 `WUYING_MODE=per_user`、`WUYING_ROUTING=per_desktop`、`POOL_ENABLED=true`、`POOL_AUTO_PURCHASE=false`。桌面池此前已由另一项更新启用，本次没有改动该开关；仅修改套餐目录环境变量。9 个无影相关源码文件内容一致，原 12 条桌面记录及归属关系保留。
- 189 项相关测试通过；先在数据库副本验证迁移。浏览器确认“默认空间”、月付/年付原价、原专业版有效期和 290 积分余额；已支付的 0.10 元测试订单与订阅快照保持不变。前后端健康检查通过。
- 本次配置和数据库备份：`/opt/openbox/backups/20260906-project-prices-4cd8725/activation-101803/`。回退代码时可先用本次镜像执行 `alembic downgrade e2f4a6b8c0d2`，该数据修复迁移的回退不会重新改回英文名称。

### 2026-09-06：阿里云积分与支付宝首次发布（历史记录）

- 发布目标为 **`https://ai.bossipai.com.cn` / `i-uf66pcsepxpc23v5qsts`**。
- 前后端镜像：`20260906-billing-fleet-aaf1fff`，代码提交 `aaf1fff`，本地构建 `linux/amd64` 后传入服务器。
- 此版本合并积分/支付宝代码与阿里云原有 `60a7d59` 桌面池代码；不能用只包含 billing 的旧镜像覆盖该环境。
- 数据库由 `a3f1e5c7d9b2` 升至合并版本 `e2f4a6b8c0d2`。先在数据库副本验证，原用户、工作空间、对话、项目、桌面和桌面池数据保持一致。
- 保留 `WUYING_MODE=per_user`、`WUYING_ROUTING=per_desktop`、`POOL_ENABLED=false`、`POOL_AUTO_PURCHASE=false` 及所有原运行配置。9 条桌面记录与归属关系保留；未执行真实桌面关机/开机操作。
- 支付通知为 `https://ai.bossipai.com.cn/api/billing/webhooks/alipay`，支付返回为 `/app/billing/orders`。密钥独立放在服务器 `secrets/alipay/`，以只读方式挂载，未打入镜像。
- 首次发布时按用户要求保留专业版 **0.10 元**、旗舰版 **0.20 元**测试价格；`BILLING_MODE=shadow`，模型用量记账但不扣余额。当前价格见上方更新记录。
- 验证：前端 205 项、后端相关 195 项测试通过；公网前端与构建产物一致，支付宝真实签名查询成功，公网回调拒绝无效签名。尚未实际付款。
- 配置和数据库备份位于服务器 `/opt/openbox/backups/20260906-billing-fleet-aaf1fff/`。新增 billing 表后回退旧镜像时，不要直接执行旧镜像的 `alembic upgrade head`；旧镜像不能识别新迁移编号。

AWS 在目标纠正前已更新到 `20260906-billing-9bfb283`，本次阿里云发布没有回退该更新。两边配置、数据库和支付通知域名各自独立。

请求链路（两边一致）：

```
浏览器 → 反向代理 → frontend 容器(nginx)
                      ├── /        静态 SPA
                      ├── /api/    proxy_pass → backend:8080
                      └── /ws/     proxy_pass → backend:8080（WebSocket 升级）
```

`frontend-v2` 不内嵌后端地址：`VITE_API_URL` 留空即走同源 `/api`，由 nginx 反代。

## 二、服务器目录与配置文件

两台机器的 `/opt/openbox/` 布局相同：

```
/opt/openbox/
├── docker-compose.yml            # 编排主文件（★ 目前只存在于服务器，未进仓库）
├── docker-compose.override.yml   # 各环境差异（端口绑定 / 挂载凭证 / 镜像钉版）
├── .env                          # OPENBOX_IMAGE_TAG（已过期，镜像以 override 钉版为准）、OPENBOX_DB_PASSWORD
├── config/
│   ├── backend.env               # 后端环境变量（★ 与本地 backend/.env 同构）
│   └── openbox.json              # 模型/供应商配置（★ 与本地 backend/openbox.json 同构）
├── secrets/
│   ├── aliyun-config.json        # 后端调用阿里云用的 AK（挂到 /run/secrets/）
│   └── wuying_ed25519            # 无影 relay 隧道私钥
└── src/                          # 仅 AWS 开发机有：git checkout，用于就地构建
```

### 各文件与本地的对应关系

| 服务器文件 | 本地对应 | 是否入库 | 说明 |
|---|---|---|---|
| `config/backend.env` | `backend/.env` | ❌ 忽略 | 同构。模板见 `backend/.env.example` |
| `config/openbox.json` | `backend/openbox.json` | ❌ 忽略 | 同构。模板见 `backend/openbox.jsonc.example` |
| `.env` | 无 | ❌ | `OPENBOX_IMAGE_TAG`（gw2 上已过期，镜像以 override 钉版为准）和 `OPENBOX_DB_PASSWORD`；轨迹发布后另有 `OPENBOX_TRACE_DB_PASSWORD`、`COMPOSE_FILE`（见 `deploy/gw2/env.example`） |
| `secrets/*` | 无 | ❌ | 密钥，永不入库 |
| `docker-compose.yml` | 无 | ❌ | **仅存在于服务器**，见下方「已知问题」 |

`backend.env` 当前约 49 个键，覆盖：LLM（`OPENBOX_MODEL/API_KEY/BASE_URL`）、无影沙箱
（`WUYING_*`，约 20 个）、Logto（`LOGTO_*`）、OSS、Blob、DB/Redis、JWT、Tavily 等。

### compose 注入的环境变量（覆盖 `backend.env` 同名键）

`docker-compose.yml` 的 `environment:` 优先级高于 `env_file:`，这几个键以 compose 为准：

```yaml
DATABASE_URL: postgresql+asyncpg://openbox:${OPENBOX_DB_PASSWORD}@postgres:5432/openbox
REDIS_URL:    redis://redis:6379/0
WUYING_ENDPOINT: http://host.docker.internal:18001
LOGTO_REDIRECT_URI:             https://ai.ueejavelin.org/callback   # 生产为 ai.bossipai.com.cn
LOGTO_POST_LOGOUT_REDIRECT_URI: https://ai.ueejavelin.org            # 生产为 ai.bossipai.com.cn
```

改 Logto 的 **endpoint / app id / secret** 要动 `config/backend.env`；
改**回调地址**要动 `docker-compose.yml`。

## 三、发布流程

后端容器启动命令是 `alembic upgrade head && uvicorn ...`，**迁移在启动时自动执行**。

### AWS 开发机（有源码，就地构建）

```bash
cd /opt/openbox/src && git pull
docker build -f backend/Dockerfile -t openbox-backend:<TAG> .
docker build -t openbox-frontend-v2:<TAG> frontend-v2/
cd /opt/openbox && sed -i "s/^OPENBOX_IMAGE_TAG=.*/OPENBOX_IMAGE_TAG=<TAG>/" .env
docker compose up -d
```

> 轨迹 worker 拓扑（§五）上线后，AWS 开发机的 `config/backend.env` 必须设 `TRAJECTORY_OSS_INTERNAL=false`：worker 默认走 OSS 内网端点，
> 该端点只在阿里云内可达，AWS 上访问不到。

### 阿里云生产机（无源码，镜像装载）

生产机**没有登录任何镜像仓库**，镜像靠 `docker save` → 传输 → `docker load`。
Tag 规则：`<日期>-<批次>-<git短sha>`，例如 `20260904-a2-d9d7401`。

本地构建须指定 `linux/amd64`（Mac 是 arm64，服务器是 x86_64）：

```bash
docker build --platform linux/amd64 -f backend/Dockerfile -t openbox-backend:<TAG> .
docker build --platform linux/amd64 -t openbox-frontend-v2:<TAG> frontend-v2/
docker save openbox-backend:<TAG>     | gzip -1 > backend.tgz
docker save openbox-frontend-v2:<TAG> | gzip -1 > frontend.tgz
```

生产机 22 端口只放行构建机 `54.254.36.226`，本地无法直接 scp。可走私有 OSS 中转
（同区 `cn-shanghai` 桶 + 内网端点，快且免流量），服务器端不留任何凭证：

```bash
aliyun ossutil cp -f backend.tgz oss://<私有桶>/_deploy-tmp/<TAG>/backend.tgz --acl private
aliyun ossutil presign oss://<私有桶>/_deploy-tmp/<TAG>/backend.tgz \
  --expires-duration 2h -e https://oss-cn-shanghai-internal.aliyuncs.com
```

然后在生产机（云助手）执行：

```bash
curl -sS -o /tmp/b.tgz '<预签名URL>' && gunzip -c /tmp/b.tgz | docker load && rm -f /tmp/b.tgz
cd /opt/openbox
cp config/backend.env config/backend.env.bak-$(date +%Y%m%d%H%M%S)
cp .env .env.bak-$(date +%Y%m%d%H%M%S)
sed -i "s/^OPENBOX_IMAGE_TAG=.*/OPENBOX_IMAGE_TAG=<TAG>/" .env
docker compose up -d --no-deps <实际变更的服务>
```

**用完请删除 OSS 临时对象。**

> 2026-09-07 起 gw2 的 override 钉住 backend、frontend 镜像，`.env` 的 `OPENBOX_IMAGE_TAG` 已不决定运行的镜像（2026-09-14 仍是过期的
> `20260912-videourl-961075e`）；换镜像请改 `docker-compose.override.yml` 的 `image:`。

### 发布可用性要求

当前 gw2 是单机 Compose：frontend 独占宿主机 `:80`，backend 也只有一个实例。因此
`docker compose up -d` 同时替换 backend/frontend 时一定存在无 upstream 的窗口，公网会
短暂 502。2026-09-07 10:22 已实际发生一次。发布必须遵守：

1. **禁止例行发布直接执行裸 `docker compose up -d`。** postgres/redis 不得跟随应用
   发布重建，只允许显式指定真正变更的服务。
2. 仅后端变更时执行
   `docker compose up -d --no-deps backend`，轮询 backend health 到 healthy 后再做公网 API
   验证；不要因为统一 tag 而重建内容未变化的 frontend。
3. 仅前端变更时只替换 frontend。当前固定 `:80` 的单实例拓扑仍会有短暂断档，发布前应
   明确维护窗口；替换后必须等 frontend healthy，再验证公网首页与静态资源。
4. 前后端都变更时按 **backend → 等待 healthy → frontend → 等待 healthy** 串行切换，
   不得同时重建。该做法只能缩短并隔离断档，不能实现真正零停机。
5. 每次切换前创建配置与数据库的版本化备份，并记录旧 tag；切换期间持续探测首页和一个
   API，任一服务未在预期时间内 healthy 就立即恢复旧 tag。
6. 前端镜像应在替换容器**之前**核对预计运行时环境，并通过 loopback 临时实例验证。
   浮动 `nginx:alpine` 可能拉到与线上不同版本；本次不升级运行时时用 `NGINX_IMAGE`
   固定线上版本，不应等容器替换后才发现基础镜像环境变化。

彻底解决方案是把 gw2 入口改为**宿主机稳定 Nginx + 蓝绿应用端口**（或迁移到支持至少
2 个副本滚动更新的编排平台）：新版本先在备用端口启动并通过 health check，再原子切换
upstream、reload Nginx，最后停止旧版本。完成蓝绿前，前端发布不能宣称零停机。

### 验证

```bash
docker compose ps                       # backend / frontend 应为 healthy
curl -s -o /dev/null -w "%{http_code}\n" https://ai.bossipai.com.cn/
curl -s https://ai.bossipai.com.cn/api/auth/logto/config | jq
```

### 回滚

旧镜像会保留在机器上，回滚只需改回 tag：

```bash
cd /opt/openbox
cp config/backend.env.bak-<戳> config/backend.env    # 若改过配置
sed -i "s/^OPENBOX_IMAGE_TAG=.*/OPENBOX_IMAGE_TAG=<上一个TAG>/" .env
docker compose up -d
```

## 四、已知问题

### 1. 生产 compose 未纳入版本管理

`/opt/openbox/docker-compose.yml` 与 `docker-compose.override.yml` 只存在于两台服务器上。
仓库根目录的 `docker-compose.yml` 是**本地开发用**的另一份（从源码 build、挂
`docker.sock`、前端构建目录为 `frontend-v2/`），**不是线上那份**，不要混用。

### 2. 生产代码没有对应的 git 提交（2026-09-04 发现）

生产库的 alembic 版本停在 `f7b9d1e3a5c8`，而该 revision 及以下 5 个迁移
在本地、GitHub 两个远程、AWS 构建机的 checkout 中**均不存在**：

```
c3e5f7a9b1d4_workspace_core            e6a8c0d2f4b7_workspace_cloud_desktops
d4f6a8b0c2e5_workspace_business_scope  c1d3e5f7a9b2_add_desktop_channels
f7b9d1e3a5c8_prepaid_desktop_metadata
```

镜像 tag 里的 `d9d7401`（以及 `bf568d0`/`e9ec7ff`/`f0b7540`/`a789456`）都不是任何
仓库中的提交。**该版本代码从未入库，唯一副本在镜像内。**

后果：直接用 `main` 构建并部署会导致 `alembic upgrade head` 报
`Can't locate revision identified by 'f7b9d1e3a5c8'` 而无法启动；即使能启动，也会
造成 workspace/云桌面模块的功能回退。

恢复办法（backend 的 Dockerfile 是 `COPY . .`，源码在镜像 `/app` 内）：

```bash
docker create --name recover openbox-backend:20260904-a2-d9d7401
docker cp recover:/app ./recovered-src
docker rm recover
```

**在把这份代码整理入库之前，不要从本地向生产发布。**

> **2026-09-04 更新**：上述 5 个迁移与对应代码已随 `main`（`b1f77ae`）入库并推到 GitHub；生产 gw2 已用 `main` 构建的 `20260904-main-b1f77ae` 部署，库升到 `c3e5a7b9d1f4`。本条已解决，可直接从 `main` 构建发布。构建走 AWS 机的 `/opt/openbox/build-main`（`git worktree`，不动 `src/` 的本地改动），传输用 `docker save | gzip | ssh gw2 docker load`（EC2 的 `/root/.ssh/gw2ship`）。


## 五、会话轨迹 worker

生产发布、指标、恢复演练和保留策略见 [gw2 运行手册](../deploy/gw2/RUNBOOK.md)，轨迹架构见 [SPEC](trajectory-rearch/SPEC.md)。

## 六、升级 v2 后恢复旧版视频补发占位

旧版补发流程可能在已写入 `direct-delivery`、尚未交付成片时退出。占位中没有进程身份、领取时间或租约。先在使用部署数据库配置的 `backend/` 目录清点历史占位。

```bash
python -m video.reconcile_submission --legacy-direct-deliveries
```

将所有仍运行旧版补发代码的后端和恢复 worker 排空并停止，确认旧进程已退出后执行恢复。新版 worker 可以同时运行。可附加 `--owner <用户 ID>` 和 `--job <视频任务 ID>` 缩小处理范围。

```bash
python -m video.reconcile_submission --legacy-direct-deliveries --submitter-stopped
```

`recovered` 是本次修复数量。工具在同一事务中核对所属会话、视频任务、素材和旧消息。已交付的成片卡只回填回执，能确认归属的旧交换用于补齐缺失内容。忙碌会话或素材不可用时，任务列在 `pending`，条件恢复后可重跑。历史卡片或消息证据互相冲突时，原占位保留在 `conflicts`，供人工核对。已修复的任务再次运行时自动跳过。该入口只恢复聊天投递，扫描包含超过七天的历史占位。

## 七、列出待人工核对的外部副作用

副作用账本把结果无法自动确认的外部调用（已发往供应商、查询不到结果的图片任务，以及云桌面上结果未知的操作）停在 `manual_review`。这个状态是终态：恢复扫描不再查询，也不会重发。目前没有管理页面或 API 读取这些行，在部署主机的 compose 目录用只读查询列出：

```bash
docker compose exec -T postgres psql -U openbox -d openbox -c "
SELECT e.id, e.tenant_id, e.session_id, e.adapter, e.provider, e.operation,
       e.provider_handle, e.last_error, e.reconcile_count, e.updated_at
FROM external_effects e
WHERE e.state = 'manual_review'
ORDER BY e.updated_at DESC
LIMIT 100;"
```

某一行的阶段记录（提交、受理、每次对账的依据）按顺序读 `external_effect_evidence`：

```bash
docker compose exec -T postgres psql -U openbox -d openbox -c "
SELECT sequence, phase, evidence, created_at
FROM external_effect_evidence
WHERE effect_id = '<上一条查询的 id>'
ORDER BY sequence;"
```

拿 `provider` 和 `provider_handle` 到供应商控制台核对结果。云桌面类适配器（`sandbox_tool`、`sandbox_preparation`、`sandbox_runtime`、`computer`，沙箱插件登记为 `owner_acknowledgeable`）属于助理 Task 的行，由所有者看过桌面后在助理里确认，转为 `failed` 并记下确认人（`acknowledge_effects`）；不要手工改状态。其余行没有放行入口，核对结论记在运维记录里。[副作用账本](../backend/agent/effect_ledger.py) · [桌面适配器](../backend/sandbox/plugin.py) · [媒体通道与恢复](media.md)
