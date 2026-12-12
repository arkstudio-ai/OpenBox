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

## 2026-12-09 19:49 gw2 → `20261209-h3-queue-status-b1b27aeb`（backend）

- `b1b27aeb` 修正制作页详情、历史列表和分镜卡的 H3 排队判断。制作接口返回 `status=working` 和 `queue_status=queued`，现有 App 继续轮询，分镜卡使用内置的「等待生成」文案。
- 本次通过 107 项定向测试。基于当前生产镜像更新两个已校验的运行文件，前端与队列 Worker 保持原容器。生产候选和切换后的后端均通过排队、生成中和失败三个状态探针。
- 持发布锁备份并校验 RDS 后，在活跃执行租约和语音通话为 0 时切换。登录配置接口在 19:49:29 至 19:49:46 的采样返回 502，19:49:49 恢复 200；首页采样均为 200。
- 配置和 RDS 备份在 `/opt/openbox/releases/20261209-h3-queue-status-b1b27aeb/before-20261209T114738Z.v4PzDA/`。回退时持发布锁恢复备份的 `.env`，再单独重建 backend。

## 2026-12-09 19:16 gw2 → `20261209-h3-dual-8a406587`（backend / task-worker）

- `8a406587` 接入秘塔和星海云的 MiniMax H3 独立队列。两条队列当前各 15 路，可用 `docker compose exec -T task-worker python -m task_queue queue-limit <队列名> [并发值]` 分别查看或调整。业务后端和独立 Worker 共用 RDS，队列和配置保存在 `openbox_tasks` schema。业务库 Alembic 版本仍为 `ct01a1b2c3d4`。
- 基于线上 `20261209-reopen-19facdff` 镜像更新已校验的源码文件和锁定依赖。`video_generate` 仍是 Skill 的入口。语言切换 Skill `production-language` 随镜像保留，已核对文件校验和以及泰语、越南语的产出规则。前端和轨迹 Worker 保持原容器。
- 持发布锁备份并校验 RDS 后，先启动 `task-worker`，再在活跃执行租约和语音通话为 0 时切换 backend。两条队列的线上入队探针均在事务内验证后回滚。登录配置接口在 19:15:49 至 19:16:12 的采样返回 502，19:16:15 恢复 200。期间首页采样均为 200。
- Compose 配置和 RDS 备份在 `/opt/openbox/releases/20261209-h3-dual-8a406587/before-20261209T111345Z.8IlOrD/`。回退 API 时持有发布锁，恢复备份中的 `.env.worker-only`，再单独重建 backend。保留 `task-worker` 和队列表，以便处理已入队的任务。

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

- 内容：分支 `hotfix/gw2-20261128`（`33b2dd48`），从线上正在跑的 `main@d395d1d7` 开出，只带紧急修复：① 项目目录回收只比对本台桌面所属工作区的项目，说不清归属就整轮跳过；回收站按移入时间算 14 天（原来按目录自己的修改时间，用户删的项目会在下一轮被永久删除）；② 19 日的四个热修，11-28 那次从 main 全量构建时丢了：云桌面磁盘满时给出明确提示并把准备记为失败、权限请求 300 秒过期、提示模型把中间文件放在 `$TMPDIR`、pip / npm 缓存放进任务临时目录（`container/cache_api.py`；这次只进镜像，桌面端 02:00–02:35 另行下发）；③ `memory.update` 对不存在的记忆返回 404；④ 英文、越南语推送标题缩到锁屏 24 字符以内，旧记录仍能翻译。这些修复随 PR #242 进过 main，PR #248 把内核重构移出 main 时一起撤掉，PR #256 单独合回：`main@2ac12010` 与 `33b2dd48` 逐文件一致。
- 之后：03:17 和 11:18 两次发布把 gw2 后端换成了内核重构的版本，截至 11-29 下午跑的是 `20261129-kernel-19702f65`。这些代码在 `v2` 分支，不在 main；这两次发布和 02:00–02:35 的云桌面下发都记录在 `v2` 分支的本文件里。在重构合回 main 之前，从 main 构建发布 backend 会把线上的重构版本换掉。
- 部署记录缺 11-23 到 11-28 的几次发布（`20261127-*`、`20261128-media-templates-b39556a2`、`20261128-retire-soda-b18b3a47`、`20261128-bossip-feedback-d395d1d7`），不是本次做的，这里没有补。
- 镜像：backend `openbox-backend:20261129-hotfix-33b2dd48` = `FROM openbox-backend:20261128-bossip-feedback-d395d1d7` 叠 9 个文件（`cron/reaper.py`、`memory/commands.py`、`notifications/templates.py`、`permission/permission.py`、`project/reclaim.py`、`sandbox/manager.py`、`sandbox/runtime_operation.py`、`tool/bash.py`、`/container/cache_api.py`）。叠之前核对线上容器和底镜像里这 9 个文件与 `d395d1d7` 逐字节一致；新镜像里这 9 个文件与 `33b2dd48` 一致，其余文件与底镜像一致；8 个模块可导入。构建目录 `/opt/openbox/releases/20261129-hotfix-33b2dd48/patch/`（`base.sha`、`release.sha`）。trajectory-worker（`20261125-chat-retry-5b822d02-worker`，里面本来就是热修版本）和 frontend 不动。
- 迁移：无，业务库仍是 `mt8b4e6c1a2d`。配置文件未动。
- 过程：持有发布锁；空闲门禁第一次即通过（运行中的对话 0、通话 0、3 分钟内用户消息 0）；`pg_dump` 638M 存 `/opt/openbox/backups/20261129-hotfix-33b2dd48/activation-20261128T174525Z.dump`；只切 backend，healthy；切换后核对运行中容器的 9 个文件与 `release.sha` 一致，`/api/auth/logto/config` 200，worker 和 frontend 的镜像与启动时间都没变。
- 验证：启动后 3 分钟内有 6 个 traceback，全部是 `sandbox.desktop_activation` 的 `PurchaseUncertain: retained desktop missing from ECD`，来自 6 个 `desktop_activations.state = needs_attention` 的工作区，它们从 11-11 / 11-17 起已经重试 410–639 次，跟本次发布无关（这个文件没改）。没有在线上触发一次目录回收或权限过期来验收。
- 回滚：持有 `/opt/openbox/.deployment.lock`，把 `releases/20261129-hotfix-33b2dd48/before-20261128T174525Z/docker-compose.override.yml` 写回，`docker compose up -d --no-deps --timeout 70 backend`；无库回滚。切换脚本 `releases/20261129-hotfix-33b2dd48/activate-backend.sh <新tag> <旧tag> [--no-gate]`。

## 2026-11-22 15:06 gw2 → `20261122-examplesheet-153a613c`（backend + trajectory-worker + frontend），样例引用策略与视频剪辑清单

- 内容：`main@153a613c`（PR #229、#230）。**引用策略**：老板在样例卡上多选一；提示词里一次只给一条样例（自动匹配由 3 条改为 1 条）；样例有参考卡就只给参考卡，没有才退回「样子说明」或做法截断；不再带成品链接；有参考卡的样例不再读「样子说明」。**视频剪辑清单**：视频样例读卡时按成片找到对应的剪辑作业（`video_jobs.request_data` 的 `timeline` / `soundtrack`），整理成清单交给模型，参考卡多出「字体与字幕」「转场与特效」「配乐与配音」三节；清单存 `card_meta.edit` / `edit_lines`，后台样例页可展开看；抽帧改为每秒一张（8–32 张）并补各镜头中点，转写带句子时间。
- **gw2 后端仍是补丁镜像，底版不在 git**：切换前线上 backend 是当天别人发布的 `20261122-downloadretry-5e6afbd4`，提交 `5e6afbd4` 不在远端。本次 `FROM` 该镜像叠 8 个文件（`.openbox/skills/menu-maker/SKILL.md`、`.openbox/skills/poster-maker/SKILL.md`、`api/admin_examples.py`、`light/example_card.py`、`light/example_look.py`、`light/examples.py`、`tool/example_pick.py`，新增 `light/example_edit.py`）；叠之前核对线上 7 个已有文件与 `main@81105ced` 逐字节一致。**对方若再从自己的底版发后端，这 8 个文件会被冲掉**，除非先把热修合进 main 再从 main 发。
- 镜像：backend `openbox-backend:20261122-examplesheet-153a613c`；trajectory-worker `openbox-backend:20261122-examplesheet-153a613c-worker`（`FROM 20261122-voice-vi-81105ced-worker` 叠同样 8 个文件）；frontend `openbox-frontend-v2:20261122-examplesheet-153a613c`，本机从 main 干净构建。后端构建目录 `/opt/openbox/releases/20261122-examplesheet-153a613c/rel/`。
- 迁移：无，业务库仍是 `ps9f5a6b7c8d`。配置文件未动。菜单、海报两个技能由后端镜像直接读取（`/app/.openbox/skills`），**不需要同步云桌面**。
- 过程：持有发布锁；空闲门禁第一次即通过；`pg_dump` 存 `/opt/openbox/backups/20261122-examplesheet-153a613c/`；按 backend → trajectory-worker → frontend 切换，三项均 healthy。
- 验证：三容器健康、后端日志无 traceback；公网 `index.html` 带新 build id。在线上按真实样例库渲染提示词：没人挑样例时的样例段从约 5900 字（3 条加链接）降到约 1400 字（1 条参考卡），不含链接。两条视频样例用管理员账号重读（各约 43 秒，共 0.06 积分）：有剪辑记录的那条按清单如实写出（2 个镜头硬切、无字幕无花字无配乐、合成配音 5 句）；停用的你拍我剪样例找不到剪辑作业，三节写「未记录」。**没有做新旧出图对比**（需要走一遍完整的做菜单对话）；没有在浏览器里登录看过后台页面。
- 回滚：`releases/20261122-examplesheet-153a613c/before/docker-compose.override.yml` 写回并 `docker compose up -d --no-deps backend trajectory-worker frontend`；无迁移，不需要动库。切换脚本 `releases/20261122-examplesheet-153a613c/activate.sh`。
- 备注：gw2 根盘 90%（剩约 10G，`backups/` 占 26G）。

## 2026-11-21 17:07 gw2 → `20261121-examplecard-439606d2`（backend + trajectory-worker + frontend），样例参考卡与链接有效期

- 内容：`main@439606d2`（PR #226、#227）。样例在后台保存后由默认对话模型看成品（图片；视频抽帧加转写）写参考卡，存 `light_examples.card` / `card_meta`，后台样例库可看、可改、可重新读取；**提示词里对样例的引用方式没有变，参考卡目前只写不用**。样例卡预览与 Light 入口样图的签名链接 12 小时 → 7 天；后台看成品、读素材抽帧、轨迹监控「打开原文件」→ 3 天。
- **gw2 后端仍是补丁镜像，且底版不在 git**：切换前线上 backend 是当天 15:01 别人发布的 `20261121-turbo-frame-adapt-c1185d18`，提交 `c1185d18` 在远端任何分支都找不到。本次没有从 main 全量构建，而是 `FROM` 该镜像叠 9 个文件（`api/admin_examples.py`、`api/light.py`、`db/models/light_example.py`、`light/examples.py`、`light/media.py`、`light/example_card.py`、`tool/footage_analyze.py`、`trajectory/payload.py`、迁移 `ps9f5a6b7c8d_light_example_card.py`）；叠之前核对线上这 7 个已有文件与 main 改动前（`7fbdc87f`）逐字节一致。**对方若再从自己的底版发后端，这 9 个文件会被冲掉**（库里两列保留，后台「重新读取」会 404）。
- 镜像：backend `openbox-backend:20261121-examplecard-439606d2`；trajectory-worker `openbox-backend:20261121-examplecard-439606d2-worker`（`FROM 20261121-mobile-locale-7fbdc87f` 叠同样 9 个文件）；frontend `openbox-frontend-v2:20261121-examplecard-439606d2`，本机从 main 干净构建（相对线上 `20261120-models-e1191b78` 只多本次的后台页面改动）。后端构建目录 `/opt/openbox/releases/20261121-examplecard-439606d2/rel/`。
- 迁移：业务库 `pr8e4f5a6b7c` → `ps9f5a6b7c8d`（`light_examples` 加 `card`、`card_meta` 两列），后端启动时自动执行。配置文件未动；机器上没有设 `TRAJECTORY_ASSET_LINK_SECONDS`，轨迹链接取新默认值 3 天。
- 过程：持有发布锁；空闲门禁第一次即通过（运行中的对话 0、通话 0、3 分钟内用户消息 0）；`pg_dump` 594M 存 `/opt/openbox/backups/20261121-examplecard-439606d2/`；按 backend → trajectory-worker → frontend 切换，三项均 healthy。
- 验证：两个新后端镜像内 9 个模块可导入、迁移只有一个头；切换后三容器健康、6 分钟后端日志无 ERROR / traceback；库里两列已存在；公网 `index.html` 带新 build id，`/api/auth/logto/config` 200，未登录访问 `/api/admin/examples` 401；容器内参考卡模型解析为 `openai/gpt-6.2-sol`（档位 high）。**没有对真实样例跑过一次参考卡读取**（要记在某个管理员账号上扣积分，未执行）；没有在浏览器里登录看过后台页面。补记：当天 17:17 用管理员账号实读 2 条通过，20:06 批量读完其余 20 条，样例库 22 条全部有参考卡（单条 30–48 秒，共 0.42 积分，无失败）。
- 回滚：`releases/20261121-examplecard-439606d2/before/docker-compose.override.yml` 写回并 `docker compose up -d --no-deps backend trajectory-worker frontend`；回到旧后端前执行 `alter table light_examples drop column if exists card, drop column if exists card_meta` 并把 `alembic_version` 改回 `pr8e4f5a6b7c`。切换脚本 `releases/20261121-examplecard-439606d2/activate.sh`。

## 2026-11-19 gw2 与高德两台：轨迹简洁模式对话视图、投影卡死修复、样例库分类设置

- 内容（main）：PR #218 样例库分类可由管理员设置（迁移 `pq7d3e4f5a6b`，新表 `light_taxonomy`）、#219 简洁模式对话视图（每轮积分、原地展开详细）、#220 积分构成的用途名称、#221 留存内容读取失败不再取消进行中的下载、#222/#223 对话里显示图片和视频。高德线：分支 `gaode/patch-20261119-trajchat`（= `gaode/patch-20261117-cardfiles` + 会话回放 #146、从旧到新 #156、以及 #219–#223 中与轨迹相关的提交；不含 #218）。
- gw2 镜像：13:54 `20261119-trajchat-602a5dd4`（backend + trajectory-worker + frontend，业务库 `pp6c2d3e4f5a` → `pq7d3e4f5a6b`）；14:56 trajectory-worker 单独换 `20261119-readfix-5135dce0`；15:07 三个服务 `20261119-trajmedia-9162e600`；frontend `20261119-trajmedia-00d4ca8f` 已装载，由 `releases/20261119-trajmedia-00d4ca8f/fewait.sh` 等到没有进行中的对话后切换（日志同目录 `fewait.log`）。
- **gw2 后端仍是补丁镜像**：当天 11:48 的 `20261119-qwh-space-512c9d9b` 在 `20261117-streamreplay-43bc4bce` 上替换了 `sandbox/runtime_operation.py`、`tool/bash.py`、`permission/permission.py`、`container/cache_api.py`，这四个文件的线上版本不在 git。本次在其上再叠 main 相对 `43bc4bce` 变化的后端文件（叠之前核对线上对应文件与 git 一致），四个热修文件原样保留。它们合回 main 之前，gw2 后端不能从 main 全量构建。
- 高德镜像：测试机、生产机先后 `20261119-gaodetraj-4dc7f0f4`（14:01 / 14:03）→ `20261119-gaodemedia-69ec30d3`（15:29 / 15:31），backend、trajectory-worker、frontend 同 tag，无迁移。第二版因本机连不上镜像仓库，是在第一版本地镜像上叠 `trajectory/payload.py`、`trajectory/lite.py` 和本地构建的前端静态文件。
- 投影卡死（#221）的取证：gw2 的 trajectory-worker 里一个只读事务自 05:59:43Z 起 idle in transaction，60 秒内没有任何会话的 `projected_seq` 推进，积压 153 个会话约 195 万条事件；只读探针按 worker 的方式连续重放待处理会话，第一轮复现，协程停在 `payload._gather_reads` 等待一个被取消后卡在 httpcore `http11._response_closed` 连接锁里的请求。换用修复后的 `payload.py`，同一探针 11 轮无卡死；worker 换镜像后 8 分钟内待处理会话 153 → 122、积压约每分钟减少 2 万条，入库延迟归零。
- 验证：三台机器容器健康、日志无 Traceback；用带扣费/带文件的真实会话调 `GET /sessions/{sid}/replay`、轮详情和 `/payloads/{id}/link`，会话总积分、每轮积分构成、文件信息正常，签名链接能取回图片、视频、音频（gw2）和图片（高德生产）。没有在浏览器里登录点过页面。
- 未解决：gw2 有 66 个会话因「Retained trajectory blob is missing」投影失败，缺失原因未查，这些会话的新对话仍不会出现在简洁模式；事件量约 90% 是 `request.delta`（11-16 换 MiniMax 后日事件量从几万升到五十多万）；每轮积分按时间窗归属，长任务的轮与后续轮的时间窗重叠时会重复计入（会话总积分不受影响）。
- 回滚：gw2 各版本目录 `releases/<tag>/` 下有切换前的 override（`override.before*`），首次切换另有 `backups/20261119-trajchat-602a5dd4/activation-20261119T055232Z/`（含 `business.dump`）；回到 `pp6c2d3e4f5a` 之前的镜像要先 `DROP TABLE light_taxonomy` 并把 `alembic_version` 改回。高德两台各自 `releases/<tag>/before/` 三份文件 + `backups/pre-<tag>.dump`。

## 2026-11-17 14:04 gw2 → `20261117-streamreplay-43bc4bce`（backend + trajectory-worker），模型回复中途断流自动重放

- 内容：`main@43bc4bcea6bfc0d4595ebcb7b25cb4e7f3680479`（PR #210）。上游返回 200、输出到一半再报瞬时错误时（当天实测：百炼 MiniMax-M3.1-Flash，48 小时 1515 次请求中 9 次，报错 `Internal server error. Please retry your request.`），同一步内撤回半截输出并重放，最多 2 次；用尽后给用户显示中文提示，不再显示 SDK 原始报错。与 11:14 调整的首字超时（`first_progress_timeout_seconds: 90`）是两类问题。
- 镜像：补丁镜像，`FROM openbox-backend:20261116-dialogue-voice-4fad529c` 只替换 `agent/processor.py`。`4fad529c..43bc4bce` 之间 backend 的运行代码只有这一个文件不同，替换前核对线上该文件与 main 改动前逐字节一致，所以结果等同于从 main 构建。构建目录 `/opt/openbox/releases/20261117-streamreplay-43bc4bce/patch/`。frontend 未动，仍为 `20261117-web-video-676166d0`。
- 配置：只改 compose override 中 backend 与 trajectory-worker 两处镜像。`.env`、`config/backend.env`、`config/openbox.json`、基础 compose 字节不变；无数据库迁移，业务头仍为 `pp6c2d3e4f5a`。
- 过程：持有发布锁。第一次空闲门禁等满 10 分钟仍有 1 个运行中的对话，脚本未做任何改动退出；第二次在 14:04:06 遇到空闲时刻后切换，按 trajectory-worker → backend 顺序 `--no-deps --timeout 70`，两项均 healthy。备份 `/opt/openbox/backups/20261117-streamreplay-43bc4bce/activation-20261117T060405Z/` 含配置与 compose；本次无迁移，未做业务库 dump。
- 验证：两个容器内 `agent/processor.py` 的 SHA-256 与发布提交一致，`MAX_STREAM_REPLAYS=2`，默认模型仍为 `openai/MiniMax-M3.1-Flash`；`/api/environment` 与 Logto 配置 200，切换后 5 分钟后端日志无 ERROR / traceback，桌面隧道 36 路监听正常。单元测试见 PR #210。**未在真实上游断流下验证**：生效时后端日志会出现 `Provider stream interrupted in session … (replay 1/2)`。
- 回滚：持有 `/opt/openbox/.deployment.lock`，把上述备份的 `docker-compose.override.yml` 写回，依次 `docker compose up -d --no-deps --timeout 70 trajectory-worker` / `backend` 并确认健康；无需数据库回滚。切换脚本保留在 `/opt/openbox/releases/20261117-streamreplay-43bc4bce/activate.sh`。

## 2026-11-17 09:56 gw2 Web 视频上传修复（仅 frontend）

- 发布源码 `main@676166d0`，镜像 `openbox-frontend-v2:20261117-web-video-676166d0`。修复首页新对话把草稿标识当作会话 ID、普通对话在无运行中云桌面时拒绝 OSS 直传的问题。
- Chrome 修复前在首页选择 MP4 后，附件数和上传请求数都为 0。修复后 47 项定向回归通过。用公网 Web 页面连接本地测试账号的 API 和真实 OSS，一次选取 5 个原始 MP4（共 67,006,999 字节），5 次上传完成，回读 SHA-256 全部匹配，已清理测试副本。
- 切换前完成候选 Nginx 回环验证和业务库备份，仅更新 Compose 中 frontend 的镜像。切换期间首页及 API 共探测 76 轮，09:56:11 至 09:56:20 的 9 轮返回 502，09:56:22 已恢复。六项服务均健康，公网首页与 8 个静态资源逐字节核对通过。
- 回滚时持有 `/opt/openbox/.deployment.lock`，将备份 `/opt/openbox/backups/20261117-web-video-676166d0/activation-20261117T015518Z/docker-compose.override.yml` 中的旧 frontend 镜像 `openbox-frontend-v2:20261116-dialogue-voice-4fad529c` 恢复到当前 override，运行 `docker compose up -d --no-deps frontend` 并复查健康与公网版本。

## 2026-11-16 20:46 gw2 → `20261116-dialogue-voice-4fad529c`（backend + trajectory-worker + frontend）

- 源码：已合入并推送 `main@4fad529c1b288151177e7eb2853cd22f6f1ce9e2`。语音消息扩展到普通任务、新建与四个创作对话，自由回答卡片支持转写填字；包含当前生产已用的火山图片通道和大图压缩修复。后端从干净归档全量构建 linux/amd64，Python 锁定依赖经阿里云镜像按哈希校验；Web 从相同归档以锁文件匹配的本地依赖构建，再装入官方 nginx 1.31.3 运行层。
- 配置：只更新 `.env` 的 `OPENBOX_IMAGE_TAG` 与 compose override 中三个应用镜像。`config/backend.env`、`config/openbox.json`、基础 compose 字节不变；默认 `openai/MiniMax-M3.1-Flash`、ASR `qwen-audio-3.1-asr-flash`、`voice_input_enabled=true`、关闭实时通话以及火山图片配置均保留。本次不需要新增环境变量或数据库迁移；业务头 `pp6c2d3e4f5a`，轨迹头 `t0007_turn_alerts`。
- 持有发布锁，配置与运行镜像身份检查通过，切换前运行任务数为 0。备份 `/opt/openbox/backups/20261116-dialogue-voice-4fad529c/activation-20261116T124418Z/` 包含配置、compose、容器元数据及已验证目录的业务库 dump。按 backend → trajectory-worker → frontend 顺序使用 `--no-deps` 切换，每项等待 healthy；后端和 worker 保留 70 秒优雅停止窗口。
- 验证：六个服务 running / healthy，三个应用容器重启次数为 0、发布窗口 traceback 为 0；八个关键源码文件 SHA-256 与发布提交一致。公网首页 build 标识正确，抽查四个静态资源、录音 worklet、Logto 配置均 200；通用转写接口匿名请求为 401。75 次切换探针中有 13 次 502，位于 20:44:55–20:45:23 的重启窗口，随后持续恢复 200。未据此宣称 Android 真机或全部生产会话完成端到端验收。
- 发布前语音相关 119 项定向测试及 iOS 模拟器流程通过；合并最新 main 后语音与大图内联后端测试 38 项通过。Android **1.2.0(117)** 正式签名 APK 经 7z 压缩并完成校验，于 20:46 发往指定飞书产品交流群，见 [移动端发版记录](MOBILE_RELEASE_1_2_0_117_20261116.md)。OSS 本次三个临时中转对象已清理。
- 回滚：持有 `/opt/openbox/.deployment.lock`，恢复上述备份的 `.env`、`docker-compose.override.yml`，依次 `docker compose up -d --no-deps --timeout 70 backend` / `trajectory-worker` / `frontend` 并确认健康。后端与 worker 回 `20261116-imgfit-6ee58af0`，前端回 `20261116-voice-447385e4`；无需数据库回滚。执行脚本保留在 `/opt/openbox/releases/20261116-dialogue-voice-4fad529c/activate.sh`。

## 2026-11-16 16:37 gw2 → `20261116-voice-447385e4`（backend + trajectory-worker + frontend）

- 内容：`main@447385e4e9a44fc466a8a2147dbc72beabb1e82b` 的个人助理语音消息、可播放语音气泡、可展开转写与移动端紧凑输入布局。镜像从该提交的干净归档构建为 linux/amd64；不包含之后合入的 PR #206 火山图片通道。前端 `tsc` / Vite 构建通过，运行层仍 nginx 1.31.3。构建适配及镜像摘要保存在本机发布目录 `provenance.json`；OSS 临时中转对象已清理。
- 配置：启用独立的 `voice_input`，ASR 为 `qwen-audio-3.1-asr-flash`，官方 DashScope 地址、45 秒超时；复用线上已有有效密钥。实时通话 `voice.enabled=false` 保持不变。添加已实测可调用的 `openai/gemini-3.7-flash` 选项。`.env` 只改 `OPENBOX_IMAGE_TAG`，`config/backend.env` 字节不变，密钥未更换。
- 并发发布处理：等待期间另一发布流程已把默认模型、快速档、MCP 筛选和素材描述切到 `openai/MiniMax-M3.1-Flash`，并移除不可用的 Gemini 3.8。原候选配置因 CAS 变化被拒绝，随后基于最新线上配置重新准备语音候选，完整保留这次 MiniMax 变更；Qwen 选项与对应档位仍保留。实际探测 Qwen / MiniMax / Gemini 3.7 返回 200，Gemini 3.8 返回 503 `model_not_found`。
- 用户要求「直接部署」后跳过空闲等待，备份前 2 个、重启前 1 个运行任务。持有发布锁、两次核对配置 SHA-256 后依次切换 backend → trajectory-worker → frontend；后端与 worker 使用 70 秒优雅停止超时，三项均 healthy。配置、compose 与可读取目录的业务库 dump 保存在 `/opt/openbox/backups/20261116-voice-447385e4/activation-20261116T083519Z/`。没有数据库迁移；业务头仍 `pp6c2d3e4f5a`，轨迹头仍 `t0007_turn_alerts`。
- 发布后验证：六个服务均 running / healthy，三个应用容器重启次数 0、启动后 traceback 0。公网首页 `app-build` 为本次 tag，Logto 配置和抽查的四个静态资源均 200。切换探针共 204 次，其中 50 次 502，分布于 16:36:07–16:37:21 的后端 / 前端重启窗口；16:37:22 起已恢复。没有据此断言所有在途任务都已恢复。
- 线上实际调用新后端的 ASR：8 秒测试音频正确转写为「这是语音消息功能测试，请只回复“语音消息已收到”，不要创建任务或修改设置。」；元数据 `voice_input_enabled=true`、默认模型 MiniMax。发布前语音相关的后端、Web、Flutter 定向测试及 iOS 文件上传→转写→回复→播放→历史消息验证已通过。Android 真机麦克风尚未回归。
- Android **1.2.0 (116)** 正式签名 APK 已用 7z 压缩，于 16:13 发送指定飞书产品交流群，详见 [移动端发版记录](MOBILE_RELEASE_1_2_0_116_20261116.md)。
- 回滚：在发布锁下，将上述备份的 `.env`、`config/backend.env`、`config/openbox.json`、`docker-compose.override.yml` 写回原路径，依次 `docker compose up -d --no-deps backend` / `trajectory-worker` / `frontend` 并等待健康。后端和 worker 回 `20261116-videoex-495184bf`、前端回 `20261115-examplepick-2571d237`；备份包含并发发布完成后的 MiniMax 配置。无需数据库回滚。发布执行脚本在 `/opt/openbox/releases/20261116-voice-447385e4/activate-now.sh`。

## 2026-11-16 16:51 gw2 → `20261116-volcimg-voice-674c1374`（backend + trajectory-worker），生图切到火山直连

- 内容：PR #206，`image_gen` 直连火山方舟 Seedream（[VOLCENGINE_IMAGE_CHANNEL.md](VOLCENGINE_IMAGE_CHANNEL.md)）。16:54 把 `image_generation` 从 `runninghub` / `seedream-v5-pro` 改成 `volcengine` / `doubao-seedream-5-0-pro-260628` 并重启 backend 与 worker。设置页的 RunningHub 选项保留可用。
- **这是补丁镜像，不是全量构建**：`FROM openbox-backend:20261116-voice-447385e4`，只覆盖 `tool/image_gen.py`、`tool/image_volcengine.py`、`.openbox/skills/imagegen/SKILL.md`、`billing/rates.json` 四个文件（哈希与 `main@674c1374` 一致；叠之前核对过底镜像里这几个文件与 git 一致）。与 `main@674c1374` 的后端差异只剩 `core/config.py` 的一段注释和 `openbox.jsonc.example`。下次从 main 全量构建即回到与 git 一致。前端不动，无迁移。
- 当天 gw2 上还有另一条发布（录音消息版 `20261116-voice-447385e4`，后端 + 前端，16:36 切换成功）和一次默认模型改动（16:30，改为 `MiniMax-M3.1-Flash`），都不是本次做的。本次排在它们之后，叠在其结果上。
- 配置：`backend.env` 加 `ARK_API_KEY`（与自有 new-api 渠道 106 同一把 key）；`openbox.json` 加 `provider.volcengine`（`https://ark.cn-beijing.volces.com/api/v3`）并改 `image_generation`；挂载计价文件 `releases/model-config-20261029/billing-rates.json` 加 `doubao-seedream-5-0-pro-260628`（0.30 / 0.60），版本串尾加 `-seedream-20261116`。备份：`config/*.pre-volcimg-20261116T083811Z`、`config/openbox.json.pre-volc-switch-20261116T085437Z`、计价文件同目录 `.pre-volcimg-20261116T083811Z`。
- 切换：空闲门禁连续两轮（各 6 分钟）没过，线上一直有 3–5 个任务在跑；经用户同意跳过门禁（`--no-gate`）。镜像切换和配置切换各重启一次 backend 与 worker，期间在跑的任务会被打断。两次重启后都是 healthy，tracebacks=0，alembic 仍 `pp6c2d3e4f5a`。
- 线上实测（切配置前，在 backend 容器内用线上代码和线上 key 调 `_call_provider`）：文生图 A4 `2048x2896` 按计划缩为 `1808x2552`，54 秒出图，无水印；图生图用 OSS 签名链接作输入，`1448x2048`，78 秒，标题和价格按要求改对。切配置后核对 `_configured_target()` 默认通道指向火山、RunningHub 通道不变。测试图已从 OSS 删除。
- **没验证的**：没有走真实对话出图（工具整条链路的落库、扣费、贴图）；单张输入图透明背景、多张输入图合成没测。切换后头几次出图看 `usage_events` 里是否按 `image-gen:doubao-seedream-5-0-pro-260628:1k/2k` 计价。
- 回滚：把 `image_generation.provider` / `model` 改回 `runninghub` / `seedream-v5-pro`，`docker compose restart backend trajectory-worker`。镜像不用回退（不配火山模型时行为与底镜像相同）；要回退则 `releases/20261116-volcimg-voice-674c1374/activate.sh 20261116-voice-447385e4 20261116-volcimg-voice-674c1374 --no-gate`。

## 2026-11-16 00:09 gw2 → `20261116-videoex-495184bf`（backend + trajectory-worker）

- 内容：PR #203，引导对话里 `question` / `image_gen` / `footage_analyze` 调用前服务端确认已加载入口技能，否则挡回（最多 3 次，方案文档 §12）；PR #204，做一条视频加「挑样例」一步（类型 = 进对话前选的页签 dish / shop / visit），样例按入口区分图片和视频、放错入口的不再生效，后台保存时校验（方案文档 §13）。
- 只发后端与轨迹 worker，前端仍 `20261115-examplepick-2571d237`，无迁移（仍 `pp6c2d3e4f5a`）。本机 buildx 从 `main@495184bf` 全量构建，OSS 中转已删。切换脚本沿用 gate 那份，门禁一次通过，backend → worker healthy，tracebacks=0。
- 发布前的数据修正（11-15 深夜）：误挂在 `video` 入口下的 5 条菜单设计（4 启用 1 停用）改到 `menu`，备份 `backups/20261115-example-entry-fix/video-examples-before.jsonl`。现在样例库：menu 6 条启用，video / poster / footage_edit 启用数都是 0。
- 容器内核对：四个入口的 `media` 与类型、三语步骤（做一条视频为 选主题 → 挑样例 → 拍照片 → 定讲稿 → 生成 → 保存发布）、技能门、`example_pick` 在 build 工具清单里；做菜单能取到三条候选且预览可用，做一条视频候选为空。
- **模拟器（正式环境，bbdwxh_admin）走做一条视频**：餐品展示 → 烟火气特写 → 步骤条六步含「挑样例」→ 点「没照片，用文字描述」→ 助理调用 `example_pick`，库里没有视频样例所以不出卡，会话记 `light_scene=dish`、`light_example_id=skipped`，步骤条直接走到「拍照片」并发出问答卡。技能门没有误挡正常流程。到问答卡为止，没有出片，没花积分。
- **没验证的**：视频样例卡的样子、视频封面抽帧、选中样例对成片的影响（库里没有视频样例）；技能门真正触发的情况（这次助理自己加载了技能）。
- 回滚：`activate.sh 20261115-gate-a4e66408 20261116-videoex-495184bf --no-gate`。

## 2026-11-15 18:07 gw2 → `20261115-gate-a4e66408`（backend + trajectory-worker）

- 内容：PR #201，助理跳过挑样例时由服务端补发样例卡（`light/example_gate.py`，方案文档 §11）。起因见下一条的走查。
- 只发后端与轨迹 worker，无迁移（仍 `pp6c2d3e4f5a`）。门禁一次通过，backend → worker healthy，tracebacks=0。OSS 中转已删。
- **模拟器（正式环境，bbdwxh_admin）接着被跳过的那个做菜单对话验证**：点核对卡确认后，助理要发尺寸卡，被服务端换成样例卡（两条样例的样子说明在出卡前并行读好，各约 10 秒）；选「韩料模板」后助理回了一句「照您选中的样例版式和节奏来做」并重发尺寸卡，还把横版标成推荐（因为样例是横版）。
- **成片样子**：和样例非常接近——左侧深蓝底配金色书法店名和大圆碗主图、右侧米白底、深蓝燕尾缎带分类标题、每道菜配照片、金色徽章。对比之前的红底列表，样例的影响是到位了。
- **成片内容有严重问题，没处理**：这个对话里助理始终没有加载 `menu-maker` 技能，出图提示词里没有「逐字照录」和「不许加菜」的约束，结果图里多了两道清单上没有的菜（现炸小酥肉 ¥12、手工蒸饺 ¥10），菜名被译成中文，还编了店名「巷面」、宣传语和一个假二维码；清单上的 Beef Noodles 只以「招牌推荐 ¥28」出现。也没有导出 PDF。助理不加载技能的情况今天三次走查出现一次，和挑样例被跳过是同一类问题，需要同样由服务端保证。
- 回滚：`activate.sh 20261115-look-e3dbdd99 20261115-gate-a4e66408 --no-gate`。

## 2026-11-15 17:44 gw2 → `20261115-look-e3dbdd99`（backend + trajectory-worker）

- 内容：PR #200，选中的样例给助理一份「样子说明」（视觉模型读样例图，`light/example_look.py`，方案文档 §10）。
- 迁移 `po5b1c2d3e4f` → `pp6c2d3e4f5a`：`light_examples.look`。切换脚本 `releases/20261115-look-e3dbdd99/activate.sh`（回滚时会删这一列）。门禁一次通过，容器健康。
- 发布前在 gw2 容器里用两条真实菜单样例只读试跑：描述准确，没有带出店名、菜名、价格。
- **发布后第一次走查样例卡没出**：助理这次没调用 `example_pick`，连技能都没加载，直接发了核对卡。于是有了上面的 #201。
- 回滚：`activate.sh 20261115-a4size-45eeefff 20261115-look-e3dbdd99 --no-gate`（脚本会顺带删 `look` 列并把迁移头改回）。

## 2026-11-15 16:45 gw2 → `20261115-a4size-45eeefff`（backend + trajectory-worker）

- 内容：PR #198。做菜单选 A4 时技能要 `2048x2896`（约 593 万像素），Seedream v5 Pro 上限 4,194,304 像素，上游返回 1007 `image area must be at most 4194304 pixels`；gw2 近三周这个尺寸 16 次全失败，模型只能退到 1024x1536。现在按尺寸出图的模型带 `max_pixels`，超限请求按原比例缩到上限内再发并在结果里说明；技能的 A4 改为 `1712x2416`。
- 只发后端与轨迹 worker，前端仍 `20261115-examplepick-2571d237`。本机 buildx 从 `main@45eeefff` 全量构建，OSS 中转已删。无迁移。
- 切换用 `releases/20261115-a4size-45eeefff/activate.sh`（同 examplefix）。第一次门禁 6 分钟没等到空闲（QWH 在跑图片任务），未切换；等他跑完后重跑通过 → backend → worker healthy，tracebacks=0。
- **切换后模拟器（正式环境，bbdwxh_admin）再走一遍做菜单选 A4**：第一句直接发菜名价格 → 样例卡（上次选的那条排第一并带「上次选的」）→ 选另一条 → 直接到核对卡 → A4 → `image_gen` 以 `1712x2416` 一次成功（PNG 6.4 MB，72 秒）→ `image_to_pdf` A4 成功。
- 这次成片里「招牌」徽章压住了 Beef Noodles 的价格 ¥28，助理仍说「都对过一遍」。出图后的核对没拦住这种遮挡，**没处理**。
- 回滚：`activate.sh 20261115-examplefix-c4b5b5c8 20261115-a4size-45eeefff --no-gate`。

## 2026-11-15 15:56 gw2 → `20261115-examplefix-c4b5b5c8`（backend + trajectory-worker）

- 内容：PR #196。模拟器连正式环境走做菜单时样例卡没出现：`example_pick` 已注册但不在 build agent 的工具清单里，模型调用不到也搜不到（`capability_search("example_pick")` 无结果），直接跳过了这一步。`image_to_pdf` 是同一个缺口，自 11-07 上线以来线上 0 次调用。两个工具都加进了清单；Light 提示词补了一句「工具列表里没有就先用 capability_search 取」。
- 只发后端与轨迹 worker，前端仍 `20261115-examplepick-2571d237`。本机 buildx 从 `main@c4b5b5c8` 全量构建，OSS 中转已删。无迁移（仍 `po5b1c2d3e4f`）。
- 切换 `releases/20261115-examplefix-c4b5b5c8/activate.sh <新tag> <旧tag> [--no-gate]`（fold 那份改了迁移头）。第一次跑时脚本有语法错误（我删掉了 `if` 里唯一的一行），在备份之后、切换之前退出，线上未变；修正后重跑：门禁等到第 25 轮（约 4 分钟，有一个对话在跑）→ dump 294M → backend → worker healthy，tracebacks=0。
- **切换后在 iOS 模拟器（App 1.2.0(115) 调试包，正式环境，账号 bbdwxh_admin）走通做菜单**：选「烟火红」→ 第一轮出样例卡（2 条线上样例，缩略图正常）→ 点开全屏看原图 → 选「韩料模板」→ 对话记下选中的样例、该样例被选用次数 +1、偏好里记住上次选的 → 菜名价格 → 核对 → 尺寸选 A4 → 出图 → `image_to_pdf` 首次调用成功，结果卡有「保存 / 存为 PDF / 再做一条」。
- 走的过程中看到、**没处理**的问题：
  - A4 尺寸（2048x2896）出图连续两次被上游拒绝（RunningHub 错误码 1007），模型第三次改用 1024x1536 才成功，所以这张「A4」其实是小图。技能里写死的 A4 尺寸需要核对上游是否支持。
  - 选中的样例对成片的影响偏弱：第一次的提示词里带了样例的分栏结构，重试时被模型丢掉了，成片是红底配菜品照片，不像选中的蓝色分栏样例。
  - 选完样例后助理没有说「好，照「××」的样子做」，对话里也看不到刚才选了哪条。
  - 结果卡上方把出图用的英文提示词原文显示给了用户。
  - 样例卡的缩略图是竖图裁切，横版样例只看得到中间一块。
- 回滚：`activate.sh 20261115-examplepick-2571d237 20261115-examplefix-c4b5b5c8 --no-gate`。

## 2026-11-15 14:52 gw2 → `20261115-examplepick-2571d237`（backend + trajectory-worker + frontend）

- 内容：PR #194 Light「挑样例」常驻步骤（做海报 / 做菜单 / 你拍我剪在类型答完后给最多三条样例库成品让老板选，之后只照选中的那条做），方案与实现记录见 [LIGHT_EXAMPLE_PICK_PLAN.md](LIGHT_EXAMPLE_PICK_PLAN.md)。超管后台样例库加「类型」、类型筛选、被选用次数和「入口 × 类型」条数表。
- 本机 buildx amd64 从 `main@2571d237` 干净归档全量构建后端与前端，经 `oss://bossip/_deploy-tmp/` 中转（已删），gw2 `sha256sum -c` 后装载；切换前 `docker diff` 只有两个挂载的配置文件，无手改源码。
- 迁移 `pn4a0b1c2d3e` → `po5b1c2d3e4f`：`light_examples.scene` / `pick_count` 与索引，`sessions.light_scene` / `light_example_id`。配置没改。
- 切换 `releases/20261115-examplepick-2571d237/activate.sh <新tag> <旧后端tag> <旧前端tag> [--no-gate]`（在 fold 那份上加了前端切换和本次迁移的回滚）：空闲门禁一次即 0 → dump 293M（`backups/20261115-examplepick-2571d237/`）→ backend → worker → frontend 均 healthy，Logto 配置 200，tracebacks=0，06:52 UTC 完成。
- 切换后核对：容器内卡片类型含 `light_example_pick`、工具 `example_pick` 已注册、三个入口三种语言第二步都是「挑样例」、海报已无固定样式页、三个技能文件含 `example_pick`；公网 `app-build` 为新 tag；新接口匿名 401。用线上真实样例实测预览：OSS 现算的缩略图 200（约 90 KB 的 JPEG），原图可取。
- **线上样例库现状**（决定这一步现在能不能出现）：做菜单 2 条启用、做一条视频 4 条启用、你拍我剪 1 条且停用、做海报 0 条，全部还没填「类型」。所以眼下只有做菜单会出样例卡（2 条），海报和你拍我剪不出卡、照旧直接做。要内容团队在后台按条数表补库并补「类型」。
- **未验证**：没有在真实对话里走过出卡、选中、照着做的整条链路；模型是否每次都在类型答完后调用 `example_pick` 未知；视频样例的抽帧预览没有实测（线上没有可用的视频成品样例）。
- 回滚：`activate.sh 20261114-fold-d0d82480 20261115-examplepick-2571d237 20261115-examplepick-2571d237 --no-gate` 只换镜像不回迁移；旧后端不认新列但不受影响（都是可空列或带默认值）。要连库一起回退，按脚本里 `rollback()` 的四条 SQL 手工执行。

## 2026-11-14 15:19 gw2 → `20261114-fold-d0d82480`（backend + trajectory-worker）

- 内容：PR #189（跳过或失效的卡不再放行付费生成、卡片收起 30 分钟失效、派活规则、滚动摘要止血与计时、两个报错）、#190（语音关闭时 Light 首页不下发语音卡）、#191（「店长」文案加经营数据分析）、#192（MiniMax-M3.1-Flash 价表与摘要兜底）。
- **只发后端与轨迹 worker**，前端仍 `20261111-light-794509e3`。本机 buildx amd64 从 `main@d0d82480` 干净归档全量构建，经 `oss://bossip/_deploy-tmp/` 中转（已删），gw2 `sha256sum -c` 后装载；切换前 `docker diff` 只有三个挂载文件，无手改源码。无迁移（仍 `pn4a0b1c2d3e`）。配置沿用当天早些时候改好的（`voice.enabled=false`、专业档 MiniMax）。
- 切换 `releases/20261114-fold-d0d82480/activate.sh`（复制自 cards）：空闲门禁一次即 0 → dump 284M（`backups/20261114-fold-d0d82480/`）→ backend → worker 均 healthy，Logto 配置 200，tracebacks=0，07:19 UTC 完成。
- 切换后容器内核对：`/api/agent/question/{id}/fold` 路由存在（匿名 401）、`FOLDED_MINUTES=30`、付费闸门覆盖 `image_gen` / `video_generate` / `video_compose`、「店长」副标题为新文案、专业档 MiniMax 计价 1 + 4。
- **未验证**：跳过后拦截、收起失效、挂断失效都没有在真实对话里触发过；滚动摘要慢的根因仍未知，上线后看日志里 `Compaction interrupted … stages`。
- 回滚：`activate.sh 20261112-cards-f9469174 20261114-fold-d0d82480 --no-gate`（旧镜像仍在机上）。

## 2026-11-14 gw2：语音隐藏、专业档换 MiniMax-M3.1-Flash（只改配置，镜像未动）

- 14:17 `config/openbox.json` 的 `voice.enabled=false`，重启 backend。备份 `config/openbox.json.bak-20261114T061711Z`。恢复改回 `true` 再重启。
- 15:06 专业档（`model_tiers.chat` 的 medium）从 `openai/gemini-3.8-flash-high` 换成 `openai/MiniMax-M3.1-Flash`，不带 variant（该模型没有思考档位）；`models` 加了这一条（`max_tokens` 64000、`context_limit` 1000000、`vision` true）。快速档和默认模型仍是 gemini。备份 `config/openbox.json.bak-20261114T070646Z`。
- 同时在挂载的计价文件 `releases/model-config-20261029/billing-rates.json`（`BILLING_RATES_FILE`）加了 `minimax-m3.1-flash`：售价 = 百炼刊例成本，输入 1 / 输出 4 / 缓存命中 0.1 元每百万 token。备份同目录 `.bak-20261114T070646Z`。计费是 enforce，未定价的模型会被拒，换模型必须先加价。重启了 backend 与 trajectory-worker。
- 上游：自有 new-api 新建 131 号渠道 `bailian-minimax-m31`（直连百炼 compatible-mode，别名 `MiniMax-M3.1-Flash` → `MiniMax/MiniMax-M3.1-Flash`，只给 openbox 组）。第三方模型要先在百炼控制台开通，密钥权限「全部」不含这一步。
- 实测（直连、经 new-api、容器内走后端自己的调用路径）：并行工具调用、工具结果回传、图片链接与内嵌图片、流式用量与缓存命中都正常，首字约 1 秒。已知：不遵守 `tool_choice`（`none` 时可能把工具调用标记当正文吐出，`required` 被无视），思考关不掉。
- 回滚：两份备份拷回原位，`docker compose restart backend trajectory-worker`。

## 当前应用版本：2026-11-12 23:30 `20261112-cards-f9469174`（服务端弹窗卡片管线 + 换视频模型卡）

- PR [#187](https://github.com/arkstudio-ai/OpenBox/pull/187) 合并至 `main@f9469174`，设计见 [SERVER_CARDS.md](SERVER_CARDS.md)。起因：gw2 近 14 天 48 个没选定视频模型的对话里 12 个在同一条视频里混用了 2–4 个模型（AI 自己填、服务端不拦）。
- 行为变化（对所有有人值守的对话立即生效）：没在输入框选视频档位的对话，第一次出片把默认档锁到对话上（gw2 默认 = 快速档 `MiniMax-H3-Max-Turbo` 768p，0.77 积分/秒）；之后 AI 传别的模型或分辨率不再直接出片，而是弹「换视频模型」卡（换成 X / 保持 Y），用户在 App 弹窗、对话卡或通话里口头选择。定时任务（cron）与自动营销保留旧规则。App 弹窗要 1.1.0(113)；旧版本 App 与 Web 显示为对话里的普通选项卡，照样能答。
- **只发后端与轨迹 worker**，前端仍 `20261111-light-794509e3`。本机 buildx amd64 从 `main@f9469174` 干净归档全量构建，经 `oss://bossip/_deploy-tmp/` 中转（已删），gw2 `sha256sum -c` 后装载；切换前 `docker diff` 无手改源码。无迁移（仍 `pn4a0b1c2d3e`）、无配置变更。
- 切换 `releases/20261112-cards-f9469174/activate.sh`（复制自 balancehold）：空闲门禁一次即 0 → dump 271M（`backups/20261112-cards-f9469174/`）→ backend → worker 均 healthy，Logto 配置 200，tracebacks=0，15:30 UTC 完成。
- 验证：线上容器内卡种注册表为 `['video_model_switch']`、`video_generate` 已在可出卡工具清单、默认档解析为快速档 768p 0.77/秒；`/api/agent/question` 匿名 401；切换后 5 分钟 backend 无 ERROR。**没有做真实出卡验收**（没在生产让帮手换模型、没打通话）。
- 回滚：恢复 `releases/20261112-cards-f9469174/before/docker-compose.override.yml`（回 `20261112-balancehold-14ade473`），`docker compose up -d --no-deps backend trajectory-worker`；无库回滚。回滚后已被锁到对话上的 `sessions.video_model` 会保留（旧规则下等同用户选过）。AWS、高德、gw3 未发布。

## 历史应用版本：2026-11-12 23:0x `20261112-balancehold-14ade473`（视频提交按「余额 − 在途报价」预检）

- PR [#185](https://github.com/arkstudio-ai/OpenBox/pull/185) 合并至 `main@14ade473`。起因：用户 winne 余额 -254.57——11-11 同一秒并发提交 7 条 Seedance 2.0 1080p（共 505 积分），当时余额约 252.8；视频完成才结算，原预检只判 `balance <= 0`，7 条全放行。修法：`billing.media.hold_for_submit` 在镜头生成与合成提交时按 workspace 串行（进程内锁 + 余额行 `FOR UPDATE`），`余额 − 未结算在途 job 报价 < 本条报价` 即拒 `INSUFFICIENT_CREDITS`；镜头 job 写 `request_data.balance_hold`（不进 hash、不影响结算）；超过 24 小时未结算的 job 不占额度。
- **只发后端与轨迹 worker**，前端仍 `20261111-light-794509e3`。本机 buildx amd64 从 `main@14ade473` 干净归档全量构建，经 `oss://bossip/_deploy-tmp/` 中转（已删），gw2 `sha256sum -c` 后装载；切换前 `docker diff` 无手改源码。无迁移（仍 `pn4a0b1c2d3e`）、无配置变更（`BILLING_MODE=enforce`、`voice.dispatch_mode=server` 照旧）。
- 切换沿用 `releases/<tag>/activate.sh`（复制自 dispatch 版本）：空闲门禁一次即 0 → dump 271M（`backups/20261112-balancehold-14ade473/`）→ backend → worker 均 healthy，Logto 配置 200，切换后 tracebacks=0。
- 验证：线上容器内 `workspace_in_flight` 对 winne 的 workspace 查询正常返回 0（证明 join 查询在生产 Postgres 可用）。**没有做真实视频提交验收**；winne 的负余额未处理（待运营决定）。
- 回滚：恢复 `releases/20261112-balancehold-14ade473/before/docker-compose.override.yml`（回 `20261112-dispatch-0b2a5c47`），`docker compose up -d --no-deps backend trajectory-worker`；无库回滚。AWS、高德、gw3 未发布。

## 历史应用版本：2026-11-12 22:02 `20261112-dispatch-0b2a5c47`（语音交办改造 M0–M4，新模式默认关）

- PR [#180](https://github.com/arkstudio-ai/OpenBox/pull/180)（含叠在其上的 [#181](https://github.com/arkstudio-ai/OpenBox/pull/181)）合并至 `main@0b2a5c47`，方案与逐轮记录见 [VOICE_DISPATCH_PLAN_20261112.md](VOICE_DISPATCH_PLAN_20261112.md) 第 5 节。同时带上了此前已合并未发布的 #178（地区分流，`REGION_GATE` 未配置即不生效）的后端代码；#179 只改 App。
- **只发后端与轨迹 worker**，前端仍是 `openbox-frontend-v2:20261111-light-794509e3`。后端 `openbox-backend:20261112-dispatch-0b2a5c47`：本机 buildx amd64 从 `main` 同内容的干净归档全量构建（不叠补丁），经 `oss://bossip/_deploy-tmp/20261112-dispatch-0b2a5c47/` 中转，gw2 `sha256sum -c` 后装载。切换前 `docker diff` 确认线上容器没有手工改动的源码。
- 迁移 `pm39f0a1b2c3 → pn4a0b1c2d3e`（新增空表 `voice_lines`，容器启动时自动执行）。**配置未改**：`voice.dispatch_mode=model`、`dispatch_server_users` 为空、`voice.line_log=false`，所以通话的交办判定与播报仍是原来的路径，逐句记录一行不写。
- 对所有入口立即生效、不受开关控制的三处：① 助理对同一任务的新交办会带上被它取代的、还没开始的旧交办内容（原来直接取代）；② 成片不再因为任务在等卡或要求已改而永远不出现（等卡的等卡处理完再交回；要求已改的在对话空闲时直接贴进对话）；③ 来电轮次的指令多了一段"电话里点不了链接，该派就直接派"，Light 的助理规则改为引用它。
- 切换 `releases/20261112-dispatch-0b2a5c47/activate.sh`：文件锁 → 空闲门禁一次即 0（无在跑轮次、无通话、3 分钟内无用户消息）→ 配置快照 + 业务库 dump 271M（`backups/20261112-dispatch-0b2a5c47/`，`pg_restore -l` 校验）→ backend → worker，均 healthy，约 14:02 UTC 完成。失败回滚含"删 `voice_lines` 并把 alembic 版本改回"。
- 验证：公网首页与 Logto 配置 200；容器内读配置为上面三项默认值；`voice_lines` 0 行；backend 日志 10 分钟内无 traceback / ERROR；在线上容器里用线上的模型配置跑判定测速一轮（`scripts/voice_route_bench.py --prompts route --rounds 1`）31/32，p50 0.57s / p90 0.80s，说明 `voice.route_model` 在生产可用。**没有做真实通话**；新模式（`dispatch_mode=server`）在任何环境都还没有打过一通电话。
- **2026-11-12 22:05 新模式已对全部账号打开**（用户决定）：gw2 `config/openbox.json` 的 `voice.dispatch_mode` 改为 `server`（改前备份 `config/openbox.json.bak-20261112T140449Z`，语义比对只有这一项变化），空闲门禁一次通过后重启 backend，healthy，容器内读到 `dispatch_mode=server`、`line_log=false`，日志无报错。打开时仍没有打过真实通话。关闭：把该项改回 `model`（或恢复备份）并重启 backend。
- 开新模式：在 `config/openbox.json` 的 `voice` 里加 `"dispatch_server_users": ["<用户 id>"]`（单个账号）或 `"dispatch_mode": "server"`（全部），重启 backend；改回即关。逐句记录另由 `"line_log": true` 打开，开之前要先定保留期限。
- 回滚：恢复 `releases/20261112-dispatch-0b2a5c47/before/docker-compose.override.yml`（两项回 `20261111-light-794509e3`），库里执行 `drop table voice_lines; update alembic_version set version_num='pm39f0a1b2c3';`，再 `docker compose up -d --no-deps backend trajectory-worker`。AWS、高德、gw3 未发布。

## 历史应用版本：2026-11-11 16:46 `20261111-light-794509e3`（Light 线并入 main，首个从 main 干净全量构建的镜像）

- PR #176（Light）与 #177（managed cache 合回 main）合并至 `main@794509e3` 后全量构建前后端；迁移 `ph95b6c7d8e9 → pm39f0a1b2c3`。当时未写入本文件，此条为 2026-11-12 补记，细节以 gw2 `releases/20261111-light-794509e3/` 与 `backups/20261111-light-794509e3/` 为准。

## 历史应用版本：2026-11-07 00:05 `20261107-turnorder-986a21ab`（简明模式对话轮列表「从旧到新」开关）

- PR [#156](https://github.com/arkstudio-ai/OpenBox/pull/156) 合并至 `main@986a21ab`。对话轮列表默认最新在上，读对话时序是反的；`GET /api/admin/trajectories/users/{id}/turns` 新增 `order=asc`，翻页由服务端反转，前端筛选区加「从旧到新」开关（URL `order=asc`）。无迁移、无配置变更。
- 后端补丁 **2 个文件**：以线上 `20261104-gatefix-538e43b6` 为底 COPY `trajectory/lite.py`、`trajectory/worker/routes.py`（`releases/20261107-turnorder-986a21ab/patch/`）。切换前核对：这两个文件线上与 `538e43b6` 逐字节一致；`build.sh` 核对镜像内文件一致、`/app` 其余文件与底镜像清单一致、模块可导入。**线上其余未入库文件原样保留。**
- 前端 `openbox-frontend-v2:20261107-turnorder-986a21ab`：本机 buildx amd64 从 `main@986a21ab` 干净归档构建，经 `oss://bossip/_deploy-tmp/` 中转（`aliyun oss` 要带 `--region cn-shanghai`）、gw2 `sha256sum -c` 后装载，`nginx -t` 通过，中转对象已删。
- 切换 `releases/20261107-turnorder-986a21ab/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 44 表）→ 空闲门禁一次即 0 → backend 16:04:38 → worker → frontend，全部 healthy，16:05:48 UTC 完成；alembic 仍 `ph95b6c7d8e9`；解析后 compose 只有三处镜像引用变化；`OPENBOX_MANAGED_CACHE=true` 仍在。
- 验证：`/health` ok，首页 app-build 为新 tag，`/api/environment`、Logto 配置 GET 200，`/users/x/turns?order=asc` 匿名 401；切换后 backend/worker 日志无 traceback。线上 worker 容器内只读调用 `list_user_turns`（497 轮的用户）：`desc` 从 11-03 往回、`asc` 从 09-16 往后，两个方向第二页都接得上。未在线上页面点开关验收（本地已验）。
- 回滚：恢复 `releases/20261107-turnorder-986a21ab/before/docker-compose.override.yml`（三项回 `20261104-gatefix-538e43b6`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS、高德、light-test 未发布。

## 历史应用版本：2026-11-04 18:00 `20261104-gatefix-538e43b6`（预热桌面三连修 + 简明模式回放）

- PR [#144](https://github.com/arkstudio-ai/OpenBox/pull/144)、[#145](https://github.com/arkstudio-ai/OpenBox/pull/145)、[#148](https://github.com/arkstudio-ai/OpenBox/pull/148)、[#146](https://github.com/arkstudio-ai/OpenBox/pull/146) 合并至 `main@538e43b6`。起因是 11-04 下午两个新用户每轮报错，查出三个独立问题：① 预热桌面领取后卡在 `pool_state=assigning`（巡检 probe 把 `pending` 改成 `up`，让激活自己的校验快照失效，死循环），资源门又只认 `assigned`，连纯文本对话都 423 `RESOURCE_CONTROL_HELD`；② 11-01 起新分配的 5 台预热桌面在激活时装上了带 `resource_admission_v2` 的 action server，要求 journal 头，gw2 后端从未钉过 journal，这 5 台上所有带围栏请求 100% 409 `RESOURCE_JOURNAL_CHANGED`，表现为 "Runtime preparation may have partially completed"（light-test 11-03 的 PR #130 修过，但只在 light-mode）；③ 21 台 v1 老桌面上纯文本回合结束时的 `cache_release` 被桌面答 409 `CACHE_TASK_FENCE_CHANGED`（本 run 没有 task 行），后端当成"结果不明"进 manual_review，11-02 起约一半。
- 修法：#144 巡检只 probe 已稳定通道、loop 在桌面未 `assigned` 时降级为纯对话；#145 把 #130 两个提交 cherry-pick 到 main（首次带围栏请求前自动钉 journal，不 bind）；#148 `definitive_rejection` 把释放阶段的 `CACHE_TASK_FENCE_CHANGED` 按 `released=False` 结算；#146 简明模式会话回放与生成提示词全文（后端 + 前端）。无迁移、无配置变更。
- 后端补丁 **11 个文件**：以线上 `20261104-taskdone-fcccf2e3` 为底（`releases/20261104-gatefix-538e43b6/patch/`）。切换前全树比对：线上 930 文件相对 main 有 17 个不同、6 个只在线上；本次触及的文件里 `agent/loop.py` 线上带 22 行 managed-cache 叠层，用 `git diff fcccf2e3..538e43b6` 打在线上版本上（无冲突），`assistant/resource_control.py`、`sandbox/wuying_desktop_service.py` 线上即 `fcccf2e3` 版本，其余 8 个文件直接带 main 版本。`build.sh` 核对镜像内 11 个文件逐字节一致、`/app` 其余文件与底镜像清单一致、模块可导入。**线上其余未入库文件原样保留。**
- 前端 `openbox-frontend-v2:20261104-gatefix-538e43b6`：本机 `docker buildx --platform linux/amd64` 从 `main@538e43b6` 干净归档构建（`VITE_BUILD_ID` 即 tag），`nginx -t` 通过，含 `admin-trajectories` 回放页；经 `oss://bossip/_deploy-tmp/` 中转、gw2 `sha256sum -c` 后 `docker load`，中转对象已删。
- 切换 `releases/20261104-gatefix-538e43b6/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 43 表）→ 空闲门禁一次即 0 → backend → worker → frontend 10:00:16 UTC 全部 healthy；alembic 仍 `ph95b6c7d8e9`；解析后 compose 只有三处镜像引用变化；公网首页 app-build 为新 tag，`/api/admin/trajectories/sessions/x/replay` 匿名 401，容器内 `definitive_rejection` / `patrol_may_probe` / `unsettled_pool_state` / `JOURNAL_PINNED_ATTR` / `release_completed` 探测全部命中，`OPENBOX_MANAGED_CACHE=true` 仍在。
- 线上手工处置（切换前）：桌面 `ecd-59gqmhmg44n8dzpq6` 的 `cloud_desktops.pool_state` 由 `assigning` 手工改 `assigned` 并提前激活重试，17:06 转 ready。5 台 v2 桌面的 journal 会在切换后各自第一次带围栏请求时自动钉住（`resource_control_leases.remote_journal_id` 由空变有即为生效证据）。
- 回滚：恢复 `releases/20261104-gatefix-538e43b6/before/docker-compose.override.yml`（backend/worker 回 `20261104-taskdone-fcccf2e3`，frontend 回 `20261103-videofix-12cecc23`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS、高德、light-test 未发布。

## 历史应用版本：2026-11-04 02:58 `20261104-taskdone-fcccf2e3`（视频还在生成时不发「任务完成」）

- PR [#137](https://github.com/arkstudio-ai/OpenBox/pull/137) 合并至 `main@fcccf2e3`。起因：视频工具的轮内等待预算只有 25 秒，模型常在作业仍在上游生成时结束本轮，`task_finished` 随即推「任务完成」，成片要等 `job_recovery.resume_conversation` 唤醒后才到。gw2 库实测：近 30 天 1167 条 `task_completed` 里 204 条发出时该会话有视频作业在途（作业建于通知前、完成于通知后），中位早 217 秒，涉及 6 个用户，近 7 天 121 条。改动：`notifications/events.py` 新增 `video_delivery_pending`，会话存在未结算 `video_jobs`（status 不在 completed/ready/failed/cancelled/refused/timeout/transfer_failed）时跳过 `task_completed`；`task_failed` 照发；唤醒的 followup 轮结束时作业已结算，仍会发一次正确的「任务完成」。单测 `tests/unit/test_video_task_notice.py`。
- 后端补丁 **1 个文件**：以线上 `20261103-videofix-12cecc23` 为底 COPY `notifications/events.py`（`releases/20261104-taskdone-fcccf2e3/patch/`）。切换前核对：线上该文件与合并前 main（`3ed4e708`）逐字节一致，补丁即 main 新版（sha256 `30cd88ca…`）。前端未动。**线上其余未入库文件原样保留。**
- 切换 `releases/20261104-taskdone-fcccf2e3/activate.sh`：配置快照 + 两库 dump → 空闲门禁一次即 0（凌晨）→ backend 18:57:27 → worker 18:57:53 UTC healthy；无迁移（仍 `ph95b6c7d8e9`）、无配置变更；解析后 compose 只有 backend/worker 两处镜像引用变化。
- 验证：`/health` ok，`/` 200，环境/Logto/权限/watch 探针按预期；容器内 `video_delivery_pending`、`VIDEO_WORKFLOW_GUIDANCE`、`subject_note` 探测命中，`OPENBOX_MANAGED_CACHE=true` 仍在；切换后 3 分钟 backend 日志无 traceback。未做真实对话验收（下一次有人让助理做视频，应只在成片贴进对话后才收到「任务完成」）。
- **顺带修复**：`trajectory-worker` 自 11-03 09:50Z（videofix 切换后 14 分钟）起一直 unhealthy，`Blob store health check failed error_type=TimeoutError` 每 15 秒一次共 2173 次，期间轨迹 projection/orphans 都在失败；容器到 OSS 内外网端点均 20 毫秒可达，是 worker 内的 OSS 客户端卡死。本次重建容器后恢复 healthy，之后只在重启瞬间对 4 条轨迹报 `CorruptContent`（卡死期间的半截 blob），再无告警。
- 回滚：恢复 `releases/20261104-taskdone-fcccf2e3/before/docker-compose.override.yml`（backend/worker 回 `20261103-videofix-12cecc23`），依次 `docker compose up -d --no-deps backend / trajectory-worker`；无库回滚。AWS 与高德未发布；light-test 另走 light-mode（PR #136 同类修复已于 11-04 02:35 上线）。

## 历史应用版本：2026-11-03 17:37 `20261103-videofix-12cecc23`（视频房间确认后真开工 + 带图提示词只用指代 + 语音开场/交办修正 + 盯现场）

- PR [#128](https://github.com/arkstudio-ai/OpenBox/pull/128)（I 轮：盯现场开关、这件活的提问并入任务单页）、[#129](https://github.com/arkstudio-ai/OpenBox/pull/129)（开场不复读任务名、刚挂断再拨不开场、新建对话/递交算交办）、[#131](https://github.com/arkstudio-ai/OpenBox/pull/131)（App 助理页即通话页，仅 App）、[#132](https://github.com/arkstudio-ai/OpenBox/pull/132) 合并至 `main@12cecc23`。#132 起因是 11-03 两个 gw2 案例：QWH 的"其他类型视频"房间在用户点"确认方案并开始制作"后只回了一段执行计划就停（0 次 video_generate、未扣费），秘书却播报"接下来会继续推进"；e 的罗技鼠标广告把产品照片当首帧、提示词写"纯白色罗技 GPW 二代"导致模型换主体，改成"参考图中的鼠标"才一致。改动：`tasks.submit` 对 `other_video` 也带 workflow（`video`），房间首条输入前注入"加载 video-production 技能、跳过口播环节、方案被接受后同一回合生成合成、只列剩余步骤不算结果"；结果播报 prompt 加"帮手回报即已停工，不得承诺继续推进"；`video_generate` validate 绑定首帧/尾帧/参考图时输出 `subject_note=`；技能 `prompt-recipes.md` 与秘书 prompt 加同一条指代规则。
- 后端补丁 **13 个文件**：以线上 `20261103-rooms4-bf377ba8` 为底 COPY `api/voice.py`、`assistant/commands.py`、`assistant/results.py`、`assistant/secretary.py`、`tool/assistant_tools.py`、`tool/video_production.py`、`voice/bridge.py`、`voice/handoff.py`、`voice/phrases.py`、`voice/prompt.py`、`voice/tools.py`、`voice/turns.py`、`.openbox/skills/video-production/references/prompt-recipes.md`（`releases/20261103-videofix-12cecc23/patch/`，`rooms5` 那份 3 文件补丁被本次覆盖，未切换过）。切换前核对：这 13 个文件里 12 个线上版本与 `bf377ba8` 的 git 版本一致；`assistant/secretary.py` 线上是 10-28 的旧版（少 10-29 `98091a2c` 的档次文案），本次带到 main 版本。容器内全树比对相对线上只有这 13 个文件不同（另两处 `openbox.json`/`billing-rates.json` 是 bind-mount 配置，不在镜像里）；导入检查通过。前端从 `main@12cecc23` 干净归档本机 buildx amd64 构建（相对 rooms5 只多 `voice.json` 两处文案），经 OSS 中转 `sha256sum -c` 后装载。**线上其余未入库文件原样保留。**
- 切换 `releases/20261103-videofix-12cecc23/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 44 表）→ 空闲门禁（本次把"30 分钟没有新回合的通话"视为空线，QWH 15:52 的那通一直挂着）第三次为 0 → backend 09:36:11 → worker → frontend 09:37:11 UTC healthy；无迁移（仍 `ph95b6c7d8e9`）、无配置变更；解析后 compose 只有三处镜像引用变化，三容器重启 0。
- 验证：`/health` ok，公网 app-build 为新 tag，`/api/environment`、Logto 配置 200，`/api/assistant/watch` 匿名 401；容器内 `VIDEO_WORKFLOW_GUIDANCE`、`subject_note`、`has stopped for now`、`参考图片1的鼠标`、`盯现场` 探测全部命中，`OPENBOX_MANAGED_CACHE=true` 仍在；切换后 25 分钟日志只有既有的桌面续费 `PurchaseUncertain`。未做真实对话验收。
- **桌面技能同步**：内置视频技能只在桌面安装通道时自动下发，已有桌面不会自己更新。切换后用新后端容器跑 `sandbox.skill_runtime.ensure_desktop_video_skill`（`releases/20261103-videofix-12cecc23/skill_sync.py`，并发 3）推到 22 台 running+up+assigned 桌面，每台 14 条云助手命令约 59 秒，全部 OK（09:39–09:47 UTC），抽查 `ecd-b9oizzx4rfhbsm1uh` 的 `prompt-recipes.md` 已含新规则；4 台 prewarm 与 1 台 tunnel down（`ecd-1t9sgqmeo58syeefh`）未推，分配/重建通道时会自动带上。
- 配套 App：iOS **1.0.48 (59)** 2026-11-03 17:37 上传 TestFlight（Delivery `78cce41e-11ed-4d52-a027-9a50e5c51e74`），Android **1.0.48 (59)** 正式签名包同时出（桌面 `BossIP-Android-1.0.48-59/`），源码 `main@12cecc23` + 版本号提交（分支 `app/1.0.48`，首次把 I 轮从 main 发出，1.0.47 在分支上）；见 [MOBILE_RELEASE_1_0_48_20261103.md](MOBILE_RELEASE_1_0_48_20261103.md)。
- 回滚：恢复 `releases/20261103-videofix-12cecc23/before/docker-compose.override.yml`（三项均为 `20261103-rooms4-bf377ba8`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚；桌面上的技能文件不必回退（旧后端下次安装通道会按自己的 bundle 覆盖）。AWS 与高德未发布。

## 历史应用版本：2026-11-03 15:42 `20261103-rooms4-bf377ba8`（首次四步引导 + "怎么用"随时呼出）

- PR [#126](https://github.com/arkstudio-ai/OpenBox/pull/126)（H 轮）合并至 `main@bf377ba8`，前端另含 `6e006216`（仅测试桩补 `tourSeen` 字段，镜像仍以 bf377ba8 命名）。内容：第一次打开助理页弹四步引导（你只跟我说 → 我开任务单派帮手 → 点任务单去现场 → 做好了我回报），不叠在初次见面问答上；顶栏/应用栏"怎么用"随时重放；服务端 `assistant_intro.tour_seen` + `POST /api/assistant/intro` 事件 `tour`，跨端只弹一次，老服务端缺字段按已看过。见 [VOICE_SEAM_PLAN_20261031.md](VOICE_SEAM_PLAN_20261031.md) 第 12.6 / 12.7 节。
- 后端补丁 2 个文件：以线上 `20261103-rooms3-ad6f1661` 为底 COPY `assistant/profile.py`、`api/assistant.py`（切换前核对线上这两个文件与旧 main 一致），容器内全树比对仅此两处不同。前端 buildx amd64 构建经 OSS 中转装载，资源含 `assistant.tour`。
- 切换 `releases/20261103-rooms4-bf377ba8/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 44 表）→ 空闲门禁一次即 0 → backend 07:41:15 → worker → frontend 07:42:14 UTC healthy；无迁移、无配置变更；三容器重启 0。
- 验证：`/health` ok，公网 app-build 为新 tag，环境/Logto 200，权限与 profile 匿名 401；容器内 `intro_from_extra` 含 `tour_seen`；切换后日志无 traceback。真机未验。
- 配套 App：iOS **1.0.46 (57)** 2026-11-03 15:44 上传 TestFlight（Delivery `05d8e060-94bd-4b11-aafa-fabe70d92201`），Android **1.0.46 (57)** 正式签名包同时出（桌面 `BossIP-Android-1.0.46-57/`，已发给用户），源码 `main@bf377ba8` + 版本号提交，带上 G 轮任务卡档位显示与 H 轮引导；见 [MOBILE_RELEASE_1_0_46_20261103.md](MOBILE_RELEASE_1_0_46_20261103.md)。
- 回滚：恢复 `releases/20261103-rooms4-bf377ba8/before/docker-compose.override.yml`（三项均为 `20261103-rooms3-ad6f1661`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS 与高德未发布。

## 历史应用版本：2026-11-03 15:26 `20261103-rooms3-ad6f1661`（交代一件活不再先过两张卡；助理提示精简）

- PR [#123](https://github.com/arkstudio-ai/OpenBox/pull/123)（系统提示词：回复长度上限、助理/帮手/任务单流程说明、五个状态词）与 [#125](https://github.com/arkstudio-ai/OpenBox/pull/125)（G 轮）合并至 `main@ad6f1661`。G 轮：`tasks.submit` 新增 `let_user_choose`（默认 false），默认不出"视频档次""安排这件事"两张卡：有 `project_id` 就用，没有就按提议名找同名或新建项目；任务 AI 用用户默认；视频类型未定按"其他类型视频"，档位用配置默认视频模型的预设（gw2 上是 **快速档 MiniMax-H3-Max-Turbo 768p**）；回执多 `arranged` 字段，助理一句话说明放在哪、什么档；任务视图与 Web 任务卡显示档位。只有用户要自己选时才出卡。见 [VOICE_SEAM_PLAN_20261031.md](VOICE_SEAM_PLAN_20261031.md) 第 12.4 / 12.7 节。
- **后端补丁 6 个文件**：以线上 `20261102-rooms2-9a0b00de` 为底 COPY `assistant/placement.py`、`model_choices.py`、`reads.py`、`runtime.py`、`tool/assistant_tools.py`、`voice/prompt.py`（`releases/20261103-rooms3-ad6f1661/patch/`），容器内全树比对仅这 6 个文件不同。其中 **`model_choices.py` 与 `assistant_tools.py` 的 `video_tier` 从线上 10-28 的三档旧版（fast/standard/premium）追到 main（五档预设 ultra/high/medium/low/fast + 兼容旧 standard/premium 答案）**；切换后容器内 `catalogue()` 列出五档，默认档解析为 fast。前端从 `main@ad6f1661` 构建（任务卡显示档位）。**线上仍有 16 个未入库文件原样保留。**
- 切换 `releases/20261103-rooms3-ad6f1661/activate.sh`，三次尝试：① 07:08 UTC 切换完成后被脚本自己的校验回滚——校验里沿用了上一版"保留线上旧 `video_tier` 行"的 `grep -c`，这次该行已换成 main 版本，计数为 0 触发 ERR 回滚，07:10 回到 rooms2（三容器健康，公网 502 约 1 分钟）；② 07:11 修正脚本后重跑，空闲门禁遇到一个正在跑的任务（`session_7YBSFW0B…`）等了 10 分钟；③ 用户指示直接切换，07:24 去掉门禁重跑（`setsid nohup` 启动，云助手会随命令结束回收后台进程），实际开始时门禁已为 0，backend 07:25:24 → worker → frontend 07:26:23 healthy。配置快照 + 两库 dump（业务 123 表、轨迹 44 表）各三份在 `backups/20261103-rooms3-ad6f1661/`；无迁移（仍 `ph95b6c7d8e9`）、无配置变更；三容器重启 0。
- 验证：`/health` ok，公网 app-build 为新 tag，`/api/environment`、Logto 配置 200，权限/watch 匿名 401；容器内 `SubmitArgs.let_user_choose` 存在、提示词含 `arranged`、`default_video_choice` 解析为 fast；切换后 4 分钟日志无 traceback。未做真实对话验收（下一次用户交办应不再弹档位和位置卡）。
- App 端：任务卡的档位显示随下次发版（1.0.45 不含）。
- 回滚：恢复 `releases/20261103-rooms3-ad6f1661/before/docker-compose.override.yml`（三项均为 `20261102-rooms2-9a0b00de`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS 与高德未发布。

## 历史应用版本：2026-11-02 19:25 `20261102-rooms2-9a0b00de`（叫法收口：助理 / 帮手 / 任务单 / 现场；任务卡一个主按钮；通话页卡片栏可拖可收）

- PR [#120](https://github.com/arkstudio-ai/OpenBox/pull/120)（通话页卡片栏可拖动改高、可收起、字号加一档、当前任务的任务卡页）、[#122](https://github.com/arkstudio-ai/OpenBox/pull/122)（方案第 12 节）、[#124](https://github.com/arkstudio-ai/OpenBox/pull/124)（F 轮）合并至 `main@9a0b00de`。F 轮内容：执行页头部改为"「X」现场 · 帮手在做 / 帮手等你 / 停了 / 做完了 / 出错了"，按钮"回助理"，现场输入框"给这件活加要求…"；任务卡状态统一为五个词（在做 / 等你 / 停了 / 做完了 / 出错了），按状态只出一个主按钮（他在问你 / 去现场 / 再来一轮 / 继续），帮手的提问直接显示在任务卡上；通话页与语音口播改为"盯现场 / 帮手"。见 [VOICE_SEAM_PLAN_20261031.md](VOICE_SEAM_PLAN_20261031.md) 第 12 节。
- 后端只改两个文案文件：以线上 `20261102-rooms-a9278fd2` 为底 COPY `voice/room.py`、`voice/phrases.py`（`releases/20261102-rooms2-9a0b00de/patch/`），容器内全树比对仅这两个文件不同，导入检查通过。前端从 `main@9a0b00de` 干净归档本机 buildx amd64 构建，经 OSS 中转，`sha256sum -c` 后装载，中转对象已删。**线上 18 个未入库文件仍原样保留。**
- 切换 `releases/20261102-rooms2-9a0b00de/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 43 表，`backups/20261102-rooms2-9a0b00de/activation-20261102T112340Z/`）→ 空闲门禁一次即 0 → backend 36 s → worker 10 s → frontend 12 s healthy，11:24:47–11:25:55 UTC。无迁移（仍 `ph95b6c7d8e9`）、无配置变更；解析后 compose 只有三处镜像引用变化，三个应用容器重启 0。
- 验证：`/health` ok，公网首页 200 且 app-build 为新 tag，`/api/environment`、Logto 配置 200，`/api/agent/permission`、`/api/assistant/watch` 匿名 401；前端资源含"去现场"；容器内 `room_interjection` 已是"「X」那边帮手做好了，要看吗？"；切换后 6 分钟后端日志无 traceback。真实通话与真机验收仍未做。
- 配套 App：iOS **1.0.45 (56)** 2026-11-02 19:28（北京时间）上传 TestFlight（Delivery `5bb23d5c-de58-485e-a271-5e80fbbf5f4e`），Android **1.0.45 (56)** 正式签名包同时出（桌面 `BossIP-Android-1.0.45-56/`），源码 `main@9a0b00de` + 版本号提交；见 [MOBILE_RELEASE_1_0_45_20261102.md](MOBILE_RELEASE_1_0_45_20261102.md)。
- 回滚：恢复 `releases/20261102-rooms2-9a0b00de/before/docker-compose.override.yml`（三项均为 `20261102-rooms-a9278fd2`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS 与高德未发布。

## 历史应用版本：2026-11-02 17:37 `20261102-rooms-a9278fd2`（任务间形态：对话卡、任务间头部、控制事件进通话、焦点、房间进度、语音进门）

- PR [#113](https://github.com/arkstudio-ai/OpenBox/pull/113)、[#115](https://github.com/arkstudio-ai/OpenBox/pull/115)、[#117](https://github.com/arkstudio-ai/OpenBox/pull/117)（#114、#116 的提交随后两者一并进入）合并至 `main@a9278fd2`。内容是 [VOICE_SEAM_PLAN_20261031.md](VOICE_SEAM_PLAN_20261031.md) 第 11 节五轮：通话页对话卡与 Web 通话窗转写（新语音事件 `transcript`/`focus`）、执行页"你在任务间：「X」· 回到总助理"头部（`task_control` 加 `task_title`/`archived`）、受理回执与重复任务错误带链接、任务列表按链折叠与过期提示、新任务归档同链已结束旧任务（**新列 `assistant_tasks.superseded_by_task_id`，迁移 `ph95b6c7d8e9`**）；任务被停/待核对/暂停/恢复时电话里当场一句（总线 `assistant.task.control` + `ControlWatcher`）、任务页输入进共享上下文；开场与指令点名当前任务、`task_blocker` 快读；执行会话工具进度口播（`RoomProgress`）；语音进门/出门（`room_enter`/`room_leave`，房间内交办走任务页同一条输入路径，房间回复直接播，别的任务只插播一句）。
- **后端仍按叠补丁方式发布，这次补丁范围大**：切换前全树比对线上 `20261031-seam-c00f2b0d` 与 `main@a9278fd2`：39 个文件不同、5 个只在线上（managed cache 四个 + `openbox.json`）、6 个只在 main。本次涉及的 21 个旧文件里 4 个（`api/voice.py`、`voice/bridge.py`、`voice/events.py`、`voice/prompt.py`）线上版本比旧 main 还旧（10-28，缺 `phase.hearing` 与 10-29 文案），属于线上落后而非未入库补丁；为保证 voice 包内部一致，补丁以线上镜像为底 COPY **整包 `voice/`（41 文件）+ `api/voice.py` + `assistant/commands|control|reads|runtime|session_control|task_context.py` + `bus/events.py` + `db/base.py` + `db/models/assistant.py` + 新迁移 + `core/model_tiers.py`（`voice/model_names.py` 依赖）**，共 53 文件（`releases/20261102-rooms-a9278fd2/patch/`），`tool/assistant_tools.py` 等其余 18 个线上不同文件（含 `video_tier` 一行、`assistant/model_choices.py`、`agent/loop.py`、sandbox/wuying 系列）**原样保留**。容器内全树比对：相对基底只有这 53 个文件中的 29 个实际变化，其余与线上已一致；导入检查 55 个工具、`DIRECT` 含 `room_enter/room_leave/task_blocker`、`superseded_by_task_id` 列映射存在、`alembic heads` 为 `ph95b6c7d8e9`。前端从 `main@a9278fd2` 干净归档本机 buildx amd64 构建，经 `oss://bossip/_deploy-tmp/` 中转，`sha256sum -c` 后装载，中转对象已删。**线上仍有 19+ 个文件不在 git，其作者仍需合回 main。**
- 切换 `releases/20261102-rooms-a9278fd2/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 41 表，`backups/20261102-rooms-a9278fd2/activation-20261102T093504Z/`）→ 空闲门禁一次即 0 → backend 38 s（启动时 `alembic upgrade head` 把业务库从 `ph84a5b6c7d8` 升到 `ph95b6c7d8e9`，`superseded_by_task_id` 列存在）→ worker 9 s → frontend 10 s healthy，09:36:18–09:37:29 UTC。无配置变更；解析后 compose 只有三处镜像引用变化，三个应用容器重启 0。
- 验证：`/health` ok，公网首页 200 且 app-build 为新 tag，`/api/environment`、Logto 配置 200，`/api/agent/permission`、`/api/assistant/watch`、`/api/assistant/tasks` 匿名 401；前端资源含 `room.here`；容器内 `OPENBOX_MANAGED_CACHE=true` 仍在。切换后 8 分钟后端日志只有一条与本次无关的桌面续费 `PurchaseUncertain`（池自动续期尚未可见），worker 的 `CorruptContent` 轨迹投影告警为既有。**未做真实通话验收**（对话卡、进门、控制备注都只过了单元/集成测试）。
- 配套 App：iOS **1.0.44 (55)** 2026-11-02 17:40（北京时间）上传 TestFlight（Delivery `b0a3b285-7b13-4ed4-8ea3-aebac1e11f29`），Android **1.0.44 (55)** 正式签名包同时出（桌面 `BossIP-Android-1.0.44-55/`），源码 `main@a9278fd2` + 版本号提交；见 [MOBILE_RELEASE_1_0_44_20261102.md](MOBILE_RELEASE_1_0_44_20261102.md)。
- 回滚：恢复 `releases/20261102-rooms-a9278fd2/before/docker-compose.override.yml`（三项均为 `20261031-seam-c00f2b0d`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；库里多出的一列是可空列，旧代码不读它，不必回滚迁移。AWS 与高德未发布。

## 历史应用版本：2026-10-31 23:28 `20261031-seam-c00f2b0d`（执行页可解开待核对任务、助理核对工具、重复任务闸门）

- PR [#109](https://github.com/arkstudio-ai/OpenBox/pull/109)（方案）与 [#111](https://github.com/arkstudio-ai/OpenBox/pull/111)（实现）合并至 `main@c00f2b0d`。起因：10-31 艾薇兰会话里用户在执行页误触停止，任务取消并留下一步"结果未知"，之后每条消息都被 `ASSISTANT_EFFECT_UNRESOLVED` 拒绝，助理四次恢复失败后把用户支到执行页上并不存在的"我已核对，继续"按钮；14 天审计另见 40 个任务里 12 个是续不上后的重复提交。改动：后端新增助理工具 `tasks.acknowledge_effects`、`effect_unresolved_message` 改为面向模型与人的指引、`tasks.submit` 重复任务闸门 `ASSISTANT_DUPLICATE_TASK`、助理提示补规则；Web 执行页输入框上方给"我已核对，继续"、任务卡对已取消任务也给核对按钮、任务会话停止改红色加确认；App 同步并新增通话页待处理卡片栏（随 1.0.43 发版）。方案与审计见 [VOICE_SEAM_PLAN_20261031.md](VOICE_SEAM_PLAN_20261031.md)。
- **后端仍按叠补丁方式发布**：切换前比对线上 `20261031-permexpiry-30423d0a` 中本次涉及的 5 个文件，`assistant/control.py`、`commands.py`、`reporting.py`、`runtime.py` 与 main 一致，`tool/assistant_tools.py` 线上比 main 多一处未入库改动（`video_tier` 的 Literal 只保留 `fast/standard/premium`，文件日期 10-28）。因此补丁包里的 `assistant_tools.py` 是 main@c00f2b0d 版本再保留这一行，以线上镜像为底 COPY 5 个文件 + `py_compile` 打成 `openbox-backend:20261031-seam-c00f2b0d`（`releases/20261031-seam-c00f2b0d/patch/`）；容器内全树比对仅这 5 个文件不同，`import tool.assistant_tools` 55 个工具且 `tasks.acknowledge_effects` 已注册。前端从 `main@c00f2b0d` 干净归档本机 buildx amd64 构建，经 `oss://bossip/_deploy-tmp/` 中转，`sha256sum -c` 后装载，中转对象已删。**线上仍有 19 个文件不在 git（见上一条记录），加上这次发现的 `video_tier` 一行，下次任何从 main 的后端全量发布都会冲掉它们。**
- 切换 `releases/20261031-seam-c00f2b0d/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 41 表，`backups/20261031-seam-c00f2b0d/activation-20261031T152647Z/`）→ 空闲门禁一次即 0 → backend 26 s → worker 8 s → frontend 10 s healthy，15:27:57–15:28:54 UTC。无迁移（`ph84a5b6c7d8` 不变）、无配置变更；解析后 compose 只有三处镜像引用变化，基础设施容器未重建，三个应用容器重启次数 0。
- 验证：`/health` ok，公网首页 200 且 app-build 为新 tag，`/api/environment`、Logto 配置 200，`/api/agent/permission` 匿名 401，`/api/assistant/tasks/{id}/effects/acknowledge` 匿名 401；前端资源含 `ASSISTANT_DUPLICATE_TASK`；容器内 `assistant_tools.py` 含 `tasks.acknowledge_effects` 且 `video_tier` 行保留，`OPENBOX_MANAGED_CACHE=true` 仍在；切换后后端日志无 traceback。未做真实的"停止→待核对→电话里说核对过了→恢复"线上复现。
- 配套 App：iOS **1.0.43 (54)** 2026-10-31 23:39（北京时间）上传 TestFlight，Android **1.0.43 (54)** 正式签名包同时出（桌面 `BossIP-Android-1.0.43-54/`），源码 `main@c00f2b0d` + 版本号提交；见 [MOBILE_RELEASE_1_0_43_20261031.md](MOBILE_RELEASE_1_0_43_20261031.md)。
- 回滚：恢复 `releases/20261031-seam-c00f2b0d/before/docker-compose.override.yml`（三项均为 `20261031-permexpiry-30423d0a`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS 与高德未发布。

## 历史应用版本：2026-10-31 15:31 `20261031-permexpiry-30423d0a`（死循环不弹卡、过期权限卡置灰）

- PR [#104](https://github.com/arkstudio-ai/OpenBox/pull/104) 合并至 `main@30423d0a`。起因：10-31 武侠短片会话里模型把省略号截断的路径连传三次给 `share_file`，触发 doom loop 守卫向用户弹出 `doom_loop` 权限卡；卡 5 分钟过期后 App 仍可点，点「允许」弹英文 410。改动：后端 `agent/hooks.py` 死循环直接拦截并指示模型改参数，不再问用户；Web/App 权限卡按 `expires_at` 到点置灰并提示已过期，404/410 回复收起卡片并用中文 `errors.PERMISSION_GONE`。
- **线上后端不是 main 的产物**：切换前比对发现当时线上镜像 `20261029-cache-13294d27`（标签 base `e052edf7` + patch `video-fresh-generation`，再叠 10-29「managed cache」补丁，`backend.env` 有 `OPENBOX_MANAGED_CACHE=true`）相对 `main@30423d0a` 有 25 个文件不同、4 个文件（`sandbox/cache_recovery.py`、`sandbox/cache_runtime.py`、`sandbox/managed_cache.py`、`snapshot/storage.py`）只在线上，其中 19 个文件的线上版本在 git 任何分支都找不到。因此后端**没有**从 main 重建，而是在 gw2 上以线上镜像为底只覆盖 `agent/hooks.py`（sha `f43870f9…`，与 main 一致）打成 `openbox-backend:20261031-permexpiry-30423d0a`（容器内全树比对仅此一文件不同，alembic heads 仍 `ph84a5b6c7d8`）。前端从 `main@30423d0a` 干净归档本机 buildx amd64 构建（相对线上 `e052edf7` 只多 #104 与 `98091a2c` 语音文案），经 `oss://bossip/_deploy-tmp/` 中转，`sha256sum -c` 后装载，中转对象已删。**未入库的 managed cache 代码需要其作者尽快合回 main，否则下次任何从 main 的后端发布都会把它冲掉。**
- 切换 `releases/20261031-permexpiry-30423d0a/activate.sh`：配置快照 + 两库 dump（业务 123 表、轨迹 39 表，`backups/20261031-permexpiry-30423d0a/activation-20261031T0721*Z/`）→ 空闲门禁（租约/driver/通话/在途视频合计从 6 等到 0，约 7 分钟）→ backend 35 s → worker 9 s → frontend 15 s healthy，07:30:05–07:31:13 UTC。无迁移、无配置变更；解析后 compose 只有三处镜像引用变化，基础设施容器未重建。
- 验证：`/health` ok，公网首页 200 且 app-build 为新 tag，`/api/environment`、Logto 配置 200，`/api/agent/permission` 匿名 401；前端资源含 `PERMISSION_GONE`，容器内 hooks.py 哈希一致且 `OPENBOX_MANAGED_CACHE=true` 仍在。未做真实死循环复现。App 端需随下次发版带上。
- 配套 App：iOS **1.0.42 (53)** 于 2026-10-31 17:06（北京时间）上传 TestFlight，源码 `main@f5ed4f5f`，是 1.0.32 (43) 之后首个 iOS 构建，带上本次权限卡过期处理和 1.0.34–1.0.41 的全部客户端改动；见 [MOBILE_RELEASE_1_0_42_20261031.md](MOBILE_RELEASE_1_0_42_20261031.md)。Android 正式包仍为 1.0.41 (52)。
- 回滚：恢复 `releases/20261031-permexpiry-30423d0a/before/docker-compose.override.yml`（backend/worker `20261029-cache-13294d27`、frontend `20261028-fruit-welcome-e052edf7`），依次 `docker compose up -d --no-deps backend / trajectory-worker / frontend`；无库回滚。AWS 与高德未发布。

## 已发布（随 20261031 带上）：2026-10-29 `20261029-mobile-voice-98091a2c`（移动语音恢复与视频档位）

- 修复源码 `98091a2c56091884a53a7c0fee3593e97c0accc7` 已合并并推送 main。Android `1.0.41（52）` 的正式签名 APK 已压缩为 7z，连同更新说明发送至既有飞书产品交流群；群内已明确说明配套服务端尚待切换。
- 本地 `linux/amd64` Docker 构建完成，新 backend、trajectory-worker 与 frontend 镜像已在服务器装载并核验摘要、10 个后端交付源码文件、数据库 head 和网页 build-id。配置和两库备份可读性及摘要已验证，候选 Compose 与现行配置仅有三个应用镜像引用不同。
- **服务端尚未发布。** 四轮空闲等待均以 75 退出，未执行应用切换；这些等待命令已经结束，没有遗留自动切换进程。最终核查执行与视频任务已结束，但一通移动端语音的连接锁仍在续期（TTL 55 秒），属于真实连接而非遗留状态。现行镜像仍为下节的 `20261028-fruit-welcome-e052edf7`；六项服务健康，现行配置摘要保持一致。不能将镜像上传或 APK 交付视为服务端上线完成。
- 无新增数据库迁移或环境变量。语音继续官方直连，其他模型继续内部网关，记忆开关和历史模型配置保持原样。不会为发布取消或重放用户任务。
- 发布材料与已审查脚本位于 `/opt/openbox/releases/20261029-mobile-voice-98091a2c/`。继续发布前应重新核验配置 CAS、镜像和备份，再在业务空闲时运行 `activate.sh`；脚本在重启后端前再次检查空闲，并对异常切换恢复旧应用镜像。完成后必须运行运行中源码、配置、公网和稳定性核验；本记录不代表这些上线后步骤已完成。
- 回滚脚本已经准备，本轮未在生产执行回滚；数据库数据不回退。签名、定向测试、真实本地浏览器和 Android 原生焦点验收见 [Android 1.0.41 发布说明](MOBILE_RELEASE_1_0_41_20261029.md)，[脱敏交付证据](evidence/mobile-voice-recovery-release-20261029.json)明确区分 APK 已发送与服务端未激活。

## 历史应用版本：2026-10-28 `20261028-fruit-welcome-e052edf7`（语音确认后推进原任务）

- 修复源码 `main@e052edf759fc165e8db3d48aaa7fe0e5055446f9` 已推送远程。已授权的普通任务交办不再仅因会话属于项目而重复询问“是否发送”；确认后的新指令进入原任务，已知无副作用的卡片拒绝允许恢复一次，不重放结果不明的操作。语音根据实际投递和执行回执播报进度，等待提示不再复用旧卡片回复。网页和 Flutter 在等待卡片操作时停止“正在执行”显示。
- 本机从干净 Git 归档构建 `linux/amd64` 后端与网页镜像，基础镜像沿用此前发布的固定摘要。backend、trajectory-worker、frontend 均更新至本标签。传输包 SHA-256、镜像身份、两项迁移 head、Nginx 配置与网页 build-id 核验通过；装载后、运行中的后端和 worker 均校验了 12 个变更源码文件。
- 完整 Compose 对比仅有上述三个镜像引用变化。配置文件哈希保持一致，语音通话仍为官方直连，文字、向量和排序仍为内部网关，`memory.semantic_recall=false` 沿用发布前配置。PostgreSQL、Redis、Qdrant 容器未重建。
- 无新增数据库迁移：业务库 `ph84a5b6c7d8`，轨迹库 `t0007_turn_alerts`。发布前配置与两库备份已验证，保留在 `/opt/openbox/releases/20261028-fruit-welcome-e052edf7/`。先等待活动执行、Driver、通话和在途视频任务归零，在重启后端前再次核对；没有取消或重新提交用户任务。
- 六项服务健康，三个新容器重启次数均为 0，启动后的日志未见 traceback 或 ERROR。worker 的 writer、db、spool、blob_store 均健康。公网首页、environment API、登录配置接口和新 build-id 通过核验；内置浏览器只读验证登录后的个人助理页面正常加载。
- 公网采样：首页 109/109 次为 200；environment API 在切换期间有 7 次 502，失败样本跨度 19.6 秒，相邻成功样本界定窗口不超过约 26.2 秒，之后持续恢复超过 3 分钟。此次为单实例切换，不宣称零停机。
- 发布前仅运行相关定向测试及本地真实浏览器模拟麦克风验收，详见 [Android 1.0.40 发布说明](MOBILE_RELEASE_1_0_40_20261028.md)。正式 APK `1.0.40（51）` 与本次修复源码一致、正式证书一致，可覆盖升级。本次发布核验未触发付费生成或公开发布，也未重跑全量测试。
- 回滚时先确认业务空闲，再执行发布目录中的 `rollback-application.sh`；脚本校验当前 override 摘要，恢复上一版三个应用镜像并逐项等待健康，保留当前数据库数据。此轮未在生产执行回滚。旧镜像、备份和发布包保留；私有临时中转对象仍保留在本次发布专属前缀，签名下载链接一小时后失效。
- AOCI 既有 observe 证据审查仍待完成，未宣称完整系统认知或索引对齐。[脱敏发布证据](evidence/fruit-welcome-release-20261028.json)记录镜像、APK 摘要与检查结果。

## 历史应用后端：2026-10-28 `20261028-voice-delegation-21ed11e9`（语音委托、批量续接与发布回执）

- PR [#102](https://github.com/arkstudio-ai/OpenBox/pull/102) 已合入 `main@21ed11e9`。修复确认卡暂停后遗漏未启动的批量任务、语音播报旧状态，以及发布失败或不明结果被误报成功；保留用户原始意图和授权，不重复执行不确定的外部操作。
- 发布回执按精确标题、作品身份和原尝试时间范围核验，拒绝多候选、相似标题或后来同名上传；只读核验不会覆盖原作品编号或重发视频。桌面执行支持只读安装目录、本地文件上传及超时后的页面观察，保留已有草稿。
- 本机从合并提交的干净归档构建 `linux/amd64` 镜像。装载前校验压缩包 SHA-256，装载后及运行中分别校验 24 个变更源码文件；backend 与 trajectory-worker 更新为同一镜像，前端保留 `openbox-frontend-v2:20261028-voice-runtime-e56ab5d3`，其余四项服务容器 ID 保持不变。六项服务健康，两个新容器重启次数均为 0。
- 生产配置仅改变上述两项镜像引用；完整 Compose 解析结果及配置哈希核验通过。语音通话保持官方直连，文字、向量和排序保持内部网关，`memory.semantic_recall=false` 沿用发布前配置。
- 无新增迁移：业务库 `ph84a5b6c7d8`，轨迹库 `t0007_turn_alerts`。配置、两库 dump、可读目录清单、旧镜像和回滚脚本保留在 `/opt/openbox/releases/20261028-voice-delegation-21ed11e9/`。切换前等待执行租约、Driver、通话和在途视频任务全部归零，没有取消或重新提交用户任务。
- 发布前定向验收：后端 336 项；最后回执加固后相关发布/业务结果组 58 项（与前组重叠）；前端 57 项。内置浏览器真实模拟麦克风验收覆盖两项旧任务批量修订、人工卡片确认及后续语音状态。未跑全量测试。发布后只读验证线上个人助理页面成功加载；未发起新的视频公开发布或审核验收。
- 公网切换采样：首页全部 200；environment API 有 6 次 502，失败样本跨度 16.3 秒，相邻成功样本界定的不可用窗口不超过约 23.8 秒，随后持续恢复。单实例切换不宣称零停机。
- 回滚：先确认业务空闲，再执行上述发布目录的 `rollback-application.sh`；脚本核对当前 override 摘要、恢复原应用镜像，逐项等健康并 reload Nginx，保留当前数据库数据。此次没有在生产执行回滚。私有中转对象已清理，本地和服务器镜像包保留。
- AOCI 既有 observe 证据审查积压仍在，未冒充完整系统认知或索引对齐。详见[脱敏发布证据](evidence/voice-delegation-release-20261028.json)。

## 历史阿里云前端：2026-10-21 20:47 `20261021-desktop-input-d0c0e956`（远程桌面输入开关）

- 修复“允许操控”已勾选但键鼠无响应：固定版本的无影 SDK 中，`enableInput` 控制 live engine，`setInputEnabled` 修改 local config，两者不是新旧替代 API。开关和重连时同步更新两者，保留默认只读、键盘/IME、触屏与 Client 鼠标模式。
- 6 项桌面组件定向测试、两份 TypeScript 配置检查和 Vite 生产构建通过。源码 `d0c0e956`；此前 `main` 的前端与实际生产基底 `be75d22d` 无差异。基于生产前端镜像覆盖新构建静态文件，保留已有 Nginx 配置与旧哈希资源，其他服务未重建。无数据库变更。
- 配置备份 `backups/20261021-desktop-input-d0c0e956/activation-20261021T124649Z/`；空闲门禁全为 0 后只切 frontend，healthy、重启 0，Nginx 检查通过，公网 build-id 匹配、environment 200。
- 已在 andrewwang 网页账号重载新版本，实测勾选后鼠标切换标签页、键盘输入 `123`，取消勾选后鼠标和键盘均不生效，重新勾选恢复。此前按用户明确授权重启其云电脑，未重置镜像或删除文件；旧网页在重启后仍复现，最终通过 SDK 开关修复。详见 [修复说明](DESKTOP_INPUT_FIX_20261021.md) 与 [证据](evidence/desktop-input-release-20261021.json)。回滚仅恢复 frontend 到 `20261021-assistant-be75d22d`。

## 历史阿里云后端：2026-10-21 18:36 `20261021-question-anchor-27dfeb87`（问答续接轮次修复）

- 问答续接从模型实际可见的 canonical user 选择轮次锚点，避免将等待确认时被拒绝的 SQL user 当作触发消息，导致 `Assistant parent crosses its logical turn` 并持续阻塞恢复。保留严格跨轮校验。相关 96 项定向测试通过。
- 基于实际线上 `20261021-voice-address-131cb413` 镜像，仅替换 `agent/loop.py`，源码提交 `27dfeb87`，生产哈希一致。配置与两库备份在 `backups/20261021-question-anchor-27dfeb87/activation-20261021T102640Z/`，两份 dump 已验证可读。空闲门禁后只切 backend，healthy 后 reload Nginx；无迁移，其余服务容器不变。
- 已对命中的历史会话进行精确恢复：归档一个没有内容和模型消耗的坏尾部回复，追加审计事件，保留原事件与视频素材；取消三个已被新意图取代的排队请求，只恢复最新请求。该请求已成功生成新方案和费用确认卡，当前为正常的 `waiting_input`，尚未确认新一轮付费制作。
- 生产 backend healthy、重启 0，`/api/environment` 200；未对切换期间做连续可用性采样。原有 trajectory-worker unhealthy 未处理。回滚仅恢复 backend 到上述基底镜像并健康后 reload Nginx，不回滚已继续推进的业务数据库。详见 [修复说明](QUESTION_TURN_ANCHOR_FIX_20261021.md) 与 [发布证据](evidence/question-anchor-release-20261021.json)。

## 历史阿里云后端：2026-10-21 14:38 `20261021-voice-address-131cb413`（称呼仅接通一次）

- PR [#94](https://github.com/arkstudio-ai/OpenBox/pull/94) 无冲突合并至 `main@131cb413`。语音仅在接通问候时使用一次当前称呼；后续结果、确认、插话和连接恢复自然接话，不重复称呼。用户先开口时不补叫。覆盖中英文和首次问候，用户称呼设置及文字助手规则不变。
- 23 项话术和身份测试通过。基于线上 `20261021-voice-handoff-c77f2e5b` 仅替换 `voice/prompt.py`、`voice/phrases.py`，哈希均与合并提交一致；无迁移。配置和两库备份：`backups/20261021-voice-address-131cb413/activation-20261021T063740Z/`，dump 目录可读。空闲门禁全部为 0 后只切 backend，healthy 后 reload Nginx。其他配置哈希与其余服务容器 ID 不变。
- 后端 healthy、重启 0；首页 / environment / Logto 配置 200，音色接口匿名 401。切换期间 API 约 31 秒 502 后恢复；未进行真实语音验收。原有轨迹 worker unhealthy 保持原状。OSS 临时脚本已清理。回滚仅恢复 backend 到 `20261021-voice-handoff-c77f2e5b` 并健康后 reload Nginx，无库回滚。AWS 与高德未发布。详见 [发布证据](evidence/voice-address-release-20261021.json)。

## 历史阿里云后端：2026-10-21 14:26 `20261021-voice-handoff-c77f2e5b`（语音漏转交保护）

- PR [#92](https://github.com/arkstudio-ai/OpenBox/pull/92) 合并至 `main@c77f2e5b`，解决 6 处冲突，保留当前持久接收和重复发言提交保护。统一语音状态与模型选择口径，禁止口播内部编号与具体视频模型名；旧工具路径增加限时漏转交检查与一次补促，统一转录路径不重复补交。
- 以实际线上 `20261021-assistant-be75d22d` 为基础仅替换 7 个语音模块，生产哈希与合并提交一致。无迁移，其他配置、前端、worker 和基础设施容器 ID 不变。备份 `backups/20261021-voice-handoff-c77f2e5b/activation-20261021T062452Z/` 含配置与两库 dump，均已验证可读。
- 相关 244 项测试通过。空闲门禁后只切换 backend，healthy 后 reload Nginx。后端 healthy、重启 0，首页 / environment / Logto 配置均 200，语音音色匿名 401。切换期间 API 约 28 秒 502 后恢复；未调用付费模型或进行真实语音验收。
- 轨迹 worker 发布前已 unhealthy（健康检查超时），保持原状。回滚仅将 backend 镜像恢复为 `20261021-assistant-be75d22d`，健康后 reload Nginx，无库回滚。详见 [修复与发布记录](VOICE_HANDOFF_GUARD_20261021.md)、[证据](evidence/voice-handoff-release-20261021.json)。AWS 与高德环境未发布。

## 历史阿里云后端：2026-10-20 17:18 `20261020-video-completion-da0bef1d`（视频完成自动续接）

- 修复视频后台完成时 Agent 仍忙而跳过唤醒、随后永不补发的竞态；完成事件持久排入下一轮收件箱，并用完成记录中的待投递标记补偿入队失败。续接继承提交视频时的任务意图与来源证据，使结果能正常进入个人助理汇报队列。
- 基于实际线上 `20261016-video-material-cae33477-r2` 镜像，仅替换 `video/job_recovery.py` 与视频工具中的完成标记一行；保留当前生产的其他修复。无迁移。前端、worker 和基础设施容器 ID 不变。
- 配置与两库备份：`backups/20261020-video-completion-da0bef1d/activation-20261020T091411Z/`。在执行租约、Driver、在途视频、活跃通话均为 0 时，只执行后端 `up -d --no-deps`，healthy 后 reload 前端 Nginx。
- 验证：本地 98 项测试通过；生产两模块哈希一致、后端 healthy、重启 0，首页 / environment / Logto 配置最终 200。environment 切换采样约 28 秒 502，随后恢复。未调用付费模型，真实出片和语音通话待实际使用验收。
- 详情：[修复与发布说明](VIDEO_COMPLETION_DELIVERY_FIX_20261020.md)、[发布证据](evidence/video-completion-release-20261020.json)。回滚恢复上述备份中的 override，只切换 backend，healthy 后 reload Nginx；无库回滚。

## 历史阿里云：2026-10-14 13:44 `20261014-companion-63dcb411`（PC 静音控制与安卓 1.0.35）

- 源码 `main@63dcb4112dc22832eb192070e21386af35b75227`，从干净归档构建 linux/amd64 镜像和正式签名安卓 APK `1.0.35（46）`。包含 PC 悬浮助手、快捷设置、自定义形象、展开与收起状态静音、紧凑输入框和安卓 AI 提示布局；移动端悬浮窗口尚未实现。
- 配置与两库备份 `/opt/openbox/backups/20261014-companion-63dcb411/activation-20261014T054254Z`；租约、进行中视频、活跃通话均为 0 后，依次 worker → backend → frontend 切换。三应用容器使用同一标签，基础设施容器保持原 ID。
- 无新迁移，业务库 `pg40c1d2e3f4`、轨迹库 `t0007_turn_alerts`；`.env`、`backend.env`、`openbox.json`、基础 compose 哈希一致，仅 override 的三项镜像更新。保留 Audio 3.1 默认及已有 RunningHub / Wan 配置，AWS 和高德环境本次未发布。
- 发布核验：六服务 healthy、重启 0；公网首页、environment、Logto 配置 200，app-build 与标签一致；助手形象与管理轨迹匿名请求 401。切换采样首页全部 200，environment 曾短暂 502，之后恢复。按要求没有执行测试、模拟器、真机业务复测或模型调用。
- 正式 APK 与 7z 签名、版本、哈希、ABI 和 16 KiB 对齐已核验；7z 及自 1.0.34 以来的更新简介已发送至指定飞书产品交流群。详情见 [安卓发布记录](MOBILE_RELEASE_1_0_35_20261014.md)、[发布证据](evidence/companion-release-20261014.json)。OSS 私有中转对象保留，未清理现有资源。
- 回滚：恢复上述备份目录的 `docker-compose.override.yml`，依次 `docker compose up -d --no-deps trajectory-worker`、`backend`、`frontend`，逐一确认 healthy。数据库与模型配置无需变更；保留旧镜像和备份。

## 历史阿里云：2026-10-13 17:45 `20261013-trajlink-1170e8e4`（轨迹产物「打开原文件」OSS 直链）

- 源码 `main@1170e8e4`（PR [#85](https://github.com/arkstudio-ai/OpenBox/pull/85) 合并）。同一镜像带上了 `253f1b8d` 之后 main 上队友未发布的提交：`b4237830` 悬浮助理与紧凑输入框（`5311ee4c` 合并）。三服务统一到本 tag。
- 内容：worker 新路由 `GET /api/admin/trajectories/sessions/{sid}/payloads/{payload_id}/link`，对 `storage_kind=asset` 的产物签发桶公网 host 的短时效 GET 直链（`TRAJECTORY_ASSET_LINK_SECONDS` 默认 600 秒），可见性 / 删除 / 位置规则同下载，签发前审计 `admin.trajectory.payload_link` 并复核观看者与行，留存副本回 409 `trajectory_payload_not_linkable`；`api/internal.py` 审计白名单加入该动作。前端产物面板对带 `source_asset_id` 的产物显示「打开原文件」，点击先开窗再填链接。背景：轨迹库 1,715 条视频产物中 924 条超过 worker 8 MiB 读取上限，受控下载看不了。文档：`docs/trajectory-rearch/maps/api.md` §2.2 8b、`SESSION_TRAJECTORY_PROTOCOL.md` §7。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `origin/main` 干净归档，本地核对镜像内路由与白名单、前端 app-build 与 `trajectory-payload-open` 资源、`nginx -t`。backend image `sha256:4baeac1c…7995b173`（压缩包 `7e677a5e…04fb4fbf`，234,854,805 B）；frontend image `sha256:db52e458…bd0d6ecda`（压缩包 `38a86e2b…8114b6df`，29,672,104 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，中转对象已删。
- 切换脚本 `releases/20261013-trajlink-1170e8e4/deploy_gw2_v17.sh`：备份配置与两库 dump（业务 120 表、轨迹 37 表，`backups/20261013-trajlink-1170e8e4/activation-20261013T0943*Z/`）→ 租约守门（0 租约、0 进行中视频、0 活跃通话）→ worker 9 s → backend 21 s → frontend 15 s healthy。09:44:10–09:45:04 UTC 完成。**无迁移**（业务库保持 `pg40c1d2e3f4`），`openbox.json` / `backend.env` 未动。
- 验证：backend 与 worker 容器内都能看到 link 路由，审计白名单含 `payload_link`，有效期 600；公网首页 200、app-build 为新 tag、`/api/environment` 200，`/api/admin/pricing`、`/api/admin/trajectories/sessions`、link 路由（经 nginx 到 worker 与 worker 直连）匿名均 401，前端资源含「打开原文件」按钮。三服务重启 0。合并前：后端轨迹 / worker 30 个文件全跑（与改动相关的仅两处路由计数常量 19→20；`test_trajectory_lite` 工具标签、`producers_delegation`、`worker_app_metrics` 三个失败在 main 上同样失败），前端 `admin-trajectories` 41 文件 324 条通过。**未做超管浏览器实测**（需 admin 账号登录轨迹监控打开一条带视频产物的会话点「打开原文件」）。
- 观察：backend 启动后 `agent.recovery` 对会话 `session_7YBVEBDJXT5V1YV6055XCZ18YE` 报两次 `Agent tail repair failed … Assistant parent crosses its logical turn`，是启动时的既有会话修复，与本次改动无关，未处理。
- 回滚：恢复备份目录的 `docker-compose.override.yml`（`20261013-creditcap-253f1b8d`），依次 `docker compose up -d --no-deps trajectory-worker / backend / frontend`；无库变更。AWS 未发布。

## 历史阿里云：2026-10-13 12:34 `20261013-creditcap-253f1b8d`（/v1 单次消耗上限 `max_credits`）

- 源码 `main@253f1b8d`（PR [#83](https://github.com/arkstudio-ai/OpenBox/pull/83)），相对上一版只多了 `max_credits`：合作方发送需求时给本次请求设积分上限，镜头生成与云端合成提交前按同一报价预校验，超限不提交、记录 `credit_cap.hit`，`GET /v1/sessions/{id}` 透出 `credit_cap`；文本调用不计入；网页/App 会话无此字段，行为不变。对外文档升 v1.3。
- 迁移：业务库 `pf39b0c1d2e3 → pg40c1d2e3f4`（`sessions.credit_cap` JSON 列）；轨迹库 `t0007_turn_alerts` 未动。三容器都切到该标签（worker 代码与上一版一致）。配置与两库备份 `backups/20261013-creditcap-253f1b8d/activation-*/`。
- 切换：`releases/20261013-creditcap-253f1b8d/deploy_gw2_v10.sh`，租约 0 → worker 9 s → backend 21 s → frontend 15 s healthy，0 重启。容器内核对 `catalogue()` `2026-10-12.1`、`SendMessageBody.max_credits` 存在；公网首页 build-id 匹配，`/api/environment` 200，`/v1/*` 与 `/api/admin/*` 匿名 401。
- 观察：启动恢复阶段对 10-10 的旧会话 `session_7YBVEBDJ…`（status=error，网页会话）报 `Agent tail repair failed … Assistant parent crosses its logical turn`，属该会话历史数据问题，与本次改动无关；轨迹 `ReadTooLarge` WARNING 同前几版。
- 回滚：恢复备份目录的 `docker-compose.override.yml`，旧镜像启动前 `alembic downgrade pf39b0c1d2e3`（只删一列），再依次 `up -d --no-deps trajectory-worker / backend / frontend`。

## 高德机：2026-10-16 01:05 `20261016-planquote-8b6babe2`（/v1 计划级预估与确认卡硬校验）

- 源码 `main@8b6babe2`（PR [#89](https://github.com/arkstudio-ai/OpenBox/pull/89) 合并）。内容：`video_generate action=quote_plan` 服务端按合作方资费重算整片（镜头 + 转写 + 合成）并登记为会话 `plan_quote`，模型报的数只对比不采信；card 2 标 `kind=plan_confirm`、「可以」带 `estimated_credits`，答该项时硬校验 余额 ≥ 总额（402 `INSUFFICIENT_CREDITS_FOR_PLAN`，details required/available/shortfall）与 已花+在途+总额 ≤ `max_credits`（402 `CREDIT_CAP_EXCEEDED`，hit.step=plan）；`GET /v1/sessions/{id}` 新增 `estimate`；对外文档升 v1.4。
- 迁移：业务库 `pg40c1d2e3f4 → ph51d2e3f4a5`（`sessions.plan_quote` JSON 列），启动自跑。frontend 保持 `20261013-creditcap-253f1b8d`，`openbox.json` / `backend.env` 未动。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 8b6babe2 backend container`；压缩包 `8fbfacd5…c99e2e8c`（240,895,708 B）。经 `oss://bossip/_deploy-tmp/<tag>/`（`--endpoint oss-cn-shanghai.aliyuncs.com`）签名链接到机上 `releases/<tag>/`，`sha256sum -c` 后 `docker load`，中转对象已删。
- 切换：`/tmp/gaode_deploy_planquote.sh` 后台执行：备份 override 与业务库 `backups/pre-gaode-planquote-20261016T010456.dump` → 镜像内核对（路由不变、`plan_quote` 模块、SKILL 含 `quote_plan`/`plan_confirm`/`screen_text`、迁移文件）→ 租约 0 → `up -d --no-deps backend` 10 秒 healthy → `alembic current = ph51d2e3f4a5`、列存在。
- 验证：`/v1/sessions` 401、`/api/environment` 200。容器内对测试会话 `planquote-check`（未删）登记 10-15 crab-voucher 同款计划（Seedance 2.0 1080p 5 镜 10/8/9/7/8 s + 5 条转写，模型谎报每项 1 积分）：服务端定价 233.35、5 项被纠正；上限 60 时答「可以」被拒 `CREDIT_CAP_EXCEEDED step=plan expected=233.35`，答"修改拆段"放行，上限 300 时放行；`GET /v1/sessions/{id}.estimate.total=233.35`、`balance_sufficient=true`。切换后 5 分钟无 WARNING/ERROR。未做真实出片；余额不足分支只有单测覆盖（高德工作区余额 6356）。
- 待对齐：高德目前每条消息都传 `max_credits=60`，计划级校验会把 5 镜 233 积分的方案在 card 2 前就拦住（`plan_blocked=true`），助手会改报缩减方案；要让"一条片子一个预算"生效，高德需改传整片预算（如 300）。
- 回滚：override 的 backend 行改回 `20261015-subcap-4811a3b6`，旧镜像启动前 `docker compose run --rm --no-deps -T backend alembic downgrade pg40c1d2e3f4`（只删一列），再 `up -d --no-deps backend`。gw2 / AWS 本次未发布（PR 已在 main，随下次 gw2 发布带上，gw2 需同样跑迁移）。

## 高德机：2026-10-15 23:40 `20261015-subcap-4811a3b6`（/v1 上限计入在途镜头、技能抽帧检画面文字）

- 源码 `main@4811a3b6`（PR [#86](https://github.com/arkstudio-ai/OpenBox/pull/86) + [#87](https://github.com/arkstudio-ai/OpenBox/pull/87) 合并）。起因：10-15 高德 `crab-voucher` 会话选了"不配字幕"，Seedance 2.0 仍把镜头 4、5 的台词画进画面（"限时"画成"随时"），card 3 只比对 STT 没看画面即以"纯净无字幕"交付；同日核对 `max_credits` 硬闸 10 天内从未拒绝过提交，且同轮并发提交的镜头互不计入。
- 内容：`billing/credit_cap.py` 的 `spent` = 已结算 + 在途（`video_jobs` 未失败且无结算行的 segment/render 按 `request_data.billing_quote.credits` 计），`reserve()` 按会话加锁包住 guard→写 job 行，会话视图与估算行多出 `settled` / `in_flight`；`video_analyze` 新增 `screen_text`（约 1 fps 抽 6–16 帧问视觉模型有无文字，费用在卡上披露），技能 card 3 必做画面文字检查、有字 🔴 并给"重拍该段"，prompt 无字幕措辞改为完整否定并前置，`extract_frames.sh` 兜底。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 4811a3b6 backend container`（上下文仓库根）；backend image `sha256:c27b5306…`（压缩包 `6ed65986…9370d081`，240,654,049 B）。仅后端变更，frontend 保持 `20261013-creditcap-253f1b8d`。经 `oss://bossip/_deploy-tmp/<tag>/`（须 `--endpoint oss-cn-shanghai.aliyuncs.com`）签名链接到机上 `releases/<tag>/`，`sha256sum -c` 后 `docker load`，中转对象已删。
- 切换：`/tmp/gaode_deploy.sh` 后台执行：备份 override 与业务库 `backups/pre-gaode-subcap-20261015T233914.dump` → 租约 0 → `up -d --no-deps backend` 10 秒 healthy。**无迁移**（`pg40c1d2e3f4` 不变），`openbox.json` / `backend.env` 未动。
- 验证：`/v1/sessions` 401、`/api/environment` 200；镜像内核对 `credit_cap.reserve`、`IN_FLIGHT_JOB_KINDS`、`SCREEN_TEXT_KIND`、SKILL.md 含 `screen_text` 与"画面中不出现任何文字"、`extract_frames.sh` 存在。容器内对测试会话 `subcap-check`（未删）设上限 60：先放行 55.5，再插入一条未结算 55.5 的 segment job 后预估 44.4 被拒 `CREDIT_CAP_EXCEEDED`，视图 `settled=0 / in_flight=55.5 / remaining=4.5`，清理后 `credit_cap=null`。切换后 10 分钟无 WARNING/ERROR。未做真实出片（`screen_text` 的线上视觉调用未实测）。
- 回滚：override 的 backend 行改回 `20261013-creditcap-253f1b8d`，`docker compose up -d --no-deps backend`；无库变更。gw2 / AWS 本次未发布（两个 PR 已在 main，随下次 gw2 发布带上）。

## 高德机：2026-10-13 `20261013-creditcap-253f1b8d`（对标 main，含 `max_credits`）

- 与 gw2 同一对镜像（backend + frontend）。切换前用新镜像加载高德机 `openbox.json` 核对五条视频模型路由不变（Seedance 2.5/2.0→tokenhub、wan3/H3→自有 new-api、Turbo→RunningHub），backend 10 秒 healthy，业务库到 `pg40c1d2e3f4`。
- 验证：测试 Key 发送 `max_credits: "-5"` 得 400 `INVALID_REQUEST`；容器内对测试会话设上限 5 → 预估 4 放行、预估 6 拒绝（`CREDIT_CAP_EXCEEDED`），会话视图出现 `credit_cap.exceeded`，清除后为 `null`。未做真实出片。
- 回滚：override 两行改回 `20261011-gaode-e1840135` / `20261011-gaode-fe-6258a020`，旧镜像启动前 `alembic downgrade pf39b0c1d2e3`。

## 历史阿里云：2026-10-13 07:46 `20261013-secretary-074313a0`（v14 语音秘书、视频流程与安卓 1.0.34）

- 基于 `main@074313a0` 构建，前后端均切换为该标签；trajectory-worker 的代码未变化，保留 `20261012-trajlite-m3b-72ea6099`。AWS 本次未发布。
- 包含 v14 秘书指引、语义工具与任务模型/项目/会话选择、口播技能卡接管、素材理解、RunningHub 图片来源、长通话和超时恢复；安卓补齐问题卡素材选择/上传/预览/草稿/提交，版本升为正式签名 `1.0.34 (45)`。
- 配置：语音默认设为 Audio 3.1 / longanqian_v3.1；RunningHub 图片模型由服务端统一选用 Seedream V5 Pro，复用已有 provider；仅 `wan3.0-video` 改为原生 DashScope，复用线上语音的阿里云密钥。其他视频模型及计费配置保持现有值；没有迁移未完成的视频任务。
- 切换前租约、进行中视频、活跃通话均为 0；配置与两库备份在 `backups/20261013-secretary-074313a0/activation-20261012T234529Z/`。业务库 `pf39b0c1d2e3` / trace `t0007_turn_alerts`，无新迁移。按 backend → healthy → frontend → healthy 切换，其余容器 ID 保持不变。
- 发布核验：公网首页 build-id 匹配，首页 / environment / Logto 配置均 200，六服务 healthy、重启 0。单实例切换的采样记录中出现短暂 502，随后恢复。按用户要求**没有运行测试、模拟器或业务场景复测**，也没有调用模型生成样片；安卓新素材交互未真机验收。
- 安卓 7z（约 26.7 MiB）与自 1.0.33 以来的更新简介已发送到指定飞书产品交流群。包和签名详见 [移动端发布记录](MOBILE_RELEASE_1_0_34_20261013.md)，证据 [JSON](evidence/secretary-release-20261013.json)。
- 回滚：恢复上述备份中的 `openbox.json` 到 `config/openbox.json`、`docker-compose.override.yml` 到部署根目录，再按 backend → healthy → frontend → healthy 执行 `docker compose up -d --no-deps <service>`。无数据库回滚需求；不得重建或删除 postgres / redis / qdrant 数据。

## 高德机：2026-10-11 `20261011-gaode-e1840135`（合作方资费与阶梯计费、/v1 四个账户接口）

- 代码 `feat/harness-api-v1`：`billing/partner.py` 合作方资费（默认 `partner_tariff.default.json` = 高德价表；`partner_tariffs` 表按工作区覆盖）；`/v1` 会话（带 `api_key_id`）的 LLM 计量、视频报价/结算、合成报价/结算全部改走资费（档位默认分辨率基价 × 倍率，文本按档位每百万 token，合成按秒整分钟取整），成本仍取平台价目表。运行时按第一阶梯扣费，`month_summary` 按阶梯重算，`settle_rebate` 月末一次性以 `rebate` 流水返还差额。
- 新接口：`GET /v1/models`、`/v1/me`、`/v1/usage`、`/v1/usage/summary`；管理端 `/api/admin/partners`（列表、资费 get/put/delete 带 revision 校验、月用量、返利结算，均记审计）。迁移 `pf39b0c1d2e3`（partner_tariffs / partner_rebates）。
- 验证：高德机 backend 10 秒 healthy，`alembic current` = pf39；用测试 Key 调四个接口均 200，`/v1/models` 五档与倍率同价目表，`/v1/me` 余额与限额正确，`/v1/usage` 能按 task_id 关联；无告警。单测：合作方 8 项 + 相关 200 项 + 视频/合成/autopilot 78 项通过。
- 未做：返利结算目前由管理员手动调用（无定时任务）；历史（资费上线前）事件不带资费快照，汇总里按原价计入 `total_credits`，不参与阶梯重算。
- 回滚：override 改回 `20261011-gaode-6258a020`，旧镜像不认识 pf39：启动前 `alembic stamp --purge e7c9a1b3d5f0 pd17c8d9e0f1`（即 pe28 的两个父）后再起，两张新表保留。

## 高德机：2026-10-11 `20261011-gaode-6258a020`（快速档、对标 gw2 定价控制页）

- 代码 `6258a020` = `feat/harness-api-v1`（含 10-10 的 main 合并）再合入 `origin/main 3dc9b643`（PR #67 定价控制页、剪辑按秒）+ `/v1` 新增 `quality=fast`、分辨率倍率口径。后端镜像 `openbox-backend:20261011-gaode-6258a020`、前端 `openbox-frontend-v2:20261011-gaode-fe-6258a020`。
- 迁移坑：分支此前的合并修订用了 `pd17c8d9e0f1`，与 main 新增的 `pricing_rules` 修订同 id；已改为 `pe28a9b0c1d2`（两头 `e7c9a1b3d5f0` + `pd17c8d9e0f1`）。高德库原本 stamp 在旧 id 上，切换时先 `alembic stamp --purge e7c9a1b3d5f0 pc06b7c8d9e0` 再启动（启动自跑 `upgrade head`），`pricing_rules` 表已建，当前 `pe28a9b0c1d2 (mergepoint)`。备份 `backups/pre-gaode-fast-*.dump`、`backups/override.*`。
- 验证：backend 10 秒 healthy；`/v1/sessions` 401、`/api/admin/pricing` 401、`/api/environment` 200；容器内 `catalogue()` 版本 `2026-10-10.2`（含 cost 字段、Seedance 改价、剪辑按秒）；五档 `resolve_quality` 正确；公网域名三项 200。配置未改（五档与 provider 10-10 已对齐）。
- 回滚：override 两行改回 `20261010-gaode-ae892425` / `20261010-gaode-fe-0d908bc2`；旧镜像不认识 `pricing_rules` 修订，启动前先 `docker compose run --rm --no-deps -T backend alembic stamp --purge e7c9a1b3d5f0 pc06b7c8d9e0`，`pricing_rules` 表保留不动，再 `docker compose up -d --no-deps backend frontend`。

## 高德机：2026-10-10 20:15 `20261010-gaode-ae892425`（合入 main、对齐 gw2 五档）

- 代码 `ae892425` = `feat/harness-api-v1` 合入 `origin/main b586185f`（语音、记忆、Seedance 2.5、管理计费）+ `/v1` 新增 `quality=ultra` 与可选 `resolution`；alembic 新增合并修订 `pd17c8d9e0f1`（两头 `e7c9a1b3d5f0` + `pc06b7c8d9e0`），高德库从 `e7c9a1b3d5f0` 一次升到合并点。后端镜像 `openbox-backend:20261010-gaode-ae892425`、前端 `openbox-frontend-v2:20261010-gaode-fe-0d908bc2`（nginx 模板仍含 `/v1/` 代理）。
- 构建：本机 `docker buildx --platform linux/amd64 --load`，后端上下文为 `git archive HEAD backend container` 的仓库根（只打 backend 会在 `COPY container/dev-browser` 失败）；经 `oss://bossip/_deploy-tmp/<tag>/` 签名链接中转，机上 `sha256sum -c` 后 `docker load`，中转对象已删。
- 配置：`config/openbox.json` 照 gw2 换成 8 条视频模型与五档（ultra=Seedance 2.5 / high=Seedance 2.0 / medium=Wan 3.0 / low=MiniMax H3 / fast=H3-Max-Turbo），`provider` 加 `tokenspace`（tokenhub 直连）与 `runninghub`；`backend.env` 追加 `TOKENSPACE_API_KEY`、`RUNNINGHUB_API_KEY`。此前 high 档指向的 `video-sd-1080p-pro` 上游 09-29 起已失效。备份 `config/openbox.json.pre-gaode-align-*`、`config/backend.env.pre-gaode-align-*`、`backups/pre-gaode-align-*.dump`。
- 发布：`/tmp/gaode_deploy.sh` 在机上后台执行（云助手单条 600 秒上限）；租约 0 时切换，backend 15 秒 healthy，frontend healthy；`/v1/sessions` 401、`/api/environment` 200、`gaode-console.html` 200（公网同）。容器内 `resolve_quality`：ultra→2.5@1080p、high→2.0@1080p、medium→wan3@1080p、low→H3@768p；路由 2.5/2.0→tokenhub、wan3/H3→自有 new-api、Turbo→RunningHub。用测试 Key 建了 5 条 `align-check*` 会话验证档位落库（未删）。tokenhub/RunningHub 从该机可达。
- 未做：`/v1/models`、`/v1/me`、`/v1/usage*`（对外文档 v1.2 已写，后端未实现）；真实出片未测（会产生费用）；全量单测在本机后台跑，定向 225 项通过。
- 回滚：override 两行改回 `20260922-gaode-d92cd11` / `20260923-gaode-f233fb0`，`alembic downgrade e7c9a1b3d5f0` 后 `docker compose up -d --no-deps backend frontend`，配置与 env 用上述备份还原。

## 当前 AWS（dev，ai.ueejavelin.org）：2026-10-12 19:40 backend/worker `20261012-trajlite-m3b-72ea6099` / frontend `20261012-trajlite-m3-7511158c`（从 9 月 15 日追平到 gw2）

- 起点 `20260915-main-73a311b`（业务 `c7e9b1d3f5a7`，四容器，无 trace 库 / worker），用与 gw2 完全相同的两个镜像（压缩包经 `oss://bossip/_deploy-tmp/aws-20261012/` 公网签名链接到 EC2 `i-0eaae88c8b67d9bb5`，`sha256sum -c` 后 `docker load`，中转对象已删）。`deploy/gw2`（overlay 与脚本）同样经 OSS 解到 `/opt/openbox/deploy/gw2/`。
- 一次性改动（脚本 `releases/aws-20261012/deploy_aws_v1.sh`，备份 `backups/aws-20261012/activation-20261012T113931Z/`，含配置、compose、override、`.env` 与业务库 dump 64 表）：`.env` 加 `OPENBOX_TRACE_DB_PASSWORD`（随机）与 `COMPOSE_FILE=docker-compose.yml:deploy/gw2/docker-compose.trajectory.yml:docker-compose.override.yml`；`config/backend.env` 加 `INTERNAL_API_TOKEN`（随机）、`TRAJECTORY_RECORDING_ENABLED=true`、`TRAJECTORY_ADMIN_ENABLED=true`、两个 `*_USER_IDS` 留空、`PUBLIC_BASE_URL=https://ai.ueejavelin.org`；override 重写为三行镜像钉住，**worker 用 `TRAJECTORY_BLOB_PROVIDER=local` 落到卷 `trajectory-blobs`**（dev 没有自己的 OSS 桶）；`scripts/create-trace-db.sh` 建 `openbox_trace` 库/角色（`pg_stat_statements` 需 postgres 带 overlay 重建后再跑，未做）。`openbox.json` 未动：没有 `model_tiers`（Composer 显示完整模型列表）、没有 `memory`/`voice` 段（长期记忆与语音关闭）、video 模型表仍是 9 月的 `ark` 通道版本。
- 切换：租约 0 → worker 21 s healthy（trace 库从空跑到 `t0007_turn_alerts`）→ backend 24 s healthy（业务 53 条迁移 `c7e9b1d3f5a7 → pf39b0c1d2e3`，users/sessions/messages 10/48/2083 前后一致）→ frontend 15 s。11:39:37–11:40:34 UTC。
- 验证（本机回环 `127.0.0.1:18081`）：`/`、`/api/environment`、`/app/admin/trajectories` 200，`/api/admin/trajectories/users|lite/labels` 匿名 401，worker `/health` writer/db/spool/blob_store 全 true，`index.html` app-build 为新 tag；切换后 backend / worker 无 ERROR/Traceback。公网 `https://ai.ueejavelin.org` 由本机 caddy 加了基础认证，未登录一律 401，公网探测需带凭据。内存：切换后可用 2.1 GB。
- 已知差异：WUYING 隧道 `openbox-wuying-tunnel` 在 EC2 上是 inactive（发布前就如此），backend 启动日志有 `WUYING sandbox unreachable`；没有 qdrant-memory 容器。简明模式三页可用，但 dev 库此前无录制，轮汇总从本次发布后开始积累，无需回填。
- 回滚：恢复 `backups/aws-20261012/activation-*/` 的 `.env`、`docker-compose.override.yml`、`config/backend.env`，`docker compose up -d --no-deps backend frontend`，`docker compose rm -sf trajectory-worker`；业务库 53 条迁移不可逆，只能用同目录 `business.dump` 恢复（会丢发布后的写入）。

## 历史阿里云：2026-10-12 18:23 backend/worker `20261012-trajlite-m3b-72ea6099` / frontend `20261012-trajlite-m3-7511158c`（简明模式 M3：积分、失败告警、结论口径）

- 源码：M3 为 PR [#79](https://github.com/arkstudio-ai/OpenBox/pull/79)（后端）与 [#78](https://github.com/arkstudio-ai/OpenBox/pull/78)（前端），合并后 `main@7511158c`；随后热修 [#80](https://github.com/arkstudio-ai/OpenBox/pull/80)（声明 `turn_alerts_sent` 计数器、无工具名的旧记录文案）`main@72ea6099` 只换了 backend/worker。设计 [SESSION_TRAJECTORY_LITE_PLAN.md](SESSION_TRAJECTORY_LITE_PLAN.md) §14。
- 内容：业务侧内部回调 `POST /api/internal/trajectory/usage`（按会话/用户时间窗汇总 `usage_events.status=charged` 的 `credits`）与 `POST /api/internal/trajectory/alerts`（失败轮给每个活跃超管各写一条 `system` 消息，`kind=trajectory_turn_failed`，链接类型 `admin_trajectory_turn`）；worker 三个读接口附加 `credits`，投影每 30 s 投递待告警的失败轮；前端三页显示积分（无收费行显示「未计费」），失败/有失败步骤的轮结论优先用 AI 最后回复的说明，消息中心点告警直达轮详情。
- 迁移：trace `t0006_turn_summaries → t0007_turn_alerts`（`trajectory_turn_summaries.alerted_at` + 部分索引；升级时把当时 27 条 `failed` 行盖章，不补发历史）。业务库无迁移（`pf39b0c1d2e3`）。`openbox.json` / `backend.env` 未动。
- 构建与中转：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive`（7511158c 两镜像；72ea6099 仅 backend），经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点到 gw2，`sha256sum -c` 后 `docker load`，中转对象已删。
- 切换：`releases/20261012-trajlite-m3-7511158c/deploy_gw2_v15.sh`（两库 dump → 租约守门 → worker 9 s（跑 t0007）→ backend 21 s → frontend 15 s）10:07:56–10:08:48 UTC；`releases/20261012-trajlite-m3b-72ea6099/deploy_gw2_v16.sh`（只换 worker+backend）10:22–10:23 UTC。容器内核对：审计 lite action、告警链接类型与模板、内部路由含 usage/alerts、worker 客户端含 `turn_usage/turn_alerts`、计数器已声明、`tool` 兜底文案。
- 线上验证（超管登录）：轮列表积分列（例如某轮 1.197643、无收费"未计费"）、轮详情积分 1.458366、定时任务轮结论改为 AI 说明"每日抖音热点轮询异常提醒 … 登录态已失效…"；把一条历史失败轮的 `alerted_at` 清空后，worker 一个周期内给 5 位超管各写了一条「有一轮对话失败 · e · 制作视频请求」，消息中心点开直达该轮。首次投递曾报 `unknown counter turn_alerts_sent`（已由 #80 修复）。
- 回滚：前端恢复 `backups/20261012-trajlite-m3-7511158c/activation-*/docker-compose.override.yml`；worker/backend 回到 `20261012-trajlite2-d8d02ed1` 时旧 worker 不认识 t0007，启动前 `alembic -c alembic_trajectory.ini downgrade t0006_turn_summaries`（只删 `alerted_at` 与索引）。AWS 未发布。

## 历史阿里云：2026-10-12 17:44 `20261012-trajlite2-d8d02ed1`（后端+worker）/ frontend `20261012-trajlite3-2a327160`（简明模式线上联调修正）

- 线上用真实记录联调简明模式后两轮修正：PR [#74](https://github.com/arkstudio-ai/OpenBox/pull/74)（后端）、[#75](https://github.com/arkstudio-ai/OpenBox/pull/75)、[#76](https://github.com/arkstudio-ai/OpenBox/pull/76)（前端）。设计文档 §11 已记录根因。
- **后端 `main@d8d02ed1`**：工具记录的 `title` 是结果标题（"exit code: 0"、"Found 27 files"），轮汇总与步骤标签改按 `data.tool` 计数/命名并下发 `tool_id`；每次工具调用留下的策略自动放行权限记录（0 ms）从步骤流隐藏；定时任务把主 Agent 自身记成 `agent` 记录，不再算子任务；私有会话被 audience 过滤后用户列表按可见活动重排。**无迁移**（trace 仍 t0006，业务 `pf39b0c1d2e3`）。切换脚本 `releases/20261012-trajlite2-d8d02ed1/deploy_gw2_v13.sh`（v11 加前端切换）：09:37–09:38 UTC worker/backend/frontend 依次 healthy，末尾重跑回填 17 秒（1,249 轮重算，0 失败）。
- **前端 `main@2a327160`**（在 d8d02ed1 之上再加 #76）：工具卡/芯片按 `tool_id` 命名、以结果标题作一行摘要；纯工具调用的 AI 回复不成卡；默认只展开用户输入、最后一条回复和失败步骤（此前全开触发 worker 读限流 429）；步骤读取 429 退避重试；步骤与头部时间用本地时钟格式；列表预览去 Markdown 符号。`releases/20261012-trajlite3-2a327160/deploy_gw2_v14.sh`（只换前端）09:44 UTC 15 s healthy。
- 验证（线上登录后）：用户列表 13 人按最近活动排序正确；某用户对话轮按会话分组、异常筛选生效、工具标签为中文动作名；定时任务轮详情从 129 步降到 54 步，结论句"已完成，但处理文件失败了 3 次"，工具卡显示动作名与结果标题，「技术详情」/「原始记录」跳专业模式。公网 app-build 为新 tag，`/api/admin/trajectories/users` 匿名 401，六服务 healthy。
- 回滚：前端恢复 `backups/20261012-trajlite3-2a327160/activation-*/docker-compose.override.yml` 后 `up -d --no-deps frontend`；后端/worker 恢复 `backups/20261012-trajlite2-d8d02ed1/activation-*/` 的 override 后依次 `up -d --no-deps trajectory-worker / backend`（回到 `20261012-trajlite-36d67be4`，同 t0006，无需动库）。AWS 未发布。

## 历史阿里云：2026-10-12 17:14 frontend `20261012-trajlite-fe-e884228b`（轨迹监控简明模式前端 M2）

- 源码 `main@e884228b`（PR [#71](https://github.com/arkstudio-ai/OpenBox/pull/71) 合并，含 441a5d12 的 vite 开发代理 SSO 回调改写，仅开发态生效）。只换 **frontend**；backend / trajectory-worker 保持 `20261012-trajlite-36d67be4`。方案 [SESSION_TRAJECTORY_LITE_PLAN.md](SESSION_TRAJECTORY_LITE_PLAN.md) §7、§12。
- 内容：`/app/admin/trajectories` 改为简明模式用户列表；原专业会话列表移到 `/app/admin/trajectories/sessions`（会话详情路径不变，旧列表书签带专业筛选键时自动跳转）；`/users/:userId` 某用户的对话轮；`/users/:userId/turns/:sessionId/:turnId` 轮详情步骤流；两个列表页右上角「简明 / 专业」切换；工具动作名取自 `GET /api/admin/trajectories/lite/labels`。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive e884228b`（`VITE_BUILD_ID`=tag，`NGINX_IMAGE=nginx:1.31.5-alpine`，39 s），本地核对 `index.html` app-build、资源含模式切换标记、nginx 模板含 `/api/admin/trajectories/` 代理。frontend image `sha256:30a2f4b6…063b1f23`（压缩包 `a2fcb659…b736471`，29,667,448 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，中转对象已删。
- 切换脚本 `releases/20261012-trajlite-fe-e884228b/deploy_gw2_v12.sh`（只换前端：备份 override → `up -d --no-deps frontend` → 探测）：09:14:12–09:14:36 UTC，15 s healthy。无库变更、无配置变更。
- 验证：本机与公网 `index.html` app-build 为新 tag；`/app/admin/trajectories` 与 `/app/admin/trajectories/sessions` 200、`/api/admin/trajectories/users` 匿名 401；nginx `-t` 通过且含轨迹代理块；六服务 healthy。线上登录后的三页验收见本条后续补记。
- 回滚：恢复 `backups/20261012-trajlite-fe-e884228b/activation-20261012T0914*Z/docker-compose.override.yml`（frontend 回 `20261012-pricing-t1-90c9a5be`），`docker compose up -d --no-deps frontend`。AWS 未发布。

## 历史阿里云：2026-10-12 17:08 `20261012-trajlite-36d67be4`（轨迹监控简明模式后端 M1：轮汇总、用户/轮读接口、字典）

- 源码 `main@36d67be4`（PR [#70](https://github.com/arkstudio-ai/OpenBox/pull/70) 合并）。方案与实现记录 [SESSION_TRAJECTORY_LITE_PLAN.md](SESSION_TRAJECTORY_LITE_PLAN.md) §6、§11。只换 **backend 与 trajectory-worker**（同一镜像）；**frontend 保持 `20261012-pricing-t1-90c9a5be`**，简明模式前端在 PR [#71](https://github.com/arkstudio-ai/OpenBox/pull/71) 另发。
- 内容：trace 库迁移 `t0005_recorded_audiences → t0006_turn_summaries`（`trajectory_records.turn_id` 列与索引、新表 `trajectory_turn_summaries`）；投影每批后重算触及轮；worker 新增 `GET /api/admin/trajectories/users`、`/users/{user_id}/turns`、`/sessions/{session_id}/turns/{turn_id}`、`/lite/labels`，records 接口新增可选 `turn_id`；工具动作字典 `trajectory/lite_labels.json`（48 条精确 + 14 条前缀，注册表 89 个工具全部命中）；业务侧 `api/internal.py` 审计允许列表加 `lite_users / lite_turns / lite_turn`。业务库**无迁移**（保持 `pf39b0c1d2e3`），`openbox.json` / `backend.env` 未动（sha `5525a1be…` / `5dff3a35…`）。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 36d67be4`（backend 上下文仓库根），命中当日缓存 20 s；本地核对镜像内 lite/turns/字典/迁移文件与 `alembic heads = t0006`。backend image `sha256:26a25365…9ef92406c`（压缩包 `4ad0c014…7f0031b`，234,729,960 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，中转对象已删。
- 切换脚本 `releases/20261012-trajlite-36d67be4/deploy_gw2_v11.sh`（v10 去掉前端切换，加 trace 迁移核对、容器内字典/审计核对、worker 路由核对与末尾一次性回填）：备份配置与两库 dump（业务 120 表、轨迹 36 表，`backups/20261012-trajlite-36d67be4/activation-20261012T0903*Z/`）→ 租约守门（0 租约、0 进行中视频、0 活跃通话）→ worker 9 s healthy（启动自跑 t0006）→ backend 21 s healthy。09:04:23–09:04:56 UTC 完成切换。
- **回填**：`python -m trajectory.ops.turns_backfill` 在切换后随脚本执行，09:05:01–09:08:28 UTC：177 条轨迹、102,859 行记录补上 `turn_id`、写入 1,248 条轮汇总、0 失败；剩余 498 行无轮（系统状态/基线等，预期）。轮状态分布：completed 855、completed_with_errors 223、cancelled 80、waiting 63、failed 27；23 个用户有轮。
- 验证：容器内审计允许列表含三个 lite action、字典 version 1、未命名工具 0、宽限 30 分钟；worker 管理路由 18 条含四条 lite 路由；公网 `/api/environment` 200，`/api/admin/trajectories/users|lite/labels|sessions` 匿名 401；backend / worker 重启 0。切换后 worker 两条 `Trajectory checkpoint failed error_type=ReadTooLarge` WARNING 与 10-10 发布时相同，属既有问题。
- 回滚：恢复备份目录的 `docker-compose.override.yml`（backend 两行回 `20261012-pricing-t1-90c9a5be`），依次 `docker compose up -d --no-deps trajectory-worker / backend`；旧 worker 不认识 t0006，启动前 `alembic -c alembic_trajectory.ini downgrade t0005_recorded_audiences`（删列与表，可由回填重建）。前端未动。AWS 未发布。

## 历史阿里云：2026-10-12 13:25 `20261012-pricing-t1-90c9a5be`（用户售价切到合作与定价方案 标准阶梯 T1）

- 源码 `main@90c9a5be`（PR [#68](https://github.com/arkstudio-ai/OpenBox/pull/68) 合并；分支先合入了 10-11 的 main：/v1 开放接口、合作方资费、RunningHub 图片模型）。同一镜像也带上了 91897a2d 之后 main 上队友的提交（`7c504a6e`/`12a5e507` 语音默认 Audio 3.1 与前台措辞、`a54fe6c0` 助理按项目/会话路由、`5d276da3` RunningHub 图片模型落账）。三服务统一到本 tag。
- 价目：`rates.json` `2026-10-12.1`。文本三档 = 成本 × 1.7：gemini-3.8-flash 10.2 / 51 / 1.19（独立 CNY 条目，不再借 3.7 优惠价别名；3.7 同价）、qwen3.8-max 20.4 / 61.2 / 2.55、qwen3.8-flash 1.4 / 4.6 / 0.17。视频每秒：Seedance 2.5 1080p 8.30、Seedance 2.0 1080p 5.55、Wan 3.0 720p 1.40 / 1080p 2.70、MiniMax-H3 768p 0.25（降）为表列值，其余分辨率按同档售价÷成本倍率推导（见 [CREDIT_BILLING.md](CREDIT_BILLING.md) 10-10 条）。T2/T3 月累计阶梯与源码客户价未实现，全部用户按 T1。合作方 `/v1` 资费不受影响（成本仍取平台价目表）。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `origin/main` 干净归档（backend 上下文仓库根，frontend `VITE_BUILD_ID`=tag、`NGINX_IMAGE=nginx:1.31.5-alpine`），本地核对镜像内 rates 版本与两条价、前端 app-build、nginx `/v1` 模板、`nginx -t`。backend image `sha256:c3bdfca4…5087ff83`（压缩包 `dc0efcb9…6daef8ec`，234,687,030 B）；frontend image `sha256:0c96cc28…fb0a0630`（压缩包 `6e697d60…3828701c`，29,648,079 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，中转对象已删。
- 切换脚本 `releases/20261012-pricing-t1-90c9a5be/deploy_gw2_v10.sh`：备份配置与两库 dump（业务 120 表、轨迹 36 表，`backups/20261012-pricing-t1-90c9a5be/activation-20261012T0524*Z/`）→ 租约守门（0 租约、0 进行中视频、0 活跃通话）→ worker 9 s → backend 21 s → frontend 15 s healthy。05:24:40–05:25:39 UTC 完成。**无迁移**（业务库保持 `pf39b0c1d2e3`），`openbox.json` / `backend.env` 未动，`pricing_rules` 无覆盖行。
- 验证：容器内 `catalogue()` `2026-10-12.1`、别名表已无 gemini-3.8；gemini 1M 输入+1M 输出+1M 缓存 售 52.19 / 成本 30.7，qwen max 63.75 / 37.5，qwen flash 4.77 / 2.8；Seedance 2.5 1080p 10 s 售 83 / 成本 37.42，2.0 55.5 / 24.79，Wan 720p 14 / 6，1080p 27 / 12，H3 768p 2.5 / 0.9，Turbo 768p 7.7 / 3.4，Seedance Fast 720p 18 / 7.99；剪辑与图片未变；默认合作方资费 `2026-10-11.1` 仍加载；管理定价 6 路由、/v1 19 路由。公网首页 200、app-build 为新 tag、`/api/environment` 200、`/api/admin/pricing` `/api/admin/partners` `/v1/models` 匿名 401。三服务重启 0。合并前：读价目的 10 个套件 243 条 + 合作方/v1 53 条全绿；全量单测 6,343 passed / 19 failed，失败均与改价无关（见 PR 评论）。
- 回滚：恢复备份目录的 `docker-compose.override.yml`（`20261011-harness-91897a2d`），依次 `docker compose up -d --no-deps trajectory-worker / backend / frontend`；无库变更。价目回退也可不换镜像：在超管「模型定价」页逐条改回，或挂 `BILLING_RATES_FILE` 指向旧版 rates.json。AWS 未发布。

## 历史阿里云：2026-10-11 15:22 `20261011-harness-91897a2d`（/v1 开放接口、合作方资费与阶梯计费、API Key）

- 源码 `main@91897a2d`（PR [#58](https://github.com/arkstudio-ai/OpenBox/pull/58) 合并）：高德 `/v1` 开放接口（API Key 鉴权、会话/消息/确认卡/文件、`quality` 五档 + `resolution`、402 预检与限流）、`billing/partner.py` 合作方资费与阶梯计费（仅 `api_key_id` 会话生效，主线用户不受影响）、`/v1/models|me|usage|usage/summary`、`/api/admin/partners`、tiktoken 词表烤入镜像（`TIKTOKEN_CACHE_DIR=/opt/tiktoken`）与本地缓存守卫。对外文档统一为 bossip：`docs/external/bossip-Video-API-Gaode-v1.2.md` 与三份 `bossip-Gaode-*`。
- 迁移：业务库 `pd17c8d9e0f1 → e7c9a1b3d5f0（api_keys、sessions.quality/metadata/api_key_id）→ pe28a9b0c1d2（合并点）→ pf39b0c1d2e3（partner_tariffs、partner_rebates）`；轨迹库未动。切换前两库 dump 在 `backups/20261011-harness-91897a2d/activation-*/`。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive origin/main`（backend 上下文仓库根 + container；frontend `VITE_BUILD_ID` 为 tag），经 `oss://bossip/_deploy-tmp/<tag>/` 签名链接到 gw2 `releases/<tag>/`，`sha256sum -c` 后 `docker load`，中转对象已删。脚本 `releases/20261011-harness-91897a2d/deploy_gw2_v9.sh`（v8 加 api_keys/partner 表与 /v1 路由核对）。
- 验证：租约 0 时切换，worker 9 秒、backend 21 秒、frontend 15 秒 healthy；容器内 `catalogue()` 仍 `2026-10-10.2`，gemini 1M 输入售 5.084 / 成本 6、wan3 720p 10 s 售 6（平台价未变）；默认合作方资费 `2026-10-11.1` 五档；`/v1` 路由齐全，前端 nginx 含 `/v1/` 代理；公网 `/api/environment` 200、`/v1/sessions` 与 `/v1/models` 匿名 401、`/api/admin/partners` 匿名 401。
- 回滚：恢复 `backups/.../docker-compose.override.yml`，旧镜像不认识新修订，启动前 `alembic stamp --purge pd17c8d9e0f1`（新表保留），再依次 `up -d --no-deps trajectory-worker / backend / frontend`。

## 历史阿里云：2026-10-10 20:27 `20261010-pricing-3dc9b643`（管理员定价控制页、成本口径、剪辑按秒定价）

- 源码 `main@3dc9b643`（PR [#67](https://github.com/arkstudio-ai/OpenBox/pull/67)）。方案 [ADMIN_PRICING_PLAN.md](ADMIN_PRICING_PLAN.md)，计费说明见 [CREDIT_BILLING.md](CREDIT_BILLING.md) 10-10 两条。后端、前端、trajectory-worker 三个服务统一到本 tag（worker 从 `20261009-assistant-media-cb9b3fb3` 跟上）。
- 内容：`rates.json` 每条价目加 `cost` 块（gemini 按 RovinAI、Seedance 按 TokenHub、H3 按秘塔、Turbo 按 RunningHub、Wan 按百炼、IMS/语音按刊例）；新表 `pricing_rules` 承载管理员覆盖，`catalogue()` 叠加后输出形状不变；`usage_events.cost_credits` 记成本；超管新板块 `/app/admin/pricing`（成本 / 售价 / 毛利 / 30 天用量，改价即时生效、审计、历史、撤销、停用）；API `/api/admin/pricing`。
- **价格变动**：Seedance 2.0 720p / 1080p 0.95 / 2.25 → 1.00 / 2.48；Seedance 2.0 Fast 0.23 / 0.48 → 0.36 / 0.80（此前低于 TokenHub 成本）；视频剪辑五档从 IMS 刊例每分钟（零毛利）改为每秒 = 刊例 ÷ 60 × 1.5，按整分钟向上取整（480p/720p/1080p/2K/4K = 0.000375 / 0.00075 / 0.0015 / 0.003 / 0.006 每秒）。其余售价不变。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `origin/main` 干净归档构建（backend 上下文仓库根；frontend `VITE_BUILD_ID=tag`、`NGINX_IMAGE=nginx:1.31.5-alpine`），本地核对镜像内 rates 版本 `2026-10-10.2`、新模块与迁移文件、前端 app-build 与定价页资源、`nginx -t`。backend image `sha256:55576024…1c946c57f`（压缩包 `eea64242…ee3a64b`，187,308,884 B）；frontend image `sha256:60edc73f…c27c24aea`（压缩包 `cb8a3687…c97b0130`，29,645,326 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，image ID 与本机一致；中转对象已删。
- 切换脚本 `releases/20261010-pricing-3dc9b643/deploy_gw2_v8.sh`：备份配置与两库 dump（业务 116 表、轨迹 36 表，`backups/20261010-pricing-3dc9b643/activation-20261010T122500Z/`）→ 租约守门（0 活跃租约、0 进行中视频任务、0 活跃通话）→ worker（15 s healthy）→ backend（21 s healthy，启动时迁移 `pc06b7c8d9e0 → pd17c8d9e0f1`：建 `pricing_rules`、`usage_events` 加 `cost_credits` 与索引）→ frontend（15 s healthy）。12:25:58–12:27:02 UTC 完成；`openbox.json` / `backend.env` 未动（sha `5525a1be…` / `5dff3a35…`），轨迹库不变。
- 验证：容器内 `catalogue()` 版本 `2026-10-10.2`，gemini 1M 输入 售 5.084 / 成本 6（rovinai），H3 768p 10 s 售 5 / 成本 0.9，Seedance Fast 720p 10 s 售 8 / 成本 7.99，2.0 1080p 10 s 售 24.8 / 成本 24.79，Wan 720p 10 s 售 6 / 成本 6，剪辑 720p 61 s 售 0.09 / 成本 0.06（按 120 s 计），六条管理路由已注册。公网首页 200、`index.html` app-build 为新 tag、`/api/environment` 200、匿名 `/api/admin/pricing` 401。三服务重启计数 0，backend 切换后无 ERROR/Traceback。合并前：后端定向 163 条 + Postgres 集成 7 条全绿，前端 1,523 条全绿，本地浏览器实测改价 / 试算 / 撤销闭环。
- 观察：worker 切换后出现 `Trajectory checkpoint failed error_type=ReadTooLarge` WARNING（3 条），属轨迹投影读大对象，与本次改动无关，未处理。
- 回滚：恢复备份目录的 `docker-compose.override.yml`，依次 `docker compose up -d --no-deps trajectory-worker` / `backend` / `frontend`。旧镜像不认识 `pd17c8d9e0f1`：仅当业务库仍在该修订时，在维护窗口用本版本镜像执行 `alembic stamp pc06b7c8d9e0`，保留新表和新列（可空，老代码不读）；不要恢复数据库备份。无覆盖行时扣费与此前逐条相等（Seedance 两条与剪辑涨价除外）。AWS 未发布。

## 历史阿里云：2026-10-10 13:54（Audio 3.1 专家与 Omni 普通切换）

- 代码 `4fda2558`，包含 Audio 3.1 适配 `bca9bceb`。后端镜像 `openbox-backend:20261010-voice-model-4fda2558`、前端镜像 `openbox-frontend-v2:20261010-voice-model-4fda2558`；均由本地干净 Git 归档构建为 linux/amd64，私有 OSS 上传并核验镜像、源码和页面哈希后部署。
- 默认模型为 Audio 3.1（“专家”），默认音色“龙安浅”；Omni 显示“普通”，默认“甜甜”。网页及 Flutter 设置均支持切换，两种模型分别提供 13 / 15 个音色，按账号记住各自选择，试听随模型切换；模型、音色和计费在新通话接通时确定，当前通话不受设置切换影响。Flutter 新设置入口需包含本提交的安装包；现有 App 的新通话直接使用服务端默认模型。
- 线上仅修改 `voice.model` 和 `voice.voice`；JEV、上下文交办、长记忆及其他配置继续保留。运行中服务确认 Audio 默认值及两个音色目录正确，公开试听文件与构建源文件哈希一致。
- 业务库迁移 `pbf5a6b7c8d9 → pc06b7c8d9e0`：`voice_calls.voice` 扩展为 `VARCHAR(255)`；轨迹库仍为 `t0005_recorded_audiences`。切换前完整备份业务库和轨迹库，并核验恢复目录及 SHA-256：`/opt/openbox/backups/20261010-voice-model-4fda2558/activation-20261010T054937Z`。切换前活跃通话、任务租约和视频任务均为 0。
- 按要求未跑全量测试：后端定向 52 项、网页组件 5 项、Flutter 6 项、浏览器桌面及手机宽度 2 项通过；TypeScript、相关 ESLint、Flutter 静态分析和中英文文案检查通过。生产密钥调用 Audio / Omni 的真实开场与自然确认提问共 4/4 通过，均返回音频且无工具调用或模型错误。
- 发布后 backend / frontend 均 healthy、0 重启，其他容器未重建。至 13:54 的检查窗口中 ERROR、Traceback、JEV 路由、交办整理和卡片监听错误均为 0；公网首页、环境接口、两种模型默认试听均为 200。前端首页 SHA-256：`df125726ba60c3776219685d64289d623155aae2ba067cb3e2ae2c3cdad83e1e`。
- 回退到此前镜像时，旧镜像不包含新迁移修订：仅当业务库仍处于 `pc06b7c8d9e0` 时，在维护窗口用本版本镜像执行 `alembic stamp pbf5a6b7c8d9`，保留已经扩展的字段，再恢复该备份的 `openbox.json` 与 `docker-compose.override.yml` 并重建 backend / frontend。无需缩短字段或恢复数据库备份；若后续已有其他迁移，须重新评估，不能直接重置修订号。

## 历史阿里云：2026-10-10 12:53（语音自然提问与上下文交办）

- 代码修复 `845abf6b`、`cc1ff813`，已合并主分支的视频交付修复。后端镜像 `openbox-backend:20261010-voice-natural-cc1ff813`；前端镜像 `openbox-frontend-v2:20261010-voice-natural-28f9bd4d`。两者均由本机干净 Git 归档构建为 linux/amd64，经私有 OSS 中转，服务器核对镜像、源码及页面哈希后加载。
- 原因：任务提问提示词要求逐题读编号/选项，详细回复偏好又放大了表单说明；只要通话带有待答卡片，交办代码便跳过专门的上下文整理模型。原先聊天气泡仅展示 ASR 原话，已有的前台整理内容也不可见。
- 修复：卡片提醒结合任务直接自然提问，一次只给模型当前待确认的问题，完整表单仍保存在通话上下文供后续回答；不推断已完成进度。卡片回答和同时发起的新任务均可经整理模型补齐项目、素材、时长和限制；保留人类原话、真实卡片 ID 与审批边界，不补选默认项，只有真实答题工具成功后才报告提交。
- Web 显示「语音整理」并可展开原话；Flutter 源码同步了相同展示，界面随包含 `845abf6b` 的后续客户端安装包生效。现有 App 的语音处理直接使用更新后的服务端。
- 验证：语音后端 317 项、主分支合并相关 35 项、最后播报修补相关 74 项通过；Web 15 项、Flutter 18 项、浏览器桌面/手机宽度 4 项通过。实际模型交办 12/12（服务器中位 1026 ms；同义禁止表达人工复核并修正校验规则）、真实语音桥接两轮答题、服务器自然播报 3/3、JEV 8/8 均通过。最终后端 healthy、0 重启，检查窗口内 ERROR/Traceback、语音路由失败、整理模型不可用和卡片监听失败均为 0，公网首页及 `/api/environment` 返回 200。
- 无数据库迁移：业务库 `pbf5a6b7c8d9`，轨迹库 `t0005_recorded_audiences`。业务库和轨迹库均在切换前执行完整备份并验证恢复目录；最后一次备份 `/opt/openbox/backups/20261010-voice-natural-cc1ff813/activation-20261010T045206Z`。切换时活跃通话、任务租约、视频任务均为 0。回滚可恢复该目录的 `docker-compose.override.yml` 后执行 `docker compose up -d --no-deps backend frontend`。

## 历史阿里云：2026-10-10 12:26 `20261010-video-delivery-0551f86a`（视频成片重发卡片、App 下载反馈）

- 源码 `main@0551f86a`（PR [#65](https://github.com/arkstudio-ai/OpenBox/pull/65) 合并提交，基于队友已发的 `65a8ddfd`）。起因是用户 `01M3P3BZPN7V5PZ3AKW5M2A5CK` 在一个会话生成 40 条 Wan 3.0 视频后"下载不了"：App 下载键其实被按过 20 多次且接口全 200，但无进度、无提示、不进相册；用户转而让助手"发给我"，助手贴出工具输出里的 24 小时 token 链接（App 打不开、第 1–14 集贴出时已过期），再调 `share_file` 被沙箱付费门槛挡回后编了假 OSS 直链。
- 改动：`video_generate`/`video_compose` 完成输出去掉 `download_url` 改为 `delivery_instruction`；新增 `video_generate action="attach"` 按 asset_id/job_id 重新挂卡片（无沙箱、无 token）；`share_file` 增加 `asset_id` 并改 `sandbox_required=False`；Web Markdown 旧资产链接点击改走 `/api/assets/<id>/url?download=true`。App 侧改动随 iOS 1.0.32 (43) 发 TestFlight（见 [MOBILE_RELEASE_1_0_32_20261010.md](MOBILE_RELEASE_1_0_32_20261010.md)）。`video_generate` 描述已精简以保持媒体工具 schema 预算（`test_llm_schema.py` 上限 10,000 字符几乎贴满）。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `origin/main` 的干净 detached worktree 构建 backend（上下文仓库根）与 frontend-v2（`VITE_BUILD_ID` 为 tag，`NGINX_IMAGE=nginx:1.31.5-alpine`），本地核对镜像内 `attach` 动作、`share_file.sandbox_required=False`、源码无 `download_url=`、`index.html` app-build、3 个 assets 含 `download=true`、`nginx -t`。backend image `sha256:b739d945…5aa5fda8b`、压缩包 `864e3695…c1107692`（186,885,259 B）；frontend image `sha256:3bafe651…0614f479`、压缩包 `b7e2570a…e1431546`（29,638,518 B）。经 `oss://bossip/_deploy-tmp/<tag>/` 内网端点中转，gw2 `sha256sum -c` 后 `docker load`，image ID 与本机一致；中转对象已删。
- 切换脚本 `releases/20261010-video-delivery-0551f86a/deploy_gw2_v7.sh`：备份配置与两库 dump（业务 116 表、轨迹 36 表）→ 租约守门（当时 0 活跃租约、0 进行中视频任务）→ 只换 backend（21 s healthy）与 frontend（15 s healthy），**trajectory-worker 保持 `20261009-assistant-media-cb9b3fb3`**。无迁移（业务库仍 `pbf5a6b7c8d9`），`openbox.json`/`backend.env` 未动。12:25:19–12:26:04（北京时间）完成，六服务 healthy。
- 验证：容器内 `attach` 动作与 `share_file` 配置回读正确；本机与公网 `/api/environment` 200、`index.html` app-build 为新 tag。后端 `tests/unit` 全量 6348 passed（1 个子代理用例因本机缺 Anthropic provider 失败，与改动无关），App `flutter analyze` 无问题、chat 332 条通过，Web tsc/vitest/eslint/`check:i18n` 通过。
- 回滚：恢复 `/opt/openbox/backups/20261010-video-delivery-0551f86a/activation-20261010T042*Z/docker-compose.override.yml`，再 `docker compose up -d --no-deps backend` / `frontend`；无需回退数据库。AWS 未发布。
- 待办：在该用户会话里让助手 `video_generate action=attach asset_id=…` 补发视频；运营测试组装 iOS 43 后验收相册/进度。

## 历史阿里云后端：2026-10-09 10:38 `20261009-desktop-control-28dd6369`（云电脑操控）

- `andrewwang` 的续费和云电脑状态正常。10:01 两次 `desktop_publish` 在发出请求前被判为控制权不匹配：平台桌面服务创建了新 `SandboxClient`，与 Agent 工具调用冻结的客户端不同。现在复用当前调用的原客户端，并核验桌面、工作空间、用户范围、通道路由和密钥；控制代际与持久化执行边界继续生效。
- 旧 `/tmp/obx-screen.png` 属于 root，普通执行用户 UID 997 无法覆盖。`obx-shot-v3` 保留旧文件，使用执行用户拥有的路径；截图元数据返回实际路径，附件上传同一张新图。旧脚本与截图备份位于云电脑 `/opt/openbox/backups/cloud-control-20261009T023007Z-e4ee69ce/`。
- 修复源码已合入并推送 `main@28dd6369`。基于线上现用镜像在本机 Docker 构建 amd64 后端，经阿里云 CLI、私有 OSS 中转并校验镜像与源码摘要，仅替换 backend。首次切换因备份期间出现新任务和语音退出，等它们自然结束后于 10:38:14–10:38:31 发布，活动任务检查两次为零。
- 业务库 `pbf5a6b7c8d9`、轨迹库 `t0005_recorded_audiences` 与生产配置摘要未变，无新增迁移。前端、trajectory-worker、PostgreSQL、Redis、Qdrant 保持现有镜像；六个服务 healthy、重启计数 0。回滚时恢复 API 主机 `/opt/openbox/backups/20261009-desktop-control-28dd6369/activation-20261009T023753Z/docker-compose.override.yml`，再 `docker compose up -d --no-deps backend`；无需回退数据库。
- 验证：135 个不同的相关回归用例通过，包括原客户端复用、跨用户/桌面/路由拒绝、关闭后的控制拒绝、截图权限冲突与实际附件路径。线上真实浏览器只读探测、客户端绑定、1920×1080 原图与 1280×720 截图通过；703,209 字节 PNG 回传私有 OSS 后摘要一致，旧 root 截图摘要未变，执行身份仍为 UID 997。未重放真实发布操作。发布与保留路径见 [修复证据](evidence/desktop-control-repair-20261009.json)。
- 发布后的应用错误日志与该桌面的失败/超时事件均为 0。公网监测 261 轮，首页始终 200，API 切换期间有 5 轮 502（10:38:16–10:38:25），末尾 30 轮两者均为 200。

## 历史阿里云发布：2026-10-09 08:26 `20261009-assistant-media-cb9b3fb3`（个人助理媒体回传）

- 源码已合入并推送 `main@cb9b3fb3`。从主线干净归档在本机 Docker 构建 amd64 前后端镜像，经阿里云 CLI、私有 OSS 中转，校验压缩包、镜像 ID 与后端源码哈希后，依次切换 trajectory-worker、backend、frontend。此前无影连接修复和 Tina 默认音色也已纳入主线。
- 不同项目任务本轮生成的图片／视频作为附件回传个人助理，Web 和 Flutter 均可预览／播放并进入来源会话。Flutter 补齐附件通知后的规范历史刷新；按资产去重并保留原项目归属。旧汇报不自动回填。
- 发布前备份配置、业务库和轨迹库，并验证两份 dump 的恢复清单。业务库仍为 `pbf5a6b7c8d9`、轨迹库仍为 `t0005_recorded_audiences`，无新增迁移；`.env`、`backend.env`、`openbox.json` 摘要均未变。长期记忆八项开关、JEV 路由和实时语音保持开启，默认音色 Tina。
- 首次切换因活动语音自动退出，等通话自然结束后再发布。08:25:19–08:26:13 完成切换，六个服务 healthy、重启计数 0；发布后约五分钟内应用日志未见 ERROR/Traceback。维护期首页有约 9 秒、API 有约 29 秒的 502 采样窗口，末尾 30 轮两者均 200；浏览器与公网构建标识一致，匿名受保护接口仍为 401。
- 验证：后端 304 passed / 1 skipped，Web 21 passed，Flutter 全量 740 passed、analyze 无问题、语言资源一致；文件长度门禁仍有两个主线既存超限文件，本次未改动。媒体浏览器验收见 [本地记录](evidence/assistant-media-return-20261009.json)，发布、备份与 APK 校验见 [发布证据](evidence/assistant-media-release-20261009.json)。图片模型曾返回受理回执异常，本地图片回传验收使用脚本 PNG，不代表图片模型本身已恢复。
- Android `1.0.29 (40)` 由同一主线归档构建，`API_BASE` / `WEB_BASE` 显式指向 `https://ai.bossipai.com.cn`。三种 ABI、非 debuggable、v2 签名、16 KiB 对齐、7z 完整性与解压哈希均通过。沿用上一版 Android Debug 测试证书，**不是商店正式签名包**；未做 Android 真机验收。桌面压缩包 `BossIP-Android-1.0.29-40-20261009.7z`（27,863,000 字节），APK 位于 `mobile/build/releases/BossIP-Android-1.0.29-40-20261009/`。正常 `flutter build apk --release` 会重建 Release 插件注册表，不要沿用测试后生成的注册表搭配 `--no-pub` 构建。
- 回滚配置与两库备份：`/opt/openbox/backups/20261009-assistant-media-cb9b3fb3/activation-20261009T002458Z/`。恢复其中 `docker-compose.override.yml`，再逐个 `docker compose up -d --no-deps trajectory-worker` / `backend` / `frontend`；无需回退数据库。旧镜像、发布包、私有中转对象与原工作分支保留；AWS 未发布。

## 历史阿里云发布：2026-10-09 04:22 backend `20261009-voice-tina`（官方默认音色）

- `qwen3.8-omni-flash-realtime` 默认音色从 Serena 改为阿里官方的「甜甜 Tina」（[官方音色列表](https://help.aliyun.com/zh/model-studio/omni-voice-list)）。源码默认值、本地正在运行的 8081 后端和生产配置均已生效；保留用户自行选择的音色。网页与安卓读取同一后端默认值，本次无需重打 APK。
- 本机基于 `20261008-sandbox-runtime` 构建 linux/amd64 镜像，仅更新 `core/config.py`，经私有 OSS 和阿里云 CLI 校验传输后替换 backend。生产配置仅改 `voice.voice`，无数据库迁移；业务库仍为 `pbf5a6b7c8d9`，轨迹库仍为 `t0005_recorded_audiences`。
- 19 项语音配置、音色选择与通话回归通过。生产音色接口返回 `default=Tina`，andrewwang 已保存的选择也为 Tina；试听 200，实际实时语音生成 0.98 s 返回 61,440 字节音频及转写。六容器 healthy，发布后日志检查无 ERROR/Traceback。证据见 [发布记录](evidence/voice-default-tina-20261009.json)。
- 回滚副本：`/opt/openbox/backups/20261009-voice-tina/activation-20261008T202220Z/`。恢复其中的 `docker-compose.override.yml` 和 `openbox.json` 至原路径，再 `docker compose up -d --no-deps backend`；无需回退数据库。

## 历史阿里云发布：2026-10-08 23:55 backend `20261008-sandbox-runtime`（续费后 sandbox 连接恢复）

- `andrewwang` 套餐续期已生效，至 2027-10-08 23:16:46（北京时间）；保留的云电脑 `ecd-4y9s9igraz7hc58ea` 为 Running，云资源有效期至 2026-11-12 00:00。界面的开机／连接失败来自浏览器就绪检查：依赖目录 0700、文件 0600 仅 root 可访问，而 Action Server 子进程使用 `openbox-legacy`（UID 997）；旧 root 日志、PID 与启动锁又阻止了浏览器启动。
- 修复该桌面 1,170 个公开依赖文件／目录的读取执行权限，未授予组或其他用户写权限；旧日志／锁／PID 原样移至 `/opt/openbox/backups/browser-launch-20261008T153857Z/`。依赖原权限保存在 `dependency-access-20261008T153404Z/`，旧启动检查脚本保存在 `browser-permission-code-20261008/`（均位于该桌面的 `/opt/openbox/backups/`）。原桌面、磁盘、已有用户浏览器配置保留，未重新采购或提交续费。
- 后端以已发布的 `48e1f565` 镜像为基底，本地 amd64 Docker 构建叠加 4 个 sandbox 模块，通过阿里云 CLI 与私有 OSS 传输。通道校验先使用普通执行身份检查；失败后经有归属与尝试校验的 Cloud Assistant 修复，并再次要求普通身份通过。安装器检查并修复依赖可读权限，拒绝越界符号链接；启动命令非零退出现在保留直接错误，仅容忍已知的启动等待超时。
- 仅替换 backend；前端与 trajectory-worker 保持上一版，全部 6 个服务 healthy。检测到活动任务时首次切换自动退出，等任务完成后才切换。配置内容摘要、业务库 `pbf5a6b7c8d9` 与轨迹库 `t0005_recorded_audiences` 均保持一致，没有新增迁移。回滚配置位于 API 主机 `/opt/openbox/backups/20261008-sandbox-runtime/activation-20261008T155452Z/`。
- 验证：相关回归测试共 248 个不同用例通过；线上真实通道验证通过（headed Chrome、display ready），账号 `running / ready`、通道 `up`、重试归零、错误清空，连接票据 HTTP 200。23:56:55 复核时发布后的 sandbox WARNING/ERROR 为 0，公网首页与 `/api/environment` 均 200。源码哈希、验证与保留路径见 [修复证据](evidence/sandbox-renewal-fix-20261008.json)。

## 上一版阿里云发布：2026-10-08 23:13 `20261008-memory-voice-48e1f565`（长期记忆、个人助手与语音通话）

- 从已合入主线的 `main@48e1f565` 干净归档在本机 Docker 构建 `linux/amd64` 前后端镜像，经阿里云 CLI、私有 OSS 中转至 gw2，校验包 SHA-256 和三个镜像 ID 后发布。原工作分支、服务器旧镜像、发布包与备份保留；临时 OSS 对象已移除并确认不存在。
- 按本地测试配置启用长期记忆的写入、自动提取、索引同步、召回、JEV 路由、精排、知识库与历史导入入口，适用于全部用户；保留个人暂停记忆的设置。JEV 为 `jev-1.13.0`，向量/精排为 `qwen3.7-text-embedding`（1024 维）和 `qwen3.7-text-rerank`。新增持久化 `qdrant-memory` 服务（`v1.19.0`、1 CPU / 1 GiB、API key、无宿主机端口），编排由 `deploy/gw2/docker-compose.memory.yml` 加入现有 `COMPOSE_FILE`。
- 语音已启用：`qwen3.8-omni-flash-realtime` / `Serena`，通话摘要 `openai/qwen3.8-flash`，语音交接 `qwen3.8-flash`。相关本地密钥仅合并到生产环境配置，未打入镜像；记忆调试与通话逐句调试关闭。其他生产模型、视频路线、计费、SSO、桌面池与无影配置逐项保留。
- 业务库执行 34 个迁移：`f8b3d6a1c092 → pbf5a6b7c8d9`；轨迹库执行 1 个迁移：`t0004_worker_efficiency → t0005_recorded_audiences`。先还原备份到独立库演练，再停应用写入、重新备份、正式迁移；两次均确认业务库 66 张与轨迹库 35 张原有表的记录数及原有列内容摘要完全一致。正式备份位于 `/opt/openbox/backups/20261008-memory-voice-48e1f565/activation-20261008T151147Z/`，包含配置、两库 dump、恢复清单与逐表校验记录。
- 23:11:47–23:13:40（北京时间）串行完成迁移、worker、backend、frontend 切换；PostgreSQL/Redis 未重建。六个服务 healthy、重启 0、无新增错误日志。公网首页 150 轮中 149 轮为 200，前端替换时 1 轮为 502；API 维护期约 97 秒出现超时/502，随后恢复，末尾 30 轮首页/API 均为 200。公网构建 ID、匿名接口鉴权与语音 WebSocket 鉴权均符合预期。
- 验证：后端相关用例 93 passed / 43 skipped，前端 1,506 passed；镜像内两条迁移链均为单 head，nginx 与服务器临时回环前端检查通过。服务器实际调用向量、精排、JEV、通话摘要及实时语音均成功，实时语音返回 69,120 字节音频和转录。详见 [结构化发布证据](evidence/memory-voice-release-20261008.json)。
- Android 使用同一主线归档构建 `1.0.28 (39)`，`API_BASE` / `WEB_BASE` 均显式指向生产域名；Release 构建使用本机 Android Debug 测试签名。静态分析、187 项语音/记忆/助手/侧栏测试、语言资源一致性、三个 ABI 的生产地址、v2 签名、16 KiB zipalign、7z 完整性与解压哈希均通过。APK 保存在 `mobile/build/releases/BossIP-Android-1.0.28-39-20261008/`，桌面压缩包为 `BossIP-Android-1.0.28-39-20261008.7z`（27,859,744 字节）；本次未进行 Android 真机安装或实机通话验收。
- 回退必须使用认识这两条新迁移链的兼容镜像；不能直接切回发布前旧镜像，也不能用发布前数据库覆盖发布后的新数据。AWS 未发布。

## 历史阿里云发布：2026-10-08 15:48 `20261008-sd25-69d3834` + 15:5x backend `20261008-autopilot-f4028667`（Seedance 2.5 极致档、质量档换模型、sd2 事故修复）

- 背景：`video-sd-1080p-pro`（TokenSpace 旧地址）09-29 起全败；TokenSpace 新地址 `https://tokenhub.moligroup.com`。根因、探测与路线见 [SEEDANCE_25_INTEGRATION.md](SEEDANCE_25_INTEGRATION.md)。
- 源码 `main@69d3834c`（PR [#62](https://github.com/arkstudio-ai/OpenBox/pull/62)：`model_tiers.video` 新增 `ultra` 档、Seedance 2.5 时长允许 -1、`rates.json` 2.5 价、Web/App `tier.video.ultra` 文案）；随后 `main@f4028667`（PR [#63](https://github.com/arkstudio-ai/OpenBox/pull/63)：Autopilot 高档 `video-sd-1080p-pro` → `doubao-seedance-2-0-260128`）只重发 backend 与 trajectory-worker。
- 构建：本机 `docker buildx --platform linux/amd64 --load`（后端上下文为仓库根，`-f backend/Dockerfile .`），经 `oss://bossip/_deploy-tmp/<tag>/` 中转，gw2 `sha256sum -c` 后 `docker load`。
- **配置与密钥变更**（脚本 `releases/20261008-sd25-69d3834/deploy_gw2_v6.sh`，备份 `backups/20261008-sd25-69d3834/activation-20261008T073*Z/`，含 business 67 表 / trace 35 表 dump）：`config/backend.env` 追加 `TOKENSPACE_API_KEY`；`config/openbox.json` 新增 `provider.tokenspace`（tokenhub，`wire_format: bossip_videos`），`video_generation.models` 新增 `doubao-seedance-2-5-260628`（sd2 通道、metadata 形状、4–30 s、480p/720p/1080p），两条 Seedance 2.0 条目改为 `channel: sd2` + `provider: tokenspace`；`model_tiers.video` 变为 ultra=2.5@1080p、high=2.0@1080p、medium/low/fast 不变。SHA-256 `23b26cc8…` → `5aa95f73…`。
- 切换：守门等待 10 分钟后仍有 2 个活跃租约，按既定策略继续（graceful stop）；in_progress 视频任务 0；worker 9 s / backend 21 s / frontend 15 s healthy，无迁移（`f8b3d6a1c092` 不变）。容器内 `_model_tiers` 五档含每秒价（2.5：0.67 / 1.51 / 3.74），`resolve_route` 两条 Seedance 指向 tokenhub。
- 验证：公网 `/api/environment` 200、`/api/agent/config` 匿名 401、`index.html` app-build 为新 tag；切换后 backend 无 traceback。容器内用后端自身 `build_payload/submit/status` 对 tokenhub 直发：2.0 480p 4 s 121 s 完成、2.5 480p 4 s 136 s 完成，URL 取自 `metadata.url`。
- new-api 侧（bossip-gw-1）：新建渠道 128 `seedance-tokenhub`（现为 type 55，priority 30），`ModelPrice` 补 2.5；渠道 120 停用。因 tokenhub 缺火山 GET-by-id，当前链路**不经**自有 new-api，待 TokenSpace 修复后切回。
- 回滚：override 三行改回 `20260929-admin-billing-3aa9835`，`config/openbox.json` 与 `backend.env` 用备份目录副本覆盖，依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；无库变更。AWS 与移动端未发布。

## 历史阿里云发布：2026-09-29 18:31 `20260929-admin-billing-3aa9835`（超管订阅与积分管理）

- `main@3aa98351` 已在本机 Docker 构建并发布到 gw2 的 backend、frontend 和 trajectory-worker。线上 `e` 已启用全局 admin，重新登录后使用「超管 → 订阅管理」。网页和原生端支持积分充值、订阅开通/续期/调整/终止及审计记录。
- 业务库已从 `d0a2c4e6f8b1` 迁移至 `f8b3d6a1c092`，已有业务记录核对一致，备份可列出恢复清单。轨迹库不变，全部服务健康，公网及权限检查通过。原生 iOS 模拟器构建通过，手机端仍需安装新版客户端。
- 迁移使用后禁止直接回退旧后端；说明与证据见 [发布记录](evidence/admin-billing-release-20260929.md) 和 [管理说明](ADMIN_BILLING.md)。

## 历史阿里云发布：2026-09-29 17:38 `20260929-turn-anchor-81ab7e5`（对话轮次恢复修复）

- `main@81ab7e5c` 修复提问确认后的跨执行轮次关联，以及历史中断回复晚到造成的 `assistant tail has no User turn anchor`；同时防止旧轮次回复让新输入被误判为已处理。272 项后端回归通过。
- 本机 Docker 从干净提交构建 linux/amd64 镜像，仅替换 gw2 backend；网页和原生移动端共用该修复。生产配置、数据库版本、frontend、trajectory-worker、PostgreSQL 和 Redis 保持原值。
- 两个真实故障会话均通过实际模型上下文加载与重复读取校验。原有消息、内容片段和事件逐项保留；其中一个会话追加 1 条 aborted 结束记录，未调用模型或重放视频任务。
- 完成配置与两库备份后切换，当时活动执行和视频任务均为 0。切换期 API 探测短暂返回 502，17:36:49 起至观测结束持续 200；五容器 healthy，无新增同类错误。见 [发布记录](evidence/turn-anchor-release-20260929.md) 与 [结构化证据](evidence/turn-anchor-release-20260929.json)。

## 历史阿里云发布：2026-09-29 16:25 `20260929-legal-50274cf`（协议中心、AI 标识与异步标题）

- 已将 `main@50274cff` 在本机 Docker 构建为 linux/amd64 镜像，经私有 OSS 校验后依次更新 gw2 的 trajectory-worker、backend、frontend；保留现有 Turbo 工作流与工作台导航。
- 公开协议中心、中英文隐私/服务/AI 说明与登录确认记录上线；AI 预览标识、档位名称及所选模型并发标题生成同步生效。原生改动已入库，本次未分发新 App。
- 用户明确同意立即维护重启后发布，配置和两库已备份；无迁移，PostgreSQL/Redis 未重建，生产配置仅变更三项镜像。公网 18 个协议目录匿名可读，160 个页面/构建资源哈希匹配。
- 备份、镜像校验、发布期可用性和回退步骤见 [发布记录](evidence/legal-center-release-20260929.md) 与 [结构化证据](evidence/legal-center-release-20260929.json)。

## 历史阿里云发布：2026-09-29 15:13 `20260929-turbo-ask-ce9ae05`（Turbo 素材准备、Ask 资源入口）

- `main@ce9ae059` 已推送；包含 Turbo 口播首尾帧与分段素材准备、Ask 资源库选择/上传/附件交接，并保留此前已上线但尚未合入 main 的页面改动。本机 Docker 从干净归档构建 linux/amd64 镜像，经私有 OSS 中转到 gw2，校验后依次更新 worker、backend、frontend。
- 配置与业务/轨迹数据库均先备份。无数据库迁移，生产配置未改，PostgreSQL/Redis 未重建。后端回归 279 passed / 2 skipped，前端 55 passed，类型、i18n、构建和运行时附件 schema 校验通过。
- 上海区现有 **20/20 台无影桌面**的 7 个业务内置 Skill（21 文件）哈希一致；15 台已启动的 Action Server 返回最新口播 Skill，5 台预热桌面保持服务未启动。另补齐一台旧桌面的 dev-browser 文档与客户端文件。旧 Skill 与 staging 保留，用户技能未改动。
- 发布中 API 有短暂 502；发布后又出现约 134 秒事件循环停顿，随后自行恢复，48 次连续接口复测全部 200。根因尚未闭环，之前诊断的口播整体耗时问题也未追加修复；不能视为零停机或性能问题已解决。
- 镜像、备份、回退步骤和完整验收数据见 [发布记录](evidence/turbo-ask-release-20260929.md) 与 [结构化证据](evidence/turbo-ask-release-20260929.json)。AWS、移动端及黄金桌面镜像未发布。

## 历史阿里云发布：2026-09-20 01:12 `20260920-tiers-d5b3244`（Composer 三档模型选择；main 全量）

- 源码 `main@d5b3244` = 合入 PR [#57](https://github.com/arkstudio-ai/OpenBox/pull/57)：Composer 的模型选择改为档位。语言模型 深度 / 专业 / 快速，视频 质量 / 标准 / 灵活（名称、说明来自配置），视频分辨率在档内可选并标每秒积分（取自 `billing/rates.json` 的 `media.video-gen`）。档位是 `openbox.json` 的 `model_tiers` 预设，前端仍发送具体 model / variant / video_model + video_resolution，session、计费、`video_generate` 不变。有档位时思考强度下拉撤掉；`admin` 在「更多模型…」里保留完整目录。规则与线上映射见 [MODEL_TIERS.md](MODEL_TIERS.md)。无数据库迁移（业务仍 `d0a2c4e6f8b1`）。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive d5b3244` 构建 backend / frontend（`NGINX_IMAGE=nginx:1.31.5-alpine`，`VITE_BUILD_ID` 为 tag）。backend image `sha256:d53215b5…a8eb6b80`、压缩包 `7a470e05…cf294b8c`（188,449,337 B）；frontend image `sha256:01ec7eac…24a2fe`、压缩包 `b1724873…154ae3d8`（29,472,215 B）。本地核对镜像内 `core/config.py` 含 `ModelTiersConfig`、`api/metadata.py` 含 `_model_tiers`、前端 3 个 assets 含 `perSecond`、`nginx -t` 通过。经 `oss://bossip/_deploy-tmp/<tag>/` 中转，gw2 `sha256sum -c` 后 `docker load`，image ID 与本机一致；中转对象已删，发布包与 `deploy_gw2_v5.sh` 留在 `releases/20260920-tiers-d5b3244/`。
- **配置变更**：`config/openbox.json` 追加顶层 `model_tiers`（chat：qwen3.8-max@xhigh / gemini-3.8-flash@medium / qwen3.8-flash@low；video：质量 = video-sd-1080p-pro 1080p，标准 = wan3.0-video 默认 720p 可选 480/720/1080，灵活 = MiniMax-H3 默认 768p 可选 512/768），其余键逐一比对未变。SHA-256 由 `cb42e8e6…4b81794b51` 变为 `2c52c822…6770c6bca9`。脚本写入前校验每档引用的模型与分辨率都在目录里。
- 切换（`deploy_gw2_v5.sh` = v4 加配置写入与档位校验，健康失败自动还原 override 与配置）：备份 `backups/20260920-tiers-d5b3244/activation-20260919T171*Z/`（配置、compose、override、容器详情、`business.dump` 67 表、`trace.dump` 32 表，均过 `pg_restore -l`）；守门时活跃执行租约 0、in_progress 视频任务 0；顺序 trajectory-worker → backend → frontend，21s / 21s / 15s healthy；override 三行 image 都改为新 tag。`backend.env` 未改。
- 验证：五容器 healthy，worker `/health` 全 true；容器内 `get_config().model_tiers` 三档 chat 与三档 video（含每秒价格 1080p 0.50 / 480p 0.30 / 720p 0.60 / 1080p 1.20 / 512p 0.33 / 768p 0.50）解析正确；本机回环与公网 `/`、`/api/environment`、`/api/auth/logto/config` 200，`/api/agent/config` 匿名 401，`index.html` app-build 为新 tag；切换后 backend / worker 无 traceback / ERROR。登录后的档位 UI 尚未在浏览器里单独验收。
- **AWS 与移动端未发布**：AWS 仍 `20260915-main-73a311b`；移动端档位代码已合入 main，随下次 App 发版生效（旧 App 遇到新 `/config` 只多一个被忽略的字段，仍显示完整列表）。
- 回滚：override 三行改回 `20260918-prices-787122f` / `20260918-main-0c19704` / `20260919-trace-memory-3fdb243`，`config/openbox.json` 恢复备份目录里的副本（新字段旧后端本会忽略，恢复只是为了干净），依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；无迁移无需动库。

## 历史阿里云发布：2026-09-19 10:34 `20260919-trace-memory-3fdb243`（Trace worker 内存与隔离批次修复）

- 修复 PR [#55](https://github.com/arkstudio-ai/OpenBox/pull/55) 已合入 `main@3fdb243a`，从干净归档构建 linux/amd64 镜像；只替换 trajectory-worker。backend 保持 `20260918-prices-787122f`，frontend 保持 `20260918-main-0c19704`；PostgreSQL、Redis 未重建，无迁移。
- 快照生成改为按字节预算分批展开、临时文件缓冲、流式哈希和逐页上传；共享进程退出只触发 ingest 重试退避，避免误隔离正常录制。保留 1 CPU / 1 GiB 限额和 HTTP 8 MiB 保护。回归 **1,117 passed / 3 skipped**。
- 发布前已备份配置与两个数据库，并校验私有 OSS 镜像包。512 MiB 隔离只读探针处理真实会话约 176 MiB 展开记录，22.43 秒完成、峰值 RSS 161.6 MiB。发布后目标 checkpoint 由 11,155 推进到 17,236；65 页完整读取 18,199 条连续事件，header 正常、checkpoint 413 按既有逻辑回退。worker 采样约 191–244 MiB，重启 0；公网首页 200，匿名 Trace 接口 401。登录后的浏览器 UI 尚未单独验收。
- 保全并核验 11 个旧 batch_crashed 批次，通过新 producer 重放其副本；**19/19 隔离事件已入库，内容哈希全部一致**，5,504 条元数据控制已处理。原件、历史缺口和备份均保留。备份目录 `backups/20260919-trace-memory-recovery/`；镜像包保留在 `releases/20260919-trace-memory-3fdb243/`。
- 详细证据、镜像与备份哈希、恢复清单及回滚限制见 [修复与验收记录](evidence/trace-memory-recovery-20260919.md)。回滚只恢复 worker 旧镜像，不能恢复发布前数据库覆盖新录制或已补录事件。AWS 与移动端未发布。

## 历史阿里云发布：2026-09-18 18:36 `20260918-prices-787122f`（恢复正式套餐价格）

- 源码 `main@787122f9` 已推送远程；从干净 `git archive` 在本机 Docker 构建 linux/amd64 后端镜像。Pro 恢复 ¥499/月、¥5,988/年，Max 恢复 ¥1,999/月、¥23,988/年，与用户确认的历史提交 `9b298e04` 完全一致；Free、积分和有效期不变。`plans.payment-test.json` 继续只供显式启用的支付测试，生产 `BILLING_PLANS_FILE` 为空，`BILLING_MODE=enforce`。既有订单和已购订阅保留原快照，新订单使用恢复后的价格。
- 本次只替换 backend；frontend 与 trajectory-worker 继续使用 `20260918-main-0c19704`，PostgreSQL、Redis 未重建。后端镜像 `sha256:c9e6c18fa5313bd42eafb050355599685770cb8c5eeb3b3559a5c8d3b2796152`，压缩包 191,498,079 B，SHA-256 `8f26f9a3dde90debba7acfd4b4f0e941856ae631c181bb0372b9d1536dc3e4ca`。经私有 OSS 内网中转，gw2 校验后加载；临时 OSS 对象已删除，发布包和部署脚本保留在 `releases/20260918-prices-787122f/`。
- 备份 `backups/20260918-prices-787122f/activation-20260918T103526Z/` 保存配置、compose、override、容器详情及业务/trace 数据库 dump，均经 `pg_restore -l` 和 SHA-256 校验。两次确认活动会话租约和 pending/in_progress/processing/transferring 视频任务为 0 后，执行 `docker compose up -d --no-deps backend`。没有数据库迁移，业务 head 仍 `d0a2c4e6f8b1`，trace head 仍 `t0004_worker_efficiency`。
- 压缩配置和环境文件均未变更：`config/openbox.json` SHA-256 仍 `cb42e8e6413e624227eb330cd8a31edcf128d755942382f30a1b5e4d81794b51`。新容器实际解析默认模型 `openai/gemini-3.8-flash`，窗口 1,000,000、压缩阈值 800,000、保留原文 160,000；auto/prune=true、max_tokens=8192、max_retries=1。
- 按用户指示未运行测试套件；核对配置与原始定价、构建结果、运行时目录及健康状态。18:36:06 发布完成，五容器 healthy；登录后的线上订购页已分别显示正确月付/年付金额，支付宝渠道正常可用，未创建付款订单。切换时首页持续 HTTP 200；单实例后端替换期间，18:35:41–18:35:57 的 API 探测出现 502，随后恢复 200。
- 如需回滚本次价格变更，可恢复上述备份的 `docker-compose.override.yml`，仅重建 backend 并等待 healthy；上一后端镜像为 `openbox-backend:20260918-main-0c19704`，数据库版本兼容。回滚将恢复 ¥0.10 默认套餐价，需明确接受该价格影响。

## 历史阿里云发布：2026-09-18 16:58 `20260918-main-0c19704`（Agent Kernel、上下文压缩与 ask 主操作）

- 源码为 `main@0c197041`，由干净的 `git archive` 构建；包含 Durable Agent Kernel、完整长历史与上下文压缩、首轮长任务中途压缩、ask 主操作导航、Skill/无影兼容修复，以及主线截至该提交的全部前后端更新。按本次发布指令未重复运行测试套件；发布门禁只执行镜像构建、源码校验、迁移 head、nginx 配置、配置解析和线上健康检查。
- **压缩模型与参数**：生产默认模型继续为 `openai/gemini-3.8-flash`，显式窗口 `1,000,000`。新版最终摘要和所有分块均使用会话当前有效模型，不复用 `mcp_filter_model` 或另设小模型。`config/openbox.json` 已显式写入 `auto=true`、`prune=true`、`threshold_ratio=0.8`、`retain_ratio=0.16`、`max_tokens=8192`、`max_retries=1`；容器内解析结果为默认模型阈值 `800,000`、最近原文 `160,000`。原有 provider、模型列表及其他配置不变。
- 构建：本机 Docker 从上述归档构建并装载 linux/amd64 backend / frontend，nginx 固定 `1.31.5-alpine`，前端 `VITE_BUILD_ID=20260918-main-0c19704`。backend image `sha256:08f8b3c1…5390b73b`、压缩包 `2d36ff4e…38fff989`（191,297,757 B）；frontend image `sha256:754abe5b…d53039c8`、压缩包 `ea23fc66…46bc71c`（29,469,884 B）。镜像内压缩相关三个文件与源码 SHA-256 一致；业务／轨迹 head、`jsonschema` 导入、`nginx -t` 与 app-build 均通过。经私有 OSS 内网中转后，gw2 再次校验 SHA-256 并装载相同 image ID；中转对象已删除，发布包保留在 `releases/20260918-main-0c19704/`。
- 备份与切换：完整备份位于 `backups/20260918-main-0c19704/activation-20260918T085445Z/`，包含配置、compose、容器详情、resolved compose，以及经 `pg_restore -l` 和 SHA-256 验证的业务库／trace 库 dump。首次门禁发现 1 个活动租约，退出时尚未切换任何容器；等待其自然到期后，连续确认活动租约与 pending/in_progress/processing/transferring 视频任务均为 0，再按 trajectory-worker → backend → frontend 串行切换并逐项等待 healthy。PostgreSQL、Redis 未重建。
- 数据库：业务库从 `f8c2a6e0b4d1` 升至唯一 head `d0a2c4e6f8b1`（9 个 Agent Kernel 迁移）；trace 库仍为 `t0004_worker_efficiency`。五容器均 healthy，RestartCount 0、OOM false；worker 的 writer/db/spool/blob_store 全部为 true。
- 验证：本机回环 `/`、`/api/environment`、`/api/auth/logto/config` 为 200；公网连续 8 轮同组三个地址全部 200，TLS 校验通过，`/api/agent/config` 匿名请求为预期 401，公网 HTML 的 app-build 为新 tag。切换后一个发布前遗留长会话首次恢复时出现 `assistant tail has no User turn anchor`；恢复服务随后记录 `repaired=1`，将该轮安全结束为 aborted。该会话 322 条模型上下文重新投影成功，之后未再出现同类或其他 ERROR；新会话租约正常运行。
- **AWS 与移动端未发布**：本次只更新 `https://ai.bossipai.com.cn/` 的 gw2 backend、trajectory-worker 和 frontend。
- **回滚限制**：本次已产生 9 个新业务迁移，且切换后已有新流量。不得只把 override 改回 `20260917-trace-replay-17294c2`；旧镜像不认识新 head。需要回退时先停写并另做当前库备份，再用本版本镜像审查迁移降级和新表数据；只有明确接受丢失切换后数据时，才可在维护窗口恢复上述发布前完整备份和旧配置。

## 历史阿里云发布：2026-09-17 16:51 `20260917-trace-replay-17294c2`（Trace 大输入录制与快照回放）

- 代码 PR [#52](https://github.com/arkstudio-ai/OpenBox/pull/52)，修复提交 `17294c2`，合并到 `main@afa9d69f`；构建源码与该 main 完全一致。快照 HTTP 413 改为分批事件回放；已知图片素材在录制入队前变为引用，由 worker 校验归属、去重和处理删除。模型请求保持原样，历史缺口保留。原因和边界见 [Trace 修复说明](TRACE-LARGE-INPUT-REPLAY.md)。
- 验证：后端录制/入库/素材相关 224 项通过，仓储/读取保护等先行回归 102 项通过（集合有交集）；前端 Trace 278 项、TypeScript、构建、i18n 通过，lint 无错误。48 MiB 多模态测试请求录制后不足 8 KiB，模型输入未变且无新增业务 SQL。
- 构建：从 `git archive 17294c2` 完整构建 linux/amd64 backend / frontend，沿用 Dockerfile 和依赖，nginx 固定 `1.31.5-alpine`。镜像内 4 个后端变更文件与源码 SHA-256 一致；前端 `nginx -t` 通过。私有 OSS 中转后 gw2 校验镜像包 SHA-256 并装载，发布目录 `releases/20260917-trace-replay-17294c2/`。
- 备份：`backups/20260917-trace-replay-17294c2/activation-20260917T084832Z/`，含配置、compose、容器详情以及经 `pg_restore -l` 校验的业务库/trace 库 dump。首次守门发现 1 个活动租约，退出而未切换后端；先独立更新兼容旧 API 的 frontend。随后两次检查活动租约、in_progress 视频任务均为 0，按 worker → backend 更新，每项等待 healthy；三个服务最终使用同一新 tag。PostgreSQL、Redis 未重建，配置未改。
- 数据库版本未变：业务 `f8c2a6e0b4d1`、trace `t0004_worker_efficiency`，没有新增迁移。五容器 healthy，worker 健康项全 true，无 OOM、自动重启或错误堆栈；后端切换时记录了 2 条 viewer introspection 重连告警，恢复后正常。
- 线上浏览器复核：目标会话由一直重试变为 `live`，加载到 `#7777`，当前位置与最新位置一致。committed / projected 均为 7777，全库投影积压 0。发布后仍保留 312 个历史缺口标记，最后一次在 16:45:05，不能从丢弃前未落盘的内容补回原始输入。
- 公网每 5 秒抽样 `/` 和 `/api/environment` 共 84 次：切换 frontend 时两轮各出现 502，切换 backend 时 environment 两轮出现 502，其余 200，切换后恢复。此次为 compose 服务原地更新，未实现零停机。AWS 和移动端没有发布；本地前后端继续停止。
- 回滚：先将 backend 恢复 `20260916-billing-4c41650`，等待新 worker 把已入队的 `$asset_media` 标记处理完、spool 无积压，再恢复旧 worker；frontend 可独立恢复同一旧 tag。无需回滚数据库。不要在新版 producer 仍运行时先回退 worker，否则旧 worker 不能解析新内部素材标记。

## 历史阿里云发布：2026-09-16 22:25 `20260916-billing-4c41650`（影子计费口径标注 + 用量类型筛选；main 全量）

- 源码 `main@4c41650` = `742e193` 之后合入的 PR [#50](https://github.com/arkstudio-ai/OpenBox/pull/50)：`billing.media.billing_status_lines()` 让 video_compose / video_production（生成、转写、估价）/ image_gen / hot_trends 的每条 `credits=`、`estimated_credits=` 后附 `billing_mode=`，非 enforce 再附"统计值、未实际扣减"；视频技能按该行措辞；`/api/billing/usage`、`/summary` 加 `kind` 参数（未知 422）；Web 用量页筛选区加"类型"下拉（媒体类在前）。无数据库迁移（业务仍 `f8c2a6e0b4d1`，trace 仍 `t0004`）。
- 背景：同日 16:25 已把 gw2 `config/backend.env` 从 `BILLING_MODE=shadow` 改为 `enforce`（备份 `backend.env.bak-billing-20260916162502`，只重建 backend），影子模式下媒体结算只记 `usage_events` 不动余额，模型却据 `credits=` 汇报"已扣"。切换前核对无未定价模型在用、无余额 ≤0 的活跃工作台；切换后对话记录状态为 `charged`、账本出现 usage 扣减。见 `CREDIT_BILLING.md` 09-16 条。
- 构建：本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 4c41650` 构建 backend / frontend（`NGINX_IMAGE=nginx:1.31.5-alpine`，`VITE_BUILD_ID` 为 tag；命中缓存，backend 6s / frontend 27s），本地镜像内核对 `media.py` 含 `billing_status_lines`、`SKILL.md` 含 `billing_mode=enforce`、`index.html` app-build 为 tag；`docker save | gzip -1`（191MB / 29MB），`aliyun oss cp` 到 `oss://bossip/_deploy-tmp/<tag>/`，gw2 签名链接 `curl` 到 `releases/<tag>/`、`sha256sum -c` 后 `docker load`，中转对象已删。EC2 SSM 代理此时已恢复（实例曾重启），未用。
- 切换（`releases/<tag>/deploy_gw2_v4.sh` = v3 去掉 POOL 开关翻转，校验改为 billing 项）：备份 `backups/20260916-billing-4c41650/activation-20260916T1423*Z/`（配置、compose、override、容器详情、`business.dump` 57 表、`trace.dump` 29 表，均过 `pg_restore -l`）；守门时活跃执行租约 0、in_progress 视频任务 0；顺序 trajectory-worker → backend → frontend，15s / 21s / 15s healthy；override 三行 image 都改为新 tag。`backend.env` 未改（`BILLING_MODE=enforce`、POOL 四项沿用 22:00 发布的值）。
- 验证：五容器 healthy；worker `/health` 全 true；容器内 `billing_status_lines` 五处文件均命中、`api/billing.py` 含 `usage_kind`、env `BILLING_MODE=enforce`；本机回环与公网 `/`、`/api/environment`、`/api/auth/logto/config` 200，`/api/billing/usage?kind=video_compose` 匿名 401，`index.html` app-build 为新 tag，`assets/billing-BPsADhAu.js` 含类型列表；切换后 backend 无 traceback/ERROR。backend 重建的 20 秒内 worker 有 3 条 `Trajectory viewer introspection failed ConnectError`（有人正在看轨迹），backend healthy 后不再出现。
- **AWS 未发布**：仍 `20260915-main-73a311b`（无 worker / trace 库），且 AWS 仍是 shadow。移动端用量页未加类型筛选。
- 回滚：override 三行改回 `20260916-pool-brake-742e193`，依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；无迁移无需动库。要退回影子计费只需 `backend.env` 改回 `BILLING_MODE=shadow` 并 `up -d --no-deps backend`（已扣的 usage 账本行不会自动退回）。

## 历史阿里云发布：2026-09-16 22:00 `20260916-pool-brake-742e193`（热池自动采购/自动续期打开 + 溢出刹车；main 全量）

- 源码 `main@742e193` = `526289a` 之后合入的 PR [#51](https://github.com/arkstudio-ai/OpenBox/pull/51)：`POOL_AUTO_PURCHASE_PAUSE_ABOVE`（默认 10）溢出刹车——`ensure_prewarm` 按 ECD 标签计数，prewarm 超阈值即开 `fleet_alerts(rule=auto_purchase_paused)` 闩锁并返回 `status=paused` 不下单，快照不会自动解除，须管理员 `POST /api/admin/fleet/pool/resume`（舰队页「恢复自动采购」）；`GET /pool` 增 `auto_purchase_paused` 与 `gates.pause_above`。无数据库迁移（业务仍 `f8c2a6e0b4d1`，trace 仍 `t0004`）。
- **配置变更**（`config/backend.env`，备份在下述目录）：`POOL_AUTO_PURCHASE=true`、`POOL_AUTO_RENEW=true`、`POOL_MAX_PURCHASES_PER_DAY=5`（原 2），新增 `POOL_AUTO_PURCHASE_PAUSE_ABOVE=10`；目标 5、每轮 1、单价 ≤ ¥300、余额 ≥ 2× 不变。这是首次在生产打开自动采购。
- 构建：EC2 SSM 代理仍未恢复，本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 742e193` 构建 backend / frontend（`NGINX_IMAGE=nginx:1.31.5-alpine`，`VITE_BUILD_ID` 为 tag），`aliyun oss cp --force` 到 `oss://bossip/_deploy-tmp/<tag>/`，gw2 签名链接 `curl` 到 `releases/<tag>/`、`sha256sum -c` 后 `docker load`，中转对象已删。
- 切换（`releases/<tag>/deploy_gw2_v3.sh`：在 v2 基础上加 backend.env 的 POOL 开关 sed 与容器内 env 回读）：备份 `backups/20260916-pool-brake-742e193/activation-20260916T1359*Z/`（配置、compose、override、容器详情、`business.dump` 57 表、`trace.dump` 29 表，均过 `pg_restore -l`）；守门时活跃执行租约 0、in_progress 视频任务 0；顺序 trajectory-worker → backend → frontend，15s / 21s / 15s healthy；override 三行 image 都改为新 tag。
- 验证：五容器 healthy；worker `/health` 全 true；本机回环 `/`、`/api/environment`、`/api/auth/logto/config` 200，`/api/admin/fleet/pool` 匿名 401，`index.html` app-build 为新 tag；容器内 `pool.py` 含 `auto_purchase_pause_state`，env 回读四个 POOL 值正确。**首轮真采购实证**：14:08:20Z 定时任务 `ensure_prewarm` 下单 `pool_purchases` `ppc_01M2N8R3V1DZ8SA3J5PSYWSV6J`，桌面 `ecd-b3cwkewynmnq3pz30`（`eds.enterprise_office.6c12g`，PrePaid，单价 ¥120.75，到期 2026-10-16），14:10:37Z 前 Running + 预热校验通过，DB 行 `prewarm`；`prewarm_below_watermark` 降为 info。按每轮 1 台、每 10 分钟一轮，预计 14:40Z 前补到 5/5。
- **AWS 未发布**：仍 `20260915-main-73a311b`（无 worker / trace 库）。
- 回滚：override 三行改回 `20260916-main-526289a`，依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；若要停自动采购只需把 `backend.env` 的 `POOL_AUTO_PURCHASE` 改回 false 并 `up -d --no-deps backend`（无迁移无需动库）。

## 历史阿里云发布：2026-09-16 17:11 `20260916-main-526289a`（授权中心误判失效修复 + 设置「视频发布」；main 全量）

- 源码 `main@526289a` = `453b494` 之后合入的 PR [#49](https://github.com/arkstudio-ai/OpenBox/pull/49)（云电脑登录态：L2 不受 cookie 门控、仅凭 cookie 的 expired 先向服务端确认、来客去掉 `passport_auth_status_ls`、任何已登记行都可「检测」；设置新增用户级 `publish_route` 与 `GET/PUT /api/publish/preference`，`resolve_mode` 顺序改为熔断 > 用户设置 > 模版/参数 > 部署默认）。无数据库迁移（业务仍 `f8c2a6e0b4d1`，trace 仍 `t0004`）。
- 构建：EC2 SSM 代理仍未恢复，本机 `docker buildx --platform linux/amd64 --load` 从 `git archive 526289a` 构建 backend（上下文为仓库根，Dockerfile 要拷 `container/dev-browser`）与 frontend（`NGINX_IMAGE=nginx:1.31.5-alpine`，`VITE_BUILD_ID` 为 tag）；`docker save | gzip -1`（backend 191MB / frontend 29MB），`aliyun oss cp` 到 `oss://bossip/_deploy-tmp/20260916-main-526289a/`，gw2 用签名链接 `curl` 到 `releases/<tag>/`、`sha256sum -c` 后 `docker load`，中转对象已删。
- 切换（`/tmp/deploy_gw2_v2.sh` 同款流程，校验行改为 `platforms/desktop/service.py` 含 `_needs_confirmation`、`publish/route_pref.py` 存在）：备份 `backups/20260916-main-526289a/activation-20260916T0909*Z/`（配置、compose、override、容器详情、`business.dump` 57 表、`trace.dump` 29 表，均过 `pg_restore -l`）；守门时活跃执行租约为 0、in_progress 视频任务 0，未打断任何回合；顺序 trajectory-worker → backend → frontend，各 `up -d --no-deps`，15s / 21s / 15s healthy。override 三行 image 都改为新 tag。
- 验证：五容器 healthy；worker `/health` writer/db/spool/blob_store 全 true；本机回环 `/`、`/api/environment`、`/api/auth/logto/config` 200，`/api/publish/preference` 匿名 401，`index.html` app-build 为新 tag；切换后 6 分钟无 traceback/ERROR。**修复实证**：容器内对用户桌面 `ecd-glxi1nk433hliivri` 跑 `probe_workspace(level=2, confirm="always")`，此前因缺 `passport_auth_status_ls` 被判 expired 的 `douyin_laike` 行回到 `bound`（`session probe ok`，服务端 status_code 0），`douyin_creator` 亦 bound；`douyin_hot` 仍 expired（cookie 数 0，确为未登录）。
- **AWS 未发布**：仍 `20260915-main-73a311b`（无 worker / trace 库），升级仍需先按 `20260916-main-08f5d952` 记录建 trace 库/角色。
- 回滚：override 三行改回 `20260916-main-453b494`，依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；无迁移无需动库。

## 历史阿里云发布：2026-09-16 15:43 `20260916-main-453b494`（新手引导后端字段；main 全量）

- 源码 `main@453b494` = 线上 `908c1c4` 之后合入的 PR [#39](https://github.com/arkstudio-ai/OpenBox/pull/39)、[#40](https://github.com/arkstudio-ai/OpenBox/pull/40)（移动端新手引导 M1/M2；后端只加 `PreferencesUpdate.onboarding`，存 `extra["onboarding"]`，`extra` 改浅合并）及 #47/#48 文档与移动端改动。无数据库迁移（业务仍 `f8c2a6e0b4d1`，trace 仍 `t0004`）。
- 构建：EC2 `build-main` 的 SSM 代理在构建期间失联（15:03 起命令全部 Pending，见下），改为本机 Docker `buildx --platform linux/amd64` 从 `git archive 453b494` 构建 backend / frontend（4.5 分钟），`docker save | gzip -1`，`aliyun oss cp` 到 `oss://bossip/_deploy-tmp/20260916-main-453b494/`，gw2 用签名链接 `curl` 拉取、`sha256sum -c` 后 `docker load`；中转对象已删。
- 切换（`/tmp/deploy_gw2_v2.sh`）：备份 `backups/20260916-main-453b494/activation-20260916T0732*Z/`（配置、compose、override、容器详情、`business.dump` 57 表、`trace.dump` 29 表，均过 `pg_restore -l`）；守门 10 分钟内活跃执行租约始终 1–3 个，超时后按预案继续（最后 1 个为 `session_7YBXBGRAP7VTWH40V1J9HA1VD3`，切换后已回到 idle）；顺序 trajectory-worker → backend → frontend，各 `up -d --no-deps`，15s / 21s / 15s healthy。override 三行 image 都改为新 tag。
- 验证：五容器 healthy；worker `/health` writer/db/spool/blob_store 全 true；公网 `/`、`/api/environment`、`/api/auth/logto/config` 200，`index.html` app-build 为新 tag；切换后 5 分钟 1026 个 200、无 traceback；容器内 `auth/routes.py` 含 `onboarding`。模拟器（1.0.23 构建）点掉授权中心说明卡后 `user_preferences.extra.onboarding` 落库。
- 配套 App：Android `1.0.23+34` 与 iOS `1.0.23 (34)`（TestFlight 已上传处理完成），见 [MOBILE_RELEASE_1_0_23_20260916.md](MOBILE_RELEASE_1_0_23_20260916.md)。
- **AWS 未发布**：仍在 `20260915-main-73a311b`（业务 `c7e9b1d3f5a7`，无 worker / trace 库）。EC2 `i-0eaae88c8b67d9bb5` 的 SSM 代理 15:03 后只有心跳、不执行命令（6 条 Pending），CPU 20%、实例状态检查正常，疑为前端构建期间内存压力；`/tmp/build_ec2_v2.sh` 的产物状态未知，待代理恢复后清理。AWS 升到新架构需按 `20260916-main-08f5d952` 记录先建 trace 库/角色。
- 回滚：override 三行改回 backend/worker `20260916-video-transfer-908c1c4`、frontend `20260916-main-08f5d952`，依次 `up -d --no-deps trajectory-worker` / `backend` / `frontend`；无迁移无需动库。

## 历史阿里云发布：2026-09-16 `20260916-video-transfer-908c1c4`（视频转存恢复）

- 修复 PR [#46](https://github.com/arkstudio-ai/OpenBox/pull/46) 已合并至 `main@717245c7`。以已在线的 `20260916-main-08f5d952` 为底镜像，只覆盖修复提交 `908c1c4` 的 `tool/video_production.py`、`video/job_recovery.py`、`video/transfer.py`；底镜像至本次修复前的 main 无其他 backend 代码差异。镜像 `cf16a2142470` 为 linux/amd64，三个源码 SHA-256 与提交逐项一致。
- 83 项测试通过，覆盖过期链接、临时 403/503、持久化退避、8 次 / 24 小时上限、聊天内轮询、跨进程恢复与不重复提交生成请求。策略与旧视频可恢复性的限制见 [视频转存恢复](VIDEO_TRANSFER_RECOVERY.md)。
- 09:56 开始备份，等待当时 1 个活动执行结束；两次切换前均确认活动执行与正在转存任务为 0。09:57:59 完成 worker、backend 依次切换并健康检查；frontend 保持 `20260916-main-08f5d952`，AWS 本次未发布。
- 无数据库迁移：业务仍 `f8c2a6e0b4d1`，trace 仍 `t0004_worker_efficiency`。重试元数据使用现有 `video_jobs.result_data.transfer`。全用户 trace 录制配置回读一致。
- 09:59 线上核验：9 月 11 日的历史视频任务已于 09:58:47 由正常恢复扫描结束为 `failed`，原因 `source_url_expired`，`stopped=true`、`next_retry_at=null`；原生成次数仍为 1，素材标记失败，Trace job 同步为 failed。此结果代表无效重试停止，不代表过期视频已取回。
- 五个容器均 healthy，OOM=false，自动重启计数 0；backend / worker 无 ERROR、traceback 或视频恢复告警。入库延迟与投影积压均为 0，公网首页 / 登录配置返回 200，匿名 trace 401、内部鉴权接口 404。
- 备份：`/opt/openbox/backups/20260916-video-transfer-908c1c4/activation-20260916T015618Z/`，含配置、compose、容器详情与已通过 `pg_restore --list` 的业务/trace 完整 dump；业务 SHA-256 `43c3a6be731ca5b5a0986a7a2794dff40a4207766335eabe2abc7262b33aa831`，trace SHA-256 `bff19b635d1325f425287d70195e93596c8ad2d5e895f884c85522e75561802e`。
- 回滚本次代码只需在无活动执行/转存时将 backend 与 worker 镜像恢复为 `20260916-main-08f5d952` 并依次重建，不需降级数据库。已明确失败的历史任务保留结果；恢复旧代码不恢复上游已过期的下载链接。

## 历史阿里云发布：2026-09-16 `20260916-main-08f5d952`（独立 trace worker）

- 配套 iOS **1.0.21 (32)** 已于同日 08:53 上传 TestFlight，Apple 处理完成且现有“运营测试组”可安装；连接本生产后端。最低系统为 iOS 15，移动端不新增管理端 trace 回放页，详见 [发布记录](MOBILE_RELEASE_1_0_21_20260916.md)。此次 iOS 打包未改动后端或录制范围。
- 源码为已合并 PR [#41](https://github.com/arkstudio-ai/OpenBox/pull/41) 的 `main@08f5d952`；本地以该提交的 `git archive` 完整构建 `linux/amd64` backend / frontend，前端固定 `nginx:1.31.5-alpine`。经阿里云 CLI、私有 OSS 中转、SHA-256 校验后装载到 gw2；AWS 本次未更新。
- 生产顺序：完整备份 → 0 个活动执行租约 → PostgreSQL 调整 → 独立 trace 库/角色 → worker → 本机回环前端预检 → backend → frontend。每次仅 `up -d --no-deps <service>`，逐项等待 healthy。新 worker 限制 1 CPU / 1 GiB，读取限制保留；与业务库仍共享同一台 PostgreSQL 和磁盘，不代表已实现物理资源隔离。
- 迁移：业务 `c7e9b1d3f5a7 → f8c2a6e0b4d1`；trace `t0004_worker_efficiency`。业务库旧 trace 表已移除，`ix_file_assets_oss_key` 存在；普通聊天数据核对正常（发布前 messages / sessions / users 为 19,224 / 1,637 / 26，切换后 19,228 / 1,638 / 26）。旧 trace payload 目录暂留原卷，供回退核对。
- 发布前完整备份：`/opt/openbox/backups/20260916-main-08f5d952/activation-20260915T231357Z/`，包含配置、compose、容器详情和通过 `pg_restore --list` 的 `preflight.dump`；其 SHA-256 为 `3a9ef84e6b265bc2bb9e6dae3edd3c9112598f83faabf2577396e3384c5b610f`。备份目录权限 0700。旧镜像保留。
- 发布验证：五个容器 healthy；worker 的 writer / db / spool / blob_store 均 true；公网 HTML 与 JS 的 build ID 为新 tag；9 个前端 JS/CSS 可读；trace 匿名读取 401，内部鉴权接口外部 404。单机切换期间出现短暂 502，切换后恢复 200，不属于零停机发布。
- 07:31（上海时区）复核：五个容器 OOM=false、自动重启次数为 0；业务/worker 自 07:23 起无 ERROR 或 traceback。worker 已接收 97 个事件、上传 6 个 blob，写入失败/冲突/丢弃/隔离均为 0，投影积压为 0，业务库 trace SQL 仍为 0。348 次公网探测中有 11 次切换期 502 和 1 次客户端 8 秒超时（未取得 HTTP 响应，无法仅据此归因服务端）；超时后约 8 分钟探测均为 200。
- 07:38–07:46 原生 iOS 生产验收：`1.0.20+31` 完成 SSO、三轮聊天、后台恢复、冷启动登录恢复、已有 1,347 轮会话的历史分页及五栏超管只读检查。验证会话 3 对消息，trace 提交/投影 125/125，28 次历史请求全部 200，业务 trace SQL 仍为 0。此前 SSO 失败已定位为模拟器把密码首字母改成大写，保持原始大小写即登录成功。详见 [移动验收记录](MOBILE_RELEASE_1_0_20_20260916.md)。
- **09:12 已全量开启录制**：按用户确认，保留 `TRAJECTORY_RECORDING_ENABLED=true`，清空 `TRAJECTORY_RECORD_USER_IDS`，依次重新创建 worker 和 backend；两次切换前活动执行租约均为 0。配置文件及运行中容器回读一致，后端实际录制开关检查覆盖现有 26/26 用户及未来新用户；管理员查看权限保持原值。只记录开启后产生的事件，不补录此前未录制的历史。
- 全量开启前配置备份位于 `/opt/openbox/backups/trace-all-users-20260916T011149Z/backend.env`（目录 0700、文件 0600）。worker / backend 均 healthy，worker 的 writer / db / spool / blob_store 均 true，公网返回 200；切换后即时检查入库失败、blob 上传失败、隔离文件和投影积压均为 0。业务库约 146 MB、trace 库约 18 MB。将这两项录制设置恢复为备份中的值，并在无活动执行时依次重新创建这两个服务，可恢复指定内部账号录制范围。
- 09:13 复核：录制范围内已有事件的用户数从 1 增至 2，会话从 2 增至 3，事件从 1,332 增至 1,335，确认原白名单外的新事件进入 trace；业务库 trace SQL 仍为 0。后端和 worker 自切换完成起无 ERROR 或 traceback，投影积压为 0。单次 CPU 采样 backend 为 9.25%、worker 为 85.19%（Docker 按一个核为 100%），仅用于记录当时状态，不代表并发性能结论。
- 本次是配置扩围与健康检查，尚未完成运行手册要求的等长 ≥60 分钟生产性能比较，不能作为 50 并发真实模型的容量证明。此前原生 iOS 功能验收与本次录制范围验证的含义不同。
- 运维：启用每分钟 metrics 和每日 03:30（上海时区）的业务/trace 数据库备份 timer。发布后两个备份已上传到私有 `bossip/backups/postgres/20260916/`，校验大小和 SHA-256，并在新建临时数据库中分别完整恢复 57/57、29/29 张表；检查结束只移除本次新建的临时数据库。原业务库 632 MB，迁移后约 145 MB；trace 库约 13 MB。业务库 trace SQL 计数为 0。
- **云监控配额待处理**：首轮 58 项指标的 3 次 RPC 均返回成功，但后续分钟任务报 `206: reach max time series num`。CLI 回读确认该账号只有 10 个已注册时间序列（含既有 `openbox_preflight`），未实现 58 项全覆盖。metrics timer 当前保留失败状态和重试，worker 本地 `/health`、`/metrics` 正常；不能把首次 200 当作云端完整验收。原因对应 [阿里云配额说明](https://help.aliyun.com/zh/document_detail/151210.html)。未开通付费产品、删除既有指标或扩大告警发送范围；需确定配额/监控产品方案后再完成云端验收。暂未启用自动镜像清理，也未改变现有 OSS 生命周期或告警联系人。
- 回滚须遵循 [gw2 runbook](../deploy/gw2/RUNBOOK.md#6-rollback)：旧镜像不认识新业务 revision，不能直接切回；先用新镜像降级到 `c7e9b1d3f5a7`，再恢复旧配置和镜像。降级仅重建空旧 trace 表；需要旧 trace 数据时使用上述完整备份，不能用发布后的日常业务备份恢复旧记录。恢复整个业务库前必须处理发布后的新增消息。

## 历史 AWS / 历史阿里云发布：2026-09-15 15:28 `20260915-main-73a311b`（backend + frontend，归零发布，M5 消息中心上线）

- 源码 `main@73a311b` 全量构建，两边同一 tag，**gw2 与 AWS 自此回到可追溯的 main sha**，此前 gw2 的三层叠加热修镜像（714a30b / 6f90252 / 6aee878+68bb0fa）全部已在 main 内。
  本次随 main 一起上线：PR [#36](https://github.com/arkstudio-ai/OpenBox/pull/36)（Seedance 选择器精简 + Fast 计费 + autopilot 高档改 `video-sd-1080p-pro`）、
  [#30](https://github.com/arkstudio-ai/OpenBox/pull/30) 消息中心全套（M5）、[#29](https://github.com/arkstudio-ai/OpenBox/pull/29) 删除边界、[#1](https://github.com/arkstudio-ai/OpenBox/pull/1) SEO 落地页、
  [#35](https://github.com/arkstudio-ai/OpenBox/pull/35) 历史分页后端与 nginx gzip、`0b99bf1`。移动端同日发 Android `1.0.19+30` 与 iOS `1.0.19 (30)`（已上传 TestFlight，待点出口合规；见 [MOBILE_RELEASE_1_0_19_20260915.md](MOBILE_RELEASE_1_0_19_20260915.md)）。
- 迁移：两边 `f6a8c0e2b4d6 → a1c2e3b4d5f6 → c7e9b1d3f5a7`（notifications 加 inbox 列，新建 announcements / topics），backend 启动自跑，gw2 21s / AWS 15s healthy。
- 运行时配置：两边 `config/openbox.json` 的 `video_generation.models` 从 5 条 Seedance 减为 3 条（Seedance 2.0 补 480p；下架 `seedance-2.0-480-fastⅠ`、`video-sd-720p-proⅠ`），
  备份 `backups/20260915-sdtrim-*/openbox.json.pre-sdtrim-*`。依据：5 条实测全通且成片同出火山 `doubao-seedance-2-0` 桶（见 DEVLOG 09-12 条）。
- 构建：EC2 `/opt/openbox/build-main` checkout `73a311b`，backend 41s（缓存）/ frontend 8min，`docker save|gzip -1` 落盘后 scp 到 gw2 `releases/20260915-main-73a311b/`，`sha256sum -c` 两边一致。
- 切换：AWS 先发作金丝雀（07:25Z，租约 0），验证迁移/模型表/计费后再发 gw2（07:27Z，守门时租约恰为 0，未打断任何回合）。各自先 backend 后 frontend；
  AWS 的 override 只钉 backend，前端靠 `.env` 的 `OPENBOX_IMAGE_TAG`，本次已同步改为新 tag（`.env.bak-20260915T*`）；gw2 的 override 两行都改。
  备份：gw2 `backups/20260915-main-73a311b/activation-20260915T072*Z/`（含 `preflight.dump` 173M，`pg_restore -l` 62 表）、AWS 同结构。
- 验证：公网 `/`、`/api/environment`、`/api/auth/logto/config` 200，`index.html` app-build 为新 tag，入口 JS `content-encoding: gzip`，`/api/inbox` 匿名 401；
  容器内 registry 3 条 / 高档 `video-sd-1080p-pro`@1080p / `doubao-seedance-2-0-fast-260128` 720p 5s 报价 2.40；切换后 5 分钟 969 个 200、无 traceback。
  AWS 启动时一条 `WUYING sandbox unreachable host.docker.internal:18001` 为隧道启动竞态，单次，隧道服务在跑。
- 分支治理（同日）：删除 31 个已合入的远端分支与本机 9 个工作树；远端只剩 `main`、`release/trajectory-rework`（andrew，未走 PR）、`codex/minimax-video-submit-fix`。
- 回滚：两边 override（AWS 另加 `.env`）改回 backend `20260914-history-6aee878-68bb0fa-on-6f90252` / frontend `20260914-history-6aee878-68bb0fa-on-961075e`（AWS 为 `20260912-videourl-961075e`），
  **须先 `alembic downgrade f6a8c0e2b4d6`**（旧镜像不认识新 revision），再 `up -d --no-deps backend` / `frontend`；`config/openbox.json` 按需恢复 pre-sdtrim 备份。

## 历史阿里云发布：2026-09-14 16:31 长会话读取完整历史 + 聊天记录按轮分页（backend + frontend 叠加镜像）

- 现象一：智能体每步用 `get_messages()` 读历史，默认只取最早 200 条。会话超过 200 条后模型看到的上下文冻结，看不到之后的工具结果、卡片回答和新消息：
  `session_7YBXNNJ7KGM2YPWK39MXAJZXCF` 的字幕样式卡被连问 6 次；12 个会话超过 200 条，冻结后共约 1,672 步、228 credits。
- 现象二：Web 与 App 打开会话和运行中每秒都从第 0 条全量下载历史。350 条消息的会话每次约 1.07 MB，App 80 分钟下载 2 GB；gw2 近 46 小时消息接口 10 GB；14:35 后端在此负载下 OOM。
- 修复（发布时均未合并）：PR [#34](https://github.com/arkstudio-ai/OpenBox/pull/34)（`6ab602e` 读取完整历史，`6aee878` 上下文卡死保护 `CONTEXT_STALLED`）；
  PR [#35](https://github.com/arkstudio-ai/OpenBox/pull/35)（`0c7fa14` `GET /session/{id}/history` 按轮分页，`dc0ceef` Web 最新 8 轮 + `after` 增量轮询 + 加载更早，`cab4357` 移动端同样改动，`68bb0fa` nginx gzip）。
  **移动端代码在 #35 中，本次未打包发版。**
- 后端：以线上 `20260914-video-dialogue-6f90252-on-961075e-714a30b` 为底，只叠加 `session/session.py`、`agent/loop.py`、`agent/context_stall.py`、`api/sessions.py`，在 gw2 本机构建
  `openbox-backend:20260914-history-6aee878-68bb0fa-on-6f90252`（`fd1052145726`，label `com.bossip.historyfix.commits=6aee878,68bb0fa`）。
  叠加前核对线上被替换的 3 个文件与 main 逐字节一致；镜像内 4 个文件 sha256 与清单一致；两分支合并后的后端单测 2265 项全过。
- 前端：以线上前端源码 `961075e` 加两个 PR 的前端补丁，本机 `vite build`（`VITE_BUILD_ID=20260914-history-6aee878-68bb0fa-on-961075e`），叠加到 `openbox-frontend-v2:20260912-videourl-961075e` 构建
  `openbox-frontend-v2:20260914-history-6aee878-68bb0fa-on-961075e`（`51d9703076a9`）。123 个文件 sha256 一致，`nginx -t` 通过；该源码树 tsc、i18n 通过，vitest 767/768（唯一失败是既有不稳定的 `WorkspaceLayout.isolation`）。
  main 上尚未发布的消息中心迁移与页面没有随本次上线。
- 传输：OSS `oss://bossip/_deploy-tmp/20260914-history-6aee878-68bb0fa/` 中转，包 SHA-256 `6e28d15c…`，构建后已删除；发布目录 `releases/20260914-history-6aee878-68bb0fa/`。
- gw2：16:21 首次守门检查到 1 个持有租约的运行（普通对话正在回复），顺延；16:27、16:28 两次为 0 后切换 backend，34s healthy，无迁移（仍 `f6a8c0e2b4d6`）。
  备份 `backups/20260914-history-6aee878-68bb0fa/activation-20260914T082835Z/`（配置、compose、原容器 inspect、`preflight.dump` 162M 经 `pg_restore -l` 校验）。
  容器内 `get_messages` 读到上述会话全部 348 条，`/history` 最新 8 轮 207 条。随后切换 frontend，12s healthy；postgres、redis 未动。
- 验证：公网 `/`、`/api/environment` 200，`index.html` app-build 为新 tag，入口 JS 返回 `Content-Encoding: gzip`；切换后后端无错误日志、nginx 无 5xx。
  尚未更新的 App 仍请求 `/message`，gzip 后平均 68 KB（此前两页分别约 773 KB、302 KB）。
- 待办：#34、#35 合并前，**从 main 全量构建会回退这两个修复**；移动端分页需发新版 App；运行中两端仍每秒拉一次会话状态；AWS 本次未发布。
- 回滚：gw2 override 的 backend 改回 `openbox-backend:20260914-video-dialogue-6f90252-on-961075e-714a30b`、frontend 改回 `openbox-frontend-v2:20260912-videourl-961075e`，
  分别 `docker compose up -d --no-deps backend` / `frontend`；无迁移，无需恢复数据库。

## 历史阿里云后端：2026-09-14 视频口播台词不再用 `@`（后端叠加镜像 + 14 台桌面技能）

- 现象：视频配音开头多念“艾特”。`video-production` 技能让 agent 把台词写成 `说出@<台词>`，提示词原样发给模型，模型把 `@` 念了出来：
  `session_7YBXH4R6PT5SD9YHJ2N3EPD519` 两段 STT 为“艾博南宁的姐妹…”“IPN 来银庄…”，同段改用 `口播台词：` 重生后正常。
  近 14 天 121/371 段提示词含 `@`，134 条转写中 4 条开头念出了 `@`。
- 修复 PR [#33](https://github.com/arkstudio-ai/OpenBox/pull/33)（`6f90252`，发布时未合并）：台词放在 `口播台词：` 后单独成行；`lint_prompt.py` 新增 `dialogue_at_sign`，
  单段落提示词里也能识别标签；SKILL.md、prompt-recipes、quality 同步修改。视频技能相关 91 项测试通过。
- 后端：以线上 `20260912-videourl-961075e-hotfix-714a30b` 为底，只叠加 4 个技能文件，在 gw2 本机构建
  `openbox-backend:20260914-video-dialogue-6f90252-on-961075e-714a30b`（`9564637b0747`，比底镜像只多一层 COPY，label `com.bossip.skillfix.commit=6f90252`）；
  镜像内技能目录 13 个文件的 sha256 与 `6f90252` 一致。
- gw2：首次切换尝试时守门检查到 2 个活动会话，顺延重试；11:45（北京时间）两次检查均为 0 后只切换 backend，22s healthy，无迁移（仍 `f6a8c0e2b4d6`）。
  frontend、postgres、redis 未动。备份 `backups/20260914-video-dialogue-6f90252-on-961075e-714a30b/activation-20260914T034541Z/`
  （配置、compose、原容器 inspect、`preflight.dump` 43M 经 `pg_restore -l` 校验）。容器内技能清单与 `6f90252` 一致，启动后无错误日志；
  公网 `/`、`/app`、`/api/environment`、`/api/auth/logto/config` 均 200。
- 桌面：技能的 references 与 scripts 由 agent 在云桌面 `/opt/openbox/skills/video-production` 读取和执行，后端发布不会更新它们。
  先于后端切换推送到生产库全部 14 台（12 台已分配 + 2 台 prewarm）：上传到 /tmp、解压并核对清单后整目录替换，14/14 清单一致；
  prewarm 002 实测带 `@` 的提示词报 `dialogue_at_sign`，`口播台词：` 写法通过。推送前 14 台的 SKILL.md 都停在 09-10 之前的版本，
  且缺 `references/compose-timeline.md`，本次一并补齐。
- 待办：金镜像 v3/v4 内仍是旧技能，新建桌面要重新推送或重做镜像；PR #33 合并后下次全量构建即可去掉叠加层。AWS 本次未发布。
- 回滚：gw2 override backend 改回 `20260912-videourl-961075e-hotfix-714a30b`，`up -d --no-deps backend`；桌面技能需要回退时，用 `origin/main` 的技能目录重新推送。

## 当前两边发布：2026-09-12 17:00 `20260912-videourl-961075e`（backend + frontend）；gw2 backend 为 `…-hotfix-714a30b`

- 源码 `main@961075e` = PR #32（ark 渠道视频解析器读 `metadata.url`）+ PR #31（设置页/控制台重排，前端）+ `872ae32` 会话轨迹监控（新迁移）。
  背景：09-10 注册表同步给 Seedance 加了 `wire_shape: metadata` 后，请求以自身模型名进自有 new-api 的火山直连渠道 120，
  其 `GET /v1/videos/{id}` 只在 `metadata.url` 给结果，ark 解析器不读 → 6 条已付费任务卡 `in_progress`（09-11 06:39Z–09-12 01:31Z）。
  09-12 08:15Z 先从 gw2 `openbox.json` 下架两条 ark Seedance 条目止血，本次发布时从备份原样加回。
- EC2 `/opt/openbox/build-main` 构建，`docker save|gzip`→scp 到 gw2 `releases/20260912-videourl-961075e/`，SHA-256 `fdcc5758…` 两边一致。
  AWS 08:56Z、gw2 08:57Z 各 backend→frontend 串行切换，backend 12s/18s healthy，frontend 12s；迁移 `e4f6a8b0c2d4 → f6a8c0e2b4d6` 两边自动跑完。
  备份 AWS `backups/20260912-videourl-961075e/activation-20260912T085554Z/`、gw2 `…/activation-20260912T085709Z/`（含 preflight.dump）。
- 新后端启动时 `video.recovery` 把 5 条卡住的 Seedance 任务直接落成 completed；09-11 06:39Z 那条火山链接已过期 → `transfer_failed`（HTTP 403）。
- **并发部署修正**：切换前 gw2 backend 实际是 `20260912-publish-risk-714a30b-on-19cfdeb`（08:21Z 发的热修，`714a30b` 属 PR #28，未入 main），
  被本次 main 部署顶掉。已按同样套路重建 `20260912-videourl-961075e-hotfix-714a30b`（`main@961075e` + cherry-pick `714a30b`，无冲突，
  `test_desktop_publish`+`test_video_production` 54 项通过，镜像 label `com.bossip.hotfix.base/commit`），09:02Z 仅换 gw2 backend，18s healthy。
  AWS 保持纯 `20260912-videourl-961075e`（此前也未带该热修）。PR #28 合并后下次全量构建即可去掉 hotfix 后缀。
- 公网 `/`、`/api/environment`、`/api/auth/logto/config` 200；`index.html` app-build 为 `20260912-videourl-961075e`。
- 回滚：gw2 override backend 改回 `20260912-publish-risk-714a30b-on-19cfdeb`、frontend `20260911-suggestion-scroll-617f77e`；
  AWS 两行改回 `20260911-takeover-fix-a5fa703`；均需先 `alembic downgrade e4f6a8b0c2d4`，再 `up -d --no-deps backend`/`frontend`。

## 当前阿里云后端：2026-09-11 后台通知状态竞态修复

- 本地 Docker 构建并发布 `openbox-backend:20260911-push-background-19cfdeb`；保留生产源码基线 `57830f8`，只修改通知发送前复核的延期处理，避免后台状态重复上报时永久取消通知。
- 24 项通知专项测试通过；453 个发布文件指纹验证通过，数据库版本未变，四服务 healthy，公网首页与 API 正常。只替换 backend。
- 真机跨品牌离线推送尚未验收：极光厂商通道当前为 0/8，本机没有各厂商配置；已确认当前账号此前绑定到模拟器，并停止模拟器 App 以便真机重登测试。
- [排查、修复、发布与待办](ANDROID_BACKGROUND_PUSH_20260911.md)，[发布证据](evidence/android-background-push-20260911.json)。AWS 本次未发布。

## 当前阿里云前端：2026-09-11 建议卡滚动修复（仅前端）

- 本机 Docker 构建并发布 `openbox-frontend-v2:20260911-suggestion-scroll-617f77e`，源码 `main@617f77e`，固定 Nginx 1.31.5。
- 建议卡固定在输入框上方，历史与卡片区域均可上下滚动；卡片和加载态使用全局主题样式。
- 备用端口验证通过后仅切换 frontend；backend 保持 `20260911-login-cookie-57830f8`，Postgres/Redis 容器未重建，四服务 healthy。
- 公网构建标识与静态资源指纹一致，首页、应用入口与 API 正常。单实例切换期间短暂 502 后恢复。
- 同源 Android `1.0.18+29` release APK 已打包为桌面 7z，沿用现有测试签名。
- [发布、校验和回滚记录](SUGGESTION_SCROLL_RELEASE_20260911.md)。AWS 本次未发布，下方两边前端记录在阿里云已被此版本替代。

## 当前两边后端：2026-09-11 14:38 `20260911-takeover-fix-a5fa703`（仅后端，修接管卡片）

- 源码 `main@a5fa703`（PR #27）。运营 09-11 实测验证码接管失败：`desktop_takeover` 每次报 `Question tools must be called directly, not inside a batch`，卡片从不出现。
  根因：`question.py` 的提问白名单只有 `{question, plan_enter, creator_context}`，`desktop_takeover` 用自己的 part 提问却不在其中，直接调用即被拒（该工具单测 mock 了 ask，未覆盖此闸）。
  三项失败（缺"打开云桌面接管"按钮、"拒绝"无效、模型退化成 `computer wait` 死循环）都是这一个根因的下游。
- 修复把白名单与 continuation 映射合并为 `QUESTION_TOOL_CONTINUATIONS` 并加入 `desktop_takeover`；回归测试走真实事务（打补丁前新测试失败、后通过）。
- EC2 构建 backend 镜像 `docker save|gzip`→scp 到 gw2（sha256 `824795eb…` 两边一致），gw2 与 AWS 各只换 backend：`up -d --no-deps backend`，gw2 18s / AWS 12s healthy。
  前端保持 `20260910-fe-928a228`，无迁移（仍 `e4f6a8b0c2d4`）。备份 `backups/20260911-takeover-fix-a5fa703/activation-20260911T0638{10,11}Z/`。
- 公网 `/`、`/api/auth/logto/config` 200；容器内 `question.py` 含 `desktop_takeover: "question"`。
- 回滚：override backend image 改回 `20260910-takeover-3db71bc`，`up -d --no-deps backend`。

## 当前两边前端：2026-09-10 22:39 `20260910-fe-928a228`（仅前端，为验证自动换新）

- 源码 `main@928a228`（与线上 `compact-loading-b3fa657` 同代码，仅 build id 不同），EC2 构建、scp 到 gw2，SHA-256 `347be307…` 两边一致。
- gw2 与 AWS 各只替换 frontend，12s healthy；备份 `backups/20260910-fe-928a228/activation-20260910T1439{37,39}Z/`。后端仍 `20260910-takeover-3db71bc`。
- 目的：让 PR #24 的"发布后旧页面自动换新"可以现在验证——发布前打开的页签（build id `b3fa657…`）在切回/聚焦后应自行换到 `20260910-fe-928a228`。
  发布后用浏览器实测：隐藏页签触发 focus 后自动刷新到新 id，无错误页。

## 当前两边发布：2026-09-10 风控/验证码接管（PR #25）+ 桌面运行时 20260910.2

- 22:33–22:35（北京时间）gw2 与 AWS 切到 `20260910-takeover-3db71bc`（backend + frontend），源码 `main@3db71bc`
  = `4a7a740`（andrew 的 admin-notifications，含 `b83ce59`/`1e3a0bf`，切换前线上正是这两个镜像）+ PR #25 合并 `a618840` + `RUNTIME_VERSION` 20260910.1→20260910.2。
  合并前：后端相关 531 项、前端 533 项、`flutter analyze` 无问题、`desktop_takeover_detail_test`/`question_dock_test` 35 项全过；失败项与既有基线一致。
- 无迁移（仍 `e4f6a8b0c2d4`）。gw2 backend 16s / frontend 12s healthy，切换时无活动会话；AWS 12s/12s。
  备份 gw2 `backups/20260910-takeover-3db71bc/activation-20260910T133330Z/`，AWS `…/activation-20260910T133252Z/`。
- **桌面运行时下发**：PR #25 改了 `container/dev-browser/{SKILL.md,src/client.ts}`，桌面 `--check` 只对本机 bundle 比对，必须 bump 版本才会重装。
  用合并后 checkout 的 `runtime_cloud_commands()` 生成 10 段脚本，云助手对生产库 14 台桌面（9 台已分配 + 5 台 prewarm，含 v4 镜像的 002）
  逐段逐台执行（`aliyun ecd run-command` 一次只能带一台，多台会报 InvalidDesktopId），22:38 起约 9 分钟，
  下发前全部 `20260910.1 ready`，下发后全部 `20260910.2 ready`；运营桌面上 SKILL.md 含 captcha 一节、client.ts 含 `detectChallenge`。
  驱动脚本见本次会话 scratchpad `fleet_push.py`。**金镜像 v4（`m-13pauczcu9swanxwn`）仍是 20260910.1**：新建桌面首次用浏览器时后端会自动修复到 .2，做 v5 时带上。
- 公网 `/`、`/api/auth/logto/config` 200，`index.html` 的 app-build 为 `20260910-takeover-3db71bc`。
- 回滚：override 两行 image 改回 `20260910-admin-notifications-b83ce59` / `20260910-admin-notifications-1e3a0bf`（gw2）；
  桌面运行时无需回退（老后端会自行修回其版本）。

## 当前两边发布：2026-09-10 运营问题三合一（发布链路 / 前端自动换新 / 禁画中画）

- 21:53–21:55（北京时间）**gw2 与 AWS 同时**切到 `20260910-ops-57e330b`（backend + frontend），源码 `main@57e330b`
  = `eda8b75`（andrew 20:38 发的 suggestion-loading）+ PR #23 发布链路修复 + PR #24 前端 build id 自动换新 + PR #26 禁画中画。
  EC2 `/opt/openbox/build-main` 构建，`scp`（`/root/.ssh/gw2ship`，21s）到 gw2 `releases/20260910-ops-57e330b/`，SHA-256
  两边核对一致（backend `e9a29f9b…`、frontend `0bbaffe7…`）。前端镜像以 `--build-arg VITE_BUILD_ID=20260910-ops-57e330b` 钉 id，
  公网 `index.html` 已带 `<meta name="app-build" content="20260910-ops-57e330b">`。
- gw2：无迁移（仍 `e4f6a8b0c2d4`），backend 16s healthy → frontend 12s healthy，串行切换；切换时无活动会话。
  备份 `/opt/openbox/backups/20260910-ops-57e330b/activation-20260910T125343Z/`（.env、backend.env、两份 compose、`preflight.dump` 55 张有数据表）。
  override 两行 image 与 `.env` 的 `OPENBOX_IMAGE_TAG` 均已改到本 tag（此前 .env 仍停在 `20260908-a5fix-7c891ee`）。
- AWS：从 `20260908-a5fix-7c891ee` 直接升到本 tag，启动时迁移 `b8e3f5a7c9d1 → e4f6a8b0c2d4` 自动跑完，backend 12s healthy；
  备份 `backups/20260910-ops-57e330b/activation-20260910T125313Z/`。AWS 未配移动推送与抖音键，属既有状态。
- 公网验证：`/`、`/index.html`、`/api/auth/logto/config` 均 200；镜像内 `desktop_script.py` 含 `DOM.setFileInputFiles`，技能目录含
  `douyin-desktop-publish`，前端 assets 含 `picture-in-picture 'none'`。
- **注意**：本次是前端首次带 build id，已打开的旧页签这一次仍要手动刷新一次；从下一次前端发布起才会自动换新。
- 回滚：override 两行 image 改回 `20260910-suggestion-loading-eda8b75`（gw2）/ `20260908-a5fix-7c891ee`（AWS，需先 `alembic downgrade b8e3f5a7c9d1`），
  `docker compose up -d --no-deps backend` 再 `frontend`。发布用的通用脚本见本次会话 scratchpad `deploy_common.sh`（备份→装载→改 override→
  backend 等 healthy→frontend 等 healthy→本地探测），未入库。

## 当前阿里云前端：2026-09-10 聊天下一步建议（仅前端，无迁移）

- 19:28:33–19:29:18（北京时间）frontend 发布 `20260910-suggestions-1c46bce`，源码 `1c46bce`。
  已合入 `fe-nav-profile`，保留线上导航并补齐建议展示；用户原对话刷新后输入框上方显示 3 条建议。
- 修正严格权限构建目录造成的静态资源 403；496 项前端测试、9 项 Chromium 建议回归、实际镜像
  nginx 回归通过；公网 106 个文件 SHA-256 匹配，浏览器无控制台错误。
- 后端维持 `20260910-mobile-push-0513dcb`，backend/postgres/redis 容器与运行配置未变，
  四服务 healthy；无迁移，数据库仍为 `e4f6a8b0c2d4`，推送密钥及其他配置保持原值。
- 单实例切换采样约 30.3 秒 502 后恢复，后续样本均 200；OSS 临时对象已清理。
  备份、镜像指纹、验收与回滚见 [完整发布记录](FRONTEND_SUGGESTIONS_DEPLOY_20260910.md)。

## 当前阿里云后端发布：2026-09-10 移动端通知

- 17:56（北京时间）后端已发布 `openbox-backend:20260910-mobile-push-0513dcb`，
  本地 Docker 构建 `linux/amd64`，基于 `main@0513dcb` 并保留下文登录指引的三处现网修复。
- 用户授权中断当时 3 条运行任务后完成切换。数据库备份、独立副本迁移预演通过，
  正式库从 `d2f4a6c8e0b2` 升至 `e4f6a8b0c2d4`，新增五张移动通知表。
- 极光与 APNs 使用本地凭据，新增六项推送环境变量及苹果私钥只读挂载；其余配置按键值
  校验一致。前端继续运行 `20260910-nav-3791e77`，frontend、postgres、redis 容器 ID 未变。
- 四服务 healthy，公网首页和环境 API 正常，匿名通知 API 返回 401；未做真机送达测试。
  切换期间 API 曾短暂返回 502，17:55:58 的采样已恢复 200。
- [完整发布与回滚记录](MOBILE_PUSH_DEPLOY_20260910.md)；
  [验收证据](evidence/mobile-push-deploy-20260910.json)。后续全量发布仍须保留三处登录指引修复。

## 当前阿里云基础镜像：2026-09-10 v4 制作与还原验证（默认新建配置尚未切换）

- 新镜像 `m-13pauczcu9swanxwn`，名称 `openbox-image-v4-40g-shanghai-20260910`，
  上海地域，40 GiB 系统盘，Linux Ubuntu 22.04.5；16:39（北京时间）状态为 `Available`。
  源机为未分配的 `bossip-sh-002`（`ecd-5pvbuskezql1d4h5m`），制作前置为 reserve，
  清理浏览器资料、工作区、实例凭据及主机密钥；使用 `DiskType=SYSTEM` 和
  `AutoCleanUserdata=true`。制作前完整镜像检查通过。
- 镜像内运行环境 `20260910.1`，dev-browser 已包含本页下节的登录指引修改。
  Python 3.10.12、Node v22.23.1、Chrome 151.0.7922.71；核心执行服务与技能文件
  和制作前源机一致。源机公共软件此前已与用户 e 正在使用的 012 核对一致。
- 用新镜像实际还原 002 并验证生产执行通道、Chrome CDP 和浏览器 relay，均通过。
  未连接云桌面客户端时没有 X 会话，与现有未分配备用机一致；本次验证的是生产支持的
  headless 模式，未实际连接客户端验证交互式 1920×1080 桌面，显示守护配置检查通过。
  还原后平台新生成的 SSH 身份在测试结束后清理；再次运行完整检查全部通过，
  1456 个基线包齐全，无用户文件、浏览器 Cookie 数据库或实例凭据残留。
- 16:54 将 002 恢复为 prewarm，云标签和数据库的镜像 ID 均为新镜像；备用池恢复
  5 台，已分配 9 台，用户 e 的执行通道仍为 up。本次没有新购桌面或重启后端。
- **全局 `WUYING_IMAGE_ID` 仍为 `m-ihn7zmzukytina8qj`（v3），尚未切换。**
  新镜像现已可供后续新建或重建使用；标准新建流程仍会先同步后端随包技能。
  下节三处源码修改已随本次代码提交纳入 main，后续全量后端构建可直接使用 main。
- [制作和验收证据](evidence/golden-image-v4-20260910.json)；服务器元数据与对应源码
  保存在 `/opt/openbox/releases/image-v4-20260910/`，原 v3 镜像保留。

## 当前阿里云发布：2026-09-10 登录限制移除（后端与 14 台云电脑）

- 用户确认对生产环境所有用户统一移除 dev-browser 和共用 `desktop_login` 中的三项
  指令限制：禁止自行打开登录页、代填密码或验证码、通过截图判断登录态；强制
  `status → open → probe` 顺序改为可独立使用的辅助操作。登录检测与身份归属代码未变。
- 15:59:33–16:00:00（北京时间）backend 切换至
  `openbox-backend:20260910-login-guidance-324366c2`，健康检查通过。基于现场运行的
  `20260910-autopilot-824b295` 追加 `tool/desktop_login.py`、dev-browser `SKILL.md` 和
  `sandbox/browser_runtime_repair.py` 三个文件，原文件哈希均与本地修改前版本一致。
  此为增量镜像，下次全量发布须包含这三处源码变更。
  镜像 ID `sha256:7ae71962406dc008d736db55b6e52aeba84402bc6acec22cea6e61192e922342`。
- 生产库内 14 台桌面全部同步技能源包并通过 `--check`，运行环境版本升至 `20260910.1`，
  确保旧镜像新建的桌面也会加载新技能。技能 SHA-256 全部为
  `44d2cbe460fdaedda326f41f21f9ed3b0950ef7a57bbef04155ba43ce8217cb2`。
  16:02 从生产后端经真实通道读取 9 台已分配桌面的 `/skills/dev-browser`，均返回新版；
  包含用户 e 的 `ecd-b9oizzx4rfhbsm1uh`，来源均为 builtin。
- 验证：技能格式校验通过；desktop_login_tool、browser_runtime、browser_runtime_repair
  共 **57 passed**；公网首页与 `/api/environment` 为 200。数据库仍为 `d2f4a6c8e0b2`，
  frontend `20260910-nav-3791e77`、postgres、redis 的容器 ID 未变，环境变量键值一致。
- 首次切换因按列表顺序比较环境变量而触发自动回滚；改为按键和值比较后重试通过，
  确认仅排列顺序变化。最终备份目录
  `/opt/openbox/backups/20260910-login-guidance-324366c2/activation-20260910T075933Z/`
  含经 `pg_restore -l` 验证的数据库备份、配置和实际运行环境快照；发布文件与源码补丁在
  `/opt/openbox/releases/20260910-login-guidance-324366c2/`。
  桌面备份与验证明细见 [发布证据](evidence/login-guidance-20260910.json)。
- 已有对话里加载过的旧技能文本仍属于历史上下文；重新加载技能或开启新对话即可使用新指引。
- 新增备用机默认使用 `m-ihn7zmzukytina8qj`（`openbox-image-v3-40g-shanghai`，
  阿里云状态 `Available`）；本次后端发布时未重建基础镜像，稍后的 v4 制作见上节。
  生产 `ensure_prewarm` 会先执行
  `verify_prewarm` → `ensure_desktop_browser_runtime`，更新至当前后端随包版本并校验，
  成功后才建立可分配的 prewarm 记录。手动绕过此流程克隆的桌面不能视为已更新。
- 16:10:08 复核时发现后续发布短暂切换到 `20260910-fixes-0351b90`，其运行环境仍为
  `20260909.2` 且技能源包为旧版；随后线上恢复到本节的登录指引镜像，容器启动时间
  16:10:43。16:13 再次通过线上代码检查全部 14 台（含 5 台备用），均为 `20260910.1`
  且 ready，检查期间后端版本稳定。后续发布必须纳入本节三处源码修改，防止再次覆盖。
  本次后端发布未新购桌面；稍后的 v4 制作使用已有备用机完成实际还原与通道验收，见上节。

## 当前默认模型：2026-09-10 Gemini 3.8 Flash

- AWS 开发环境与阿里云生产环境的默认模型均已改为 `Gemini 3.8 Flash`，菜单顺序统一为：
  `Gemini 3.8 Flash`、`GPT-5.6 Luna`、`DeepSeek V4 Pro`、`DeepSeek V4 Flash`、
  `Qwen3.8 Max`、`Qwen3.8 Flash`。MCP filter 仍使用 Luna，避免改变内部工具筛选行为。
- 自建 new-api 对外公开友好 ID `gemini-3.8-flash`，channel 116 映射到上游精确 ID
  `gemini-3.8-flash-high`；暂沿用 Gemini Flash 文本占位价 `ModelRatio=0.4`、
  `CompletionRatio=3`。OpenBox 价目表也将 3.8 暂映射到已核验的 3.7 Flash 档位。
- 两边 backend 均为 healthy；分别从 AWS 与 gw2 使用各自实际 provider 配置发起小请求，
  均返回 HTTP 200、模型 `gemini-3.8-flash`、内容 `OK`。new-api 日志对应记录为 token
  `openbox-shared`、channel 116，并确认发生了到 `gemini-3.8-flash-high` 的模型映射。
- AWS 变更前配置备份：
  `/opt/openbox/backups/20260910-gemini38-default/20260910080804/`；gw2 变更前配置与数据库备份：
  `/opt/openbox/backups/20260910-gemini38-default/20260910161023/`；gw-1 的 channel 116 与
  options 备份：`/opt/bossip/backups/newapi-gemini38-20260910160430/`。

## 历史阿里云状态：2026-09-10 16:08 F 修复发布后回滚到同事镜像（main 尚未包含同事的发布）

- 16:08:03–16:08:23（北京时间）gw2 backend 切换至 `20260910-fixes-0351b90`（`main@0351b90`，PR [#21](https://github.com/arkstudio-ai/OpenBox/pull/21) F 首轮验收修复，无迁移），
  healthy、容器内烟测通过（锁定校验拒绝 480p/换模型、预算自动预留、档位分辨率按能力表换算为 1080p 并给出 note、cron 默认时区 Asia/Shanghai）。
- **随即发现切换前线上跑的是同事的 `20260910-login-guidance-324366c2`（15:46 构建）与 frontend `20260910-nav-3791e77`，两者的源提交都不在 `origin/main`**
  （backend 提交本地/远端都找不到，是未推送分支；frontend 在 `origin/fe-nav-profile` 未合并）。main 不是线上超集，我的发布覆盖了同事的后端改动。
- 16:10:41–16:11:02 **回滚**：backend 改回 `openbox-backend:20260910-login-guidance-324366c2`（服务器上仍有该镜像），healthy，`alembic current` 仍 `d2f4a6c8e0b2`，公网采样 200；frontend 未动。
  镜像指纹对比：同事镜像相对 main 只差 `agent/loop.py`、`core/config.py`、`tool/desktop_login.py` 三个文件（他们的改动），且缺 main 上另一位同事已合的 `agent/suggestions*.py`——两边互不是超集。
- **后果**：PR #21 的 F 修复（工具层锁定/预算强制、中断处理、时区）已在 main 但**不在 gw2**。待同事把 `login-guidance` 分支推送并合入 main 后，从 main 重新构建发布即可（无迁移）。
- 备份 `/opt/openbox/backups/20260910-fixes-0351b90/activation-20260910T080755Z/`；镜像包 `releases/20260910-fixes-0351b90/`；OSS 中转对象已删。
- 教训（重申）：**发布前必须当场核对 `docker-compose.override.yml` 里的 image 源提交是否在 origin/main**，不能依赖几小时前的检查；不在就先停，找到分支合并后再发。

## 历史阿里云发布：2026-09-10 前端导航——新对话即主页、各中心可返回（仅前端，无迁移）

- 14:57:05–14:57:26（北京时间）gw2 frontend 切换至 `20260910-nav-3791e77`，源码为分支 `fe-nav-profile@3791e77`
  （PR [#20](https://github.com/arkstudio-ai/OpenBox/pull/20)，= `main@7b884b1` 合并进该分支后的提交；**PR 尚未合并**，
  线上前端是 main 的超集）。backend 保持 `20260910-autopilot-824b295`，postgres/redis 未动；无迁移。frontend 21 秒 healthy。
  **本次未部署 AWS。**
- 内容：侧栏第一行改回「新对话」（落当前选中项目），「新建项目」降为第二行；logo 可点回 `/app`；六个中心行进入时高亮；
  顶栏按路由识别页面（补技能中心、超管系统），主页显示「新对话 · 项目名」，所有中心页出「返回对话」
  （回最近打开且仍存在的会话，否则回 `/app`）；`/app` 的项目归属改为 URL → 侧栏当前项目 → 未归类，问候语显示项目名。
  规划见 `docs/FRONTEND_NAV_PROFILE_PLAN.md`。
- 本地 `git archive 3791e77` 干净导出，`docker build --platform linux/amd64 --build-arg NGINX_IMAGE=nginx:1.31.3-alpine frontend-v2/`
  （线上 nginx 1.31.3，基础镜像同版）。包 SHA-256 `3b78c895d0cb87fa204da7e6d5cabc4341470e5ca9ddc2b297169e351263188e`，
  image ID `sha256:e79db1de0a3ce7b9703a5cea4491c20fd2e6b360bcefd66e5599a6babf06b0e4`，服务器装载后一致。
  OSS 中转走 `oss://bossip/_deploy-tmp/<TAG>/`，**`aliyun ossutil` 的 cp / presign 必须带 `--region cn-shanghai`**
  （CLI 默认区是 cn-hangzhou，V4 签名带错区域会 403）；预签名 URL 只对 GET 有效，HEAD 会 403，探活用 `curl -r 0-0`。中转对象已删。
- 切换前本机 loopback 金丝雀：首页 200、hash 资源 200、不存在的资源 404、`/app/skills` 200、镜像内含新文案。
  切换前 0 个 busy 会话。备份 `/opt/openbox/backups/20260910-nav-3791e77/activation-20260910T065703Z/`
  （0700；`preflight.dump` 经 `pg_restore -l` 校验；配置、compose、`old_images.txt`）；镜像包在 `releases/20260910-nav-3791e77/`。
  只改 override 的 frontend image（`.bak-20260910T065703Z`）。
- 切换期间公网每秒采样 102 次，首页与 `/api/environment` 全部 200，本次未捕获断档（单实例替换仍不承诺零瞬断）。
  切换后公网 **106 个文件逐一 SHA-256 与镜像一致**，首页字节一致，SPA 路由 200、缺失资源 404、环境标识 `prod`；
  浏览器打开生产工作台顶栏显示「新对话 · 默认空间」，无控制台错误。Web `npm run check` 466 项通过。
- 回滚：override 的 frontend image 改回 `openbox-frontend-v2:20260910-trends-7959132`，`docker compose up -d --no-deps frontend`；无需恢复数据库。

## 历史阿里云发布：2026-09-10 自动营销 D 阶段——模版预算授权 + marketing-autopilot 技能（仅后端，含迁移）

- 14:46:46–14:47:05（北京时间）gw2 backend 切换至 `20260910-autopilot-824b295`，源码 `main@824b295`
  （PR [#17](https://github.com/arkstudio-ai/OpenBox/pull/17) D1/B4 + PR [#18](https://github.com/arkstudio-ai/OpenBox/pull/18) D2/D3/D4）。
  **含迁移** `d2f4a6c8e0b2`（`cron_jobs.template`），镜像内 `ScriptDirectory.get_heads()` 单 head 后才发；`alembic current` = `d2f4a6c8e0b2 (head)`。
  backend 19 秒 healthy；frontend 保持 `20260910-trends-7959132`；公网 5 组采样全 200。
- 内容：`AutopilotTemplate` 模版（预算上限/条数/三档模型/容差/发布方式/形态/黑名单）落 `cron_jobs.template` 并严格校验，执行器注入「模版参数（预算授权）」块；
  `autopilot_run` 工具（预算 reserve 超限即终止、judge_shot 按容差判定、report 读账单）；技能 `marketing-autopilot`（定时无卡 / 对话选档卡）；`references/recipes.md` 七种形态配方。
- 包 SHA-256 `0f7274903af1d5efd1083271e95ce3297cada6b9446c4e3d2ff336ad7d2e2624`，image ID `sha256:3e43b6629d418311b89357c92e767bdeddab627956a16d723bda2ab0f9f8bb74`，服务器装载后一致；OSS 中转对象已删。
  备份 `/opt/openbox/backups/20260910-autopilot-824b295/activation-20260910T064637Z/`（0700；`preflight.dump` 经 `pg_restore -l` 校验）。
- 容器内验收：38 个工具含 `autopilot_run`；7 个技能含 `marketing-autopilot`；`tiers` 三档参考价；`start` 由模版定 `wan3.0-video@720p`、可负担 1 条；
  `reserve 27` 允许、`reserve 9` 拒绝并给出终止说明；`report` 生成含预算到顶提示；`validate_template` 拒绝非法档位。
  **真实端到端一次自动营销运行（F）未做。**
- 回滚：`docker compose run --rm --no-deps --entrypoint alembic backend downgrade b8d0f2a4c6e8`，再把 override 的 backend image 改回
  `openbox-backend:20260910-publish2-2e44c01`，`up -d --no-deps backend`。降级只丢 `cron_jobs.template` 一列。

## 历史阿里云发布：2026-09-10 云电脑自动发布 desktop_publish（仅后端，含迁移；第一次尝试自动回滚）

- 01:23:12–01:23:32（北京时间）gw2 backend 切换至 `20260910-publish2-2e44c01`，源码 `main@2e44c01`
  （PR [#13](https://github.com/arkstudio-ai/OpenBox/pull/13) desktop_publish + PR [#14](https://github.com/arkstudio-ai/OpenBox/pull/14) 迁移 id 修正）。
  **含迁移** `b8d0f2a4c6e8`（`publish_jobs.details`、`platform_accounts.auto_publish_disabled_at/_reason`），`alembic current` = `b8d0f2a4c6e8 (head)`。
  frontend 保持 `20260910-trends-7959132`，postgres/redis 未动。backend 20 秒 healthy，公网 5 组采样全 200。
- **第一次尝试失败并自动回滚**（01:16:23–01:19:28，镜像 `20260910-publish-2334751`，`main@2334751`）：容器启动 `alembic upgrade head` 报
  `Revision a6c8e0f2b4d6 is present more than once` / 多 head——新迁移随手取的 id 与既有 `a6c8e0f2b4d6_media_gen_routing_dedupe.py` 重复。
  健康检查 3 分钟未过 → 脚本按预案回滚：镜像回 `20260910-trends-7959132`，库始终停在 `f2a4c6e8b0d3`（升级未执行，无 schema 变更），
  回滚期间约 3 分钟后端不可用。补救：改 id 为 `b8d0f2a4c6e8`，镜像内 `ScriptDirectory.get_heads()` 单 head 后再发；
  新增单测 `tests/unit/test_migration_heads.py`（PR [#15](https://github.com/arkstudio-ai/OpenBox/pull/15)）拦截重复 id / 多 head。
  **教训：新迁移发布前必须先看 `alembic heads`。**
- 内容：`desktop_publish` 工具 + `douyin-desktop-publish` 技能——用云电脑上已登录的创作者中心自动发布；mode 三层优先级（账号熔断 > 请求 > `desktop_publish.default_mode`）、
  每账号每日上限/最小间隔/发布时段、风控词熔断 + 站内通知 + 降级到投稿包；每次尝试记 `publish_jobs(platform=douyin_creator)`。
- 包 SHA-256 `f38fcd91e2d26f63115ba2929c2421f9f663e8603e0180891bcf05ecc393bb4a`，image ID 与本机一致（见 `releases/20260910-publish2-2e44c01/`）。
  两次尝试的 OSS 中转对象均已删除。备份 `/opt/openbox/backups/20260910-publish-2334751/activation-20260909T171616Z/` 与
  `/opt/openbox/backups/20260910-publish2-2e44c01/activation-20260909T172304Z/`（0700；`preflight.dump` 经 `pg_restore -l` 校验）。
- 容器内真机验收（管理员工作空间，走 action-server 路由）：`precheck` 正确判定登录 ok、`mode=auto`、01:24 不在发布时段 → `can_auto_publish=false`；
  `publish dry_run=true` 26.7 秒完成——把 14.4 秒 IMS 成片投递到云电脑、桌面 Chrome 填表（AI 声明、仅自己可见）、截图、暂存离开，记 `status=draft`；
  `status` 列出该记录。脚本级真机：两次「仅自己可见」真实发布成功（回读作品 id）、假验证码降级演练命中。
- 回滚：**先降迁移再换镜像**——`docker compose run --rm --no-deps --entrypoint alembic backend downgrade f2a4c6e8b0d3`，
  再把 override 的 backend image 改回 `openbox-backend:20260910-trends-7959132`，`up -d --no-deps backend`。降级只丢两列/一列附加字段。

## 历史阿里云发布：2026-09-10 热点采集工具 hot_trends（前后端，含迁移）

- 00:43:42–00:44:29（北京时间）gw2 backend → frontend 串行切换至 `20260910-trends-7959132`，源码 `main@7959132`
  （PR [#11](https://github.com/arkstudio-ai/OpenBox/pull/11) 合并提交）。**含迁移** `f2a4c6e8b0d3`（新表 `hot_trend_snapshots`、`hot_media_links`），
  容器启动时 `alembic upgrade head` 自动执行，切换后 `alembic current` = `f2a4c6e8b0d3 (head)`。backend 22 秒 healthy，frontend 23 秒 healthy。
- 内容：平台工具 `hot_trends`（热点宝 / 公开热榜双源、全体客户共享的按日快照、每源限流、按真实采集次数落账 `kind=hot_trends`）、
  `platforms/desktop/service.run_command_on_desktop` 抽出共用、`HotTrendsConfig`；前端账单页补 `hot_trends`/`video_analyze` 词条与「条数」。
- 本地 `git archive 7959132` 干净导出；backend `docker build --platform linux/amd64 -f backend/Dockerfile .`，
  frontend `docker build --platform linux/amd64 --build-arg NGINX_IMAGE=nginx:1.31.3-alpine frontend-v2/`。
  包 SHA-256 backend `6295fbb228e950e2b2f5462434c3c350357d058879dbb3d351527d8e67d9f53f`、frontend `970b68b0639ce19b388f7affd5b2d3b8eeca137ebe48c24734755c002575605a`；
  image ID backend `sha256:06cd321c7453c0502513636d01d7190951ca5f46113008816d010506594b2a62`、frontend `sha256:580dc567996fc23a4dcdff7f5779b7dd55f2b178645ce42ab8ed1f9bcbf480dc`，服务器装载后一致。OSS 中转对象已删。
- 切换前 0 个活动会话。备份 `/opt/openbox/backups/20260910-trends-7959132/activation-20260909T164327Z/`（0700；迁移前 `preflight.dump` 经 `pg_restore -l` 校验；配置、compose、`old_images.txt`）；
  镜像包在 `releases/20260910-trends-7959132/`。只改 override 两条 image。公网首页/API 5 组采样全 200，切换后无 traceback。
- 容器内真机验收（管理员工作空间云桌面）：`sources` 列出两源九榜；`list source=auto` 走热点宝视频总榜 24h，8.4 秒 40 条、`credits=0.2`；
  `list douhot 美食 72h` 8.3 秒 49 条；之后 `sources` 带出 38 个垂类；`resolve` 公开视频页 7.5 秒拿到 douyinvod 直链；`usage_events` 两条 `kind=hot_trends` shadow 0.20。
  已知：无云电脑/未绑热点宝的工作空间 `source=auto` 会落到公开热榜并需要自己的云电脑，尚不能直接读别人采好的热点宝快照（见计划 §7 A3 备注）。
- 回滚：**先降迁移再换镜像**——`docker compose run --rm --no-deps --entrypoint alembic backend downgrade e1f3a5b7c9d2`，
  再把 override 改回 backend `20260909-analyze3-076bf36` / frontend `20260909-direct-video-0a92fd8`，`up -d --no-deps` backend → frontend。
  两张新表只被 hot_trends 写入，降级丢弃的只是缓存。

## 历史阿里云发布：2026-09-10 video_analyze 私有桶预签名 + 重试清错（仅后端，两次）

- 00:00:03–00:00:21（北京时间）gw2 backend 切换至 `20260909-analyze3-076bf36`，源码 `main@076bf36`
  （PR [#10](https://github.com/arkstudio-ai/OpenBox/pull/10) 合并提交）；此前 23:54:56–23:55:12 已切过一版
  `20260909-analyze2-0509757`（`main@0509757`，PR [#9](https://github.com/arkstudio-ai/OpenBox/pull/9)）。
  两次都无迁移，`alembic current` 仍为 `e1f3a5b7c9d2`；frontend 保持 `20260909-direct-video-0a92fd8`，postgres/redis 未动。
- 起因：`20260909-analyze-d054271` 上线后在容器内用管理员真实云桌面跑 `video_analyze`，源为上次 IMS 成片的
  `https://bossip.oss-cn-shanghai.aliyuncs.com/assets/<user>/…mp4`，桌面 ffprobe 拿裸 URL 访问私有桶 → 403。
  PR #9：配置桶的 https / 内网 host / `oss://` 三种写法先鉴权（必须是本人 `assets/<user>/`）再 `presign_get`
  交给 ffmpeg，缓存键仍是未签名对象；桶内他人对象直接拒绝。PR #10：同源先失败后成功复用同一 `video_jobs` 行，
  完成时清掉旧 `error`，输出不再同时出现 `status=completed` 与 `error=`。
- 本地 `git archive` 干净导出，`docker build --platform linux/amd64 -f backend/Dockerfile .`。
  analyze2：包 SHA-256 `d59b7d064b05b6ec11a1a12c6d1e866fc28aba040a399ec7b3f2de8eb3e146b0`，image ID
  `sha256:4908f5821da20eec8f4bb724d8713a158d19a47cb974c0be1bd9c576e09e8d86`；
  analyze3：包 SHA-256 `1317af916029fa125ed29d4405e0cb07611ce9f4e504ed8b9700ba85aa3ce1a5`，image ID
  `sha256:43e6a682d769fa43874db656d8cd953a30feef60ad5710cdabe2e93bf14f2f75`；服务器装载后均与本机一致。
  OSS `_deploy-tmp/` 中转对象已全部删除。
- 两次切换前均 0 个活动会话。备份 `/opt/openbox/backups/20260909-analyze2-0509757/activation-20260909T155449Z/`、
  `/opt/openbox/backups/20260909-analyze3-076bf36/activation-20260909T155956Z/`（0700；`preflight.dump` 经 `pg_restore -l` 校验；
  配置、compose、`old_images.txt`）；镜像包在 `releases/<tag>/`。仅 override 的 backend image 改变。
- 真机验收（容器内构造 ToolContext，走管理员云桌面 sandbox）：14.4 秒成片抽 8 帧、转写 59 字、`gemini-3.7-flash` 拆解
  形式=口播、钩子/文案与原稿一致，耗时约 30 秒；`oss://` 与 https 写法命中同一缓存；`force=True` 新建任务且无 `error=` 行。
  注：临时 ToolContext 的 session 不存在，`UsageMeter.start` 返回 None，故 `credits=0.05` 只含转写；正式会话中视觉调用按
  `kind=video_analyze` 落账。公网首页/API 采样全 200，切换后无 traceback。
- 回滚：override 的 backend image 改回 `openbox-backend:20260909-analyze-d054271`（或再往前 `20260909-media-998219e`），
  `docker compose up -d --no-deps backend`；无需恢复数据库。

## 历史阿里云发布：2026-09-09 热点宝授权站点 + video_analyze 多模态拆解（仅后端）

- 23:37:16–23:37:35（北京时间）gw2 backend 切换至 `20260909-analyze-d054271`，源码 `main@d054271`
  （PR [#8](https://github.com/arkstudio-ai/OpenBox/pull/8) A1+B3 与 PR [#6](https://github.com/arkstudio-ai/OpenBox/pull/6) 首稿确认卡修复
  的合并提交）。无数据库迁移，`alembic current` 仍为 `e1f3a5b7c9d2`。backend 19 秒 healthy。frontend 保持同事发布的
  `20260909-direct-video-0a92fd8`（已核对在 main 上，本次 main 是线上超集），postgres/redis 未动。
- 内容：授权中心新增 `douyin_hot`（抖音热点宝，独立 OAuth 会话，cookie 域 `.douhot.douyin.com`，探针 `user_info` code==0，
  60 天不活跃 TTL）；新工具 `video_analyze`（抽帧 + 转写 → `openai/gemini-3.7-flash` 结构化拆解，缓存到 `video_jobs kind=analyze`，
  按 `video_analyze` 计量；帧数不足 `min_frames` 直接失败而不让模型臆测）；`video-production` skill 把口播长度校对提前到卡 1 之前。
- 本地 `git archive d054271` 干净导出，`docker build --platform linux/amd64 -f backend/Dockerfile .`；中转包 SHA-256
  `5ec10a254fb9ff6f95c254a7fcc661a964686ca8f90140ecaae9cab376b41cf8`，装载后 image ID
  `sha256:e658bd7a8d26d5457d9d6c32e1c98789f50f9296c4b7d5d4695e0b14a66a80ab` 与本机一致。OSS 中转对象已删，`_deploy-tmp/` 为空。
- 切换前 0 个活动会话。备份 `/opt/openbox/backups/20260909-analyze-d054271/activation-20260909T153708Z/`（0700；`preflight.dump`
  经 `pg_restore -l` 校验；配置、compose、`old_images.txt`）；镜像包在 `releases/20260909-analyze-d054271/`。仅 override 的 backend image 改变。
- 容器内验收：35 个工具，含 `video_analyze`、`video_compose`；`video_analysis` 配置 8 帧/720 宽/转写开；站点列表含 `douyin_hot`。
  用管理员云桌面对 bbdwxh_admin 工作区做 level-2 探针，热点宝状态 `bound`（19 个 cookie，会话 cookie 到期 2026-11-08，测试号
  `用户2087843173024`）。公网首页/API 4 组采样全 200，切换后无 traceback。
- 回滚：override 的 backend image 改回 `openbox-backend:20260909-media-998219e`，`docker compose up -d --no-deps backend`；无需恢复数据库。

## 历史阿里云发布：2026-09-09 独立视频附件交付的分段折叠（仅前端）

- 21:04:10–21:04:36（北京时间）gw2 frontend 发布 `20260909-direct-video-0a92fd8`，源码
  `main@0a92fd8` 已推送。修复 `video_generate → share_file → 最终答复` 没有 `video_final`
  标记时不折叠的问题；只对来源匹配且已完成的独立单段交付兜底，不把预览/失败/等待当成成片。
- 保留此前分段在成片上方、手动展开、缺失 chunk 恢复与 nginx DNS 修复。Web 457 项、Flutter
  173 项、Chromium 12 个流程通过。用户授权的真实 Chrome 历史会话刷新后默认折叠，
  桌面/390 px 窄屏手动操作与最终视频预览均通过，验收后恢复浏览器原尺寸。
  Flutter 源码已推送，本次未发布 Android/iOS 安装包。
- 本地干净导出 `git archive 0a92fd8` 构建 `linux/amd64`；镜像级回归、生产 loopback canary、
  前端运行时完整 env 一致性检查通过后仅切换 frontend。backend 保持 `20260909-media-998219e`，
  backend/postgres/redis 的容器与重启计数均未变，四服务 healthy；无迁移。仅 override 的
  frontend image 改变，其余生产配置哈希不变；AWS、Logto、无影云未修改。
- 镜像 ID `sha256:cfa579b5661d2a2fd53969976238b62b5b588dc4f884167b75537cf131ebc267`；
  包 SHA-256 `72a40990c25ef452eb1b500f603e43a5028773a913e17c5fbbcd6930c4208a13`。
  公网 104 个文件逐一匹配镜像，缓存/MIME/缺失资源/生产登录配置检查通过；OSS 临时包已删除。
- 备份 `/opt/openbox/backups/20260909-direct-video-0a92fd8/activation-20260909T130408Z/`，
  含已验证的数据库 dump、配置和激活报告；本地及 `releases/20260909-direct-video-0a92fd8/`
  的镜像包保留。回滚仅恢复前端 `20260909-ui2-4d2a578`，执行 `up -d --no-deps frontend`。
- 切换期间首页/API 各 107 次采样、10 次 502，约 10.8 秒后恢复且后续持续 200；
  详情及仓库已有移动端门禁问题见 [追加 QA 记录](VIDEO_LAYOUT_AND_FRONTEND_RECOVERY_QA_20260909.md)。

## 历史阿里云发布：2026-09-09 视频结果排版与前端资源恢复（仅前端）

- 20:35:34–20:35:59（北京时间）gw2 frontend 切换至 `20260909-ui2-4d2a578`，源码 `main@4d2a578`。
  backend 保持 `20260909-media-998219e`，backend/postgres/redis 容器和重启次数未变，四服务 healthy；无迁移。
  AWS、无影云桌面、Logto 配置均未改；Flutter 源码已推送，但本次没有发布手机安装包。
- Web 分段位于成片上方，仅实际最终视频到达后默认折叠，可手动展开；缺失 JS/CSS 返回 404 而非 SPA HTML，
  HTML no-store、hash 资源 immutable，动态模块错误限次自动刷新并提供手动恢复；nginx 定期重新解析 backend。
- `git archive 4d2a578` 干净导出，本机 `linux/amd64` 构建。最终 nginx 基础镜像固定为 `1.31.3-alpine`，
  与生产运行时环境一致。首次浮动 alpine 拉取到较新版，环境变量保护检查触发自动回滚；记录与旧镜像保留。
  第二次在替换前核对预计环境变量，并用 loopback 临时实例验证，再执行仅 frontend 的切换。
- 镜像 ID `sha256:4b31bd54c1b40efe8ff32473027bf56a419ece9141ef7da062afaca1589b1970`；中转包 SHA-256
  `895fd69949d70f632ef82145589ed4bb4fc534999d023c4892a04f27be39d5d6`。公网首页/静态文件 104 个与镜像逐个一致，
  缺失资源 404/no-store、生产环境/Logto、匿名 me 401 均通过；本次不以匿名检查代替用户登录后的端到端验收。
- 备份 `/opt/openbox/backups/20260909-ui2-4d2a578/activation-20260909T123532Z/`（0700），含已验证的数据库 dump、
  旧配置和 activation.json；镜像包保留在 `releases/20260909-ui2-4d2a578/`。仅 override 的 frontend image 改变。
  两次构建的 OSS 临时中转对象均已删除，镜像与备份保留。
  回滚只改回 `openbox-frontend-v2:20260909-media-998219e`，执行 `docker compose up -d --no-deps frontend`；无需恢复数据库。
- 最终切换 2 分钟采样：首页/API 各 109 次，其中 10 次 502、99 次 200；失败至恢复约 10.8 秒，之后持续正常。
  首次尝试及回滚还各有一次约 11 秒中断，不宣称零停机。完整测试、首次回滚与采样记录见
  [视频排版与前端恢复 QA](VIDEO_LAYOUT_AND_FRONTEND_RECOVERY_QA_20260909.md)。

## 历史阿里云发布：2026-09-09 图片/转写落账 + 账单页四类媒体事件（前后端）

- 20:18:29–20:19:11（北京时间）gw2 backend → frontend 串行切换至 `20260909-media-998219e`，源码 `main@998219e`
  （PR [#5](https://github.com/arkstudio-ai/OpenBox/pull/5) 合并提交）。无数据库迁移，`alembic current` 仍为 `e1f3a5b7c9d2`。
  backend 19 秒 healthy，frontend 23 秒 healthy；切换后公网首页与 `/api/environment` 连续 6 组采样全 200。
- 接替 `20260909-billing-6a193bd`；main 在两次发布之间无他人提交。`config/*`、`.env`、基础 compose 未改，只改 override 两条 image。
- 内容：`image_gen` 每次调用落账 `usage_events(kind=image_gen)`（按张，幂等键 `image:<part_id>`）；`video_transcribe` 完成时按
  `duration_ms` 落账 `kind=video_transcribe`；`rates.json` `media.image-gen` / `media.stt` 占位价；web 账单行媒体类型扩到四种。
  mobile 账单行同批改为按媒体量渲染，但 App 走独立发版，本次未发布。
- 本地 `git archive 998219e` 干净导出构建；中转包 SHA-256 backend `b323571a…de4a464c`、frontend `054b051f…edf385e2`；
  服务器装载后 image ID backend `sha256:29949b2c…369cc5a1`、frontend `sha256:a3dfef87…4676f19e` 与本机一致。OSS 中转对象已删。
- 切换前无运行中会话、无在途视频/转写任务。备份 `/opt/openbox/backups/20260909-media-998219e/activation-20260909T121821Z/`
  （0700；`preflight.dump` 经 `pg_restore -l` 校验；配置、compose、`old_images.txt`）；镜像包在 `releases/20260909-media-998219e/`。
- 容器内验收：34 个工具；四类报价函数 image 0.30 / stt 0.05 / wan3 720p 5s 3.00 / compose 14.4s 0.03；前端 bundle 含「图片生成」词条。
- 回滚：override 两条 image 改回 `20260909-billing-6a193bd`，backend → frontend 串行 `up -d --no-deps`。无迁移。

## 历史阿里云发布：2026-09-09 视频生成落账 + 账单页媒体事件（前后端）

- 19:52:25–19:53:07（北京时间）gw2 **backend → frontend 串行**切换至 `20260909-billing-6a193bd`，源码 `main@6a193bd`
  （PR [#4](https://github.com/arkstudio-ai/OpenBox/pull/4) 合并提交）。无数据库迁移，`alembic current` 仍为 `e1f3a5b7c9d2`。
  backend 19 秒 healthy，frontend 23 秒 healthy；切换后公网首页与 `/api/environment` 连续 6 组采样全部 200
  （切换瞬间的单实例断档窗口未被采样覆盖，不宣称零停机）。
- **接替的是同事的 `20260909-minimax-1bc6743`**（分支 `codex/minimax-video-submit-fix`，未直接合 main）。发布前逐文件核对：
  该分支的全部修复文件与 `main@6a193bd` 逐字节一致（main 上对应 `e4670f6`/`abc0c4d`），main 只多出本次计费与前端改动及文档，
  因此本次发布是线上代码的严格超集，MiniMax 修复未丢。`config/openbox.json` 未改（含同事写入的 MiniMax `size` 配置与 `video_compose` 段）。
- 内容：`video_generate estimate` 返回 `estimated_credits`；片段完成按申请时长落账 `usage_events(kind=video_generate)`；
  `rates.json` `media.video-gen` 价目（上游刊例成本价占位，运营改数即改售价）；账单页 `video_*` 事件显示时长/计费单位/档位。
- 本地 `git archive 6a193bd` 干净导出构建 `linux/amd64`；中转包 SHA-256 backend `89c11d47…f81f925e`、frontend `517ebd39…cfc781f5`；
  服务器装载后 image ID backend `sha256:d07db9d3…6328ec8`、frontend `sha256:a503afae…d5d75d` 与本机一致。OSS 中转对象已删。
- 切换前确认无运行中会话、无在途视频任务。备份 `/opt/openbox/backups/20260909-billing-6a193bd/activation-20260909T115217Z/`
  （0700；`preflight.dump` 经 `pg_restore -l` 校验；配置、compose、`old_images.txt`）；镜像包在 `releases/20260909-billing-6a193bd/`。
- 容器内验收：34 个工具含 `video_compose`；`quote_generation('wan3.0-video','720p',5)=3.00`、`quote_compose(720,1280,14.4)=0.03`；
  MiniMax `wire_shape=size`；前端 bundle `assets/billing-*.js` 含「视频合成」词条。
- 回滚：override 两条 image 改回 `openbox-backend:20260909-minimax-1bc6743` / `openbox-frontend-v2:20260909-admin-skills-d445b9f`
  （见 `old_images.txt`），backend → frontend 串行 `up -d --no-deps`。无迁移，不需恢复数据库。

## 历史阿里云发布：2026-09-09 video_compose（IMS 云端合成 + 合成计费）

- 18:31:16–18:31:34（北京时间）gw2 后端切换至 `20260909-compose-93a6e62`，源码 `feat/video-compose-ims@93a6e62`
  （基于 `main@ac0861c`，PR [#3](https://github.com/arkstudio-ai/OpenBox/pull/3)）；前端继续 `20260909-admin-skills-d445b9f`。
  **无数据库迁移**，`alembic current` 前后均为 `e1f3a5b7c9d2`。只重建 backend，18 秒 healthy。
- 内容：`video_compose` 平台原子工具（自有时间线 → IMS Timeline 编译层，六条规则）、IMS 客户端、补扫、
  合成计费（`rates.json` media 段，validate 报价 / enforce 余额门 / 成功后按实际时长落账 `usage_events.kind=video_compose`）、
  技能第 8 步双路径 + 第四张「合成确认」卡。详见 `docs/VIDEO_RENDER_ENGINE_SELECTION.md`。
- 配置：`config/openbox.json` 新增 `video_compose` 段（region 留空跟 `OSS_REGION=cn-shanghai`），其余
  `backend.env` / `.env` / 基础 compose 未改；只改 override 的 backend image。
- 本地以 `git archive 93a6e62` 干净导出、`docker build --platform linux/amd64 -f backend/Dockerfile .` 构建；
  中转包 SHA-256 `cbf52b043ddfc96904498e4302125b0199b3fa6a934d9b3c8bfc6c31909c3104`，服务器装载后
  image ID `sha256:930af19cd4ae6f08c60d8f30be43ad308f45c823db665b77b50c8bc6fef6b04d` 与本机一致。OSS 中转对象已删。
- 切换前确认无运行中会话、无在途视频任务。备份 `/opt/openbox/backups/20260909-compose-93a6e62/activation-20260909T103107Z/`
  （0700，含 `preflight.dump` 3.3 MB、经 `pg_restore -l` 校验、配置与 compose 文件、`old_image.txt`）；镜像包在
  `releases/20260909-compose-93a6e62/`。
- 容器内验收：34 个内置工具含 `video_compose`；`get_config().video_compose` 读到新段；OSS `bossip/cn-shanghai`；
  用只读 `GetMediaProducingJob` 查历史任务，IMS 自 gw2 可达。`/api/environment` 仍为 `prod`（角标）。
- 用户验收（18:47–18:58，账号 bbdwxh_admin）：两段 720p 生成与 STT 卡正常；合成前 `validate` 报 0.03 积分并出第四张
  「合成确认」卡；点「可以」后才提交，32 秒完成，成片卡与 `credits=0.03` 输出正确；账单新增 `video_compose` 0.03（shadow）。
  已知偏差：视频生成估价无金额（生成侧计费未做，另立任务）；首稿确认卡出现两次（待复现定性）。
- 回滚：override 的 backend image 改回 `openbox-backend:20260909-qwh-56ef0f8`（`old_image.txt`），恢复备份的
  `openbox.json`，`docker compose up -d --no-deps backend`。无迁移，不需恢复数据库。

## 当前阿里云发布：2026-09-09 QWH 云电脑恢复与页面持久化

- gw2 后端于 17:51:36–17:51:56 切换至 `20260909-qwh-56ef0f8`，源码 `main@56ef0f8`；前端继续使用 `20260909-admin-skills-d445b9f`。没有数据库迁移，AWS 开发环境未发布。
- 修复远程浏览器未连接时反复切换中继、页面名称只存内存、旧 5 GiB MemoryHigh 导致控制服务饥饿，以及后端镜像缺少桌面恢复源。
- 生产 14 台桌面运行时 `20260909.2` 全部通过云助手只读检查；QWH 的真实浏览器输入/点击、重连、重复回退 PID 不变、跨中继切换 target ID 保持一致均通过。手机实机打开仍待用户确认。
- 发布前保留数据库/配置和被中断会话记录；用户明确允许中断当时的视频会话后立即发布。四服务与应用配置验收见报告；旧镜像和桌面备份保留。
- 首次升级未保留全部旧内存别名，已按历史记录恢复 QWH 的三个关键页面；不能把它描述成所有旧别名无损迁移。后续迁移必须在运行时安装器停止旧中继前保存映射。
- 备份 `/opt/openbox/backups/20260909-qwh-recovery/`，镜像包 `/opt/openbox/releases/20260909-qwh-56ef0f8/`。详细因果、逐项验收及回滚限制见 [QWH 修复报告](QWH_BROWSER_RECOVERY_20260909.md)。

## 历史阿里云发布：2026-09-09 超管技能 CRUD 与虚拟机安装管理

- 14:25:30–14:26:33（北京时间）完成 gw2 后端 → 前端串行切换；源码
  `main@d445b9f`，统一镜像标签 `20260909-admin-skills-d445b9f`。仅部署阿里云应用，
  未部署 AWS、未发布手机安装包，未更改无影云桌面或本地开发配置。
- 新增管理端 Skill / MCP CRUD、回收站、ZIP 多选批量上传、批量删除与图标编辑；
  用户安装页区分历史流水和按桌面/用户手动扫描的实际安装，可安全卸载非内置项。
  业务边界与测试详情见 [技能管理验证说明](ADMIN_SKILL_MANAGEMENT_QA.md)。
- 本地以 `git archive d445b9f` 干净导出构建 `linux/amd64` 镜像；镜像内无本地
  `.env.*`、`openbox.json` 或运行时数据库。私有 OSS 中转包 SHA-256：
  `ddca06017c4b93706b42204cb6abf273f186d993477290dd8c7323765c70651b`。
  服务器装载后 image ID 与本机一致：backend
  `sha256:f2dd3724ea898c4b1345d6382cd0964c4844dbaa749f38b42baf240d4b4d5615`，
  frontend `sha256:8fd0be7f814d8cd20a6f0cbf15e0f1d24009bd20876f3180222006738e6f8696`。
- 数据库迁移 `d9e1f3a5b7c2 → e1f3a5b7c9d2`：创建 `skill_catalog_packages`，
  审计资源标识扩至 128。先在隔离副本验证升级/回退/再升级，46 张原有业务表的数据
  指纹不变；正式发布又在停写窗口核对同样的 46 张表，原有数据未被迁移改写。
- 切换前发现有新会话运行，未强行中断；等活动任务与运行租约释放后，设置 API / WS
  维护门禁、停止旧后端、做停写备份及迁移，再逐个启动新后端和前端。
- 只修改服务器 compose override 的两条 image。`.env`、基础 compose、
  `config/backend.env`、`config/openbox.json` SHA-256 不变，后端完整运行时环境变量
  前后一致：仍为 `prod`、生产 Logto、`per_user / per_desktop`、生产 relay / `18001`、
  `POOL_AUTO_PURCHASE=false`；未带入本地密码登录或开发桌面配置。
- 四服务 healthy、重启计数 0；postgres `98258cffb1f7`、redis `4c1a6fb5613a` 容器未变。
  公网首页及 100 个构建资源（共 101 个文件）均与镜像 SHA-256 相符；生产环境和
  Logto 配置正确，未登录管理接口为 401。容器内真实 ORM 只读读取目录/投稿/管理覆写
  通过；没有通过伪造登录或删除真实用户技能做上线验收。
- 最后一组公网采样 152 次：首页 151 次 200、1 次 502；API 106 次 200、45 次维护
  503、1 次 502。首个维护样本至恢复样本约 50.9 秒（14:25:31–14:26:22），此后恢复。
  前端仍是独占端口的单实例，替换时出现了一次短暂 502，不能声称零停机。
- 本轮发布复跑后端相关 186 项通过；前一轮前端 402 项、浏览器 12 个流程、独立
  PostgreSQL 管理接口 57 项均通过。Docker 前后端生产构建通过。
- 备份与报告在 `/opt/openbox/backups/20260909-admin-skills-d445b9f/`（0700），含
  `preflight.dump`、`stopped.dump`（均验证可列目录）、配置、迁移预演/激活/验收报告及
  公网采样/静态资源校验。停写 dump SHA-256 为
  `d9759f677f0bdc0c5af082954bf034f989cb3191bf8dc0e265b86629cddd6bf6`。
  镜像包保留在同名 `releases/` 目录，旧镜像保留；临时迁移副本和 OSS 中转对象已清理。
- 回滚注意：旧镜像启动迁移不认识 `e1f3a5b7c9d2`。一旦管理端写入包或删除标记，
  **不能直接 downgrade 删除新表，也不能无审查地让旧代码重新展示已删除条目**。
  发布脚本的自动回退仅限前端放流前、确认新表为空的维护窗口；后续回滚需停写备份、
  审查新数据与兼容性。前后端上一镜像均为 `20260909-ask-2183504`。

## 历史阿里云发布：2026-09-09 Ask 持久化与 Web 分页

- 10:34:38–10:35:20（北京时间）完成 gw2 后端 → 前端串行切换。统一镜像标签
  `20260909-ask-2183504`，源码 `main@2183504`。**本次未部署 AWS，未更新或重启云桌面，
  未发布 iOS / Android 安装包。**
- 发布前发现生产首页 `8b80e28` 尚未合入 main；以合并提交 `2183504` 保留已发布的
  落地页、SEO 和经营场景文案，同时包含 Ask 修复与已合入 main 的管理后台 / 技能商店。
  首页源码及静态 SEO 资源与原线上提交逐文件一致，没有随本次发布回退。
- 在本机 Docker 以 `linux/amd64` 构建，源码来自 `git archive` 干净导出，不从正在运行的
  本地工作目录复制配置。`334b8c1` 补齐后端 `.dockerignore` 的 `.env.*` 排除规则；
  镜像内确认无 `.env.wuying-dev`、`.env.local-ask`、本地 `openbox.json` 或运行时数据库。
  后端运行时只挂载服务器原有 `config/openbox.json` 和 secrets。
- 私有 OSS 中转包 SHA-256：
  `c1dc914e503bb10df2cda67f2b2ae39a83be312fa34b8438d1c602b5f2914c1f`；
  服务器校验后装载，本机与 gw2 image ID 完全相同：
  backend `sha256:2bcfb25a25973301d8b055203eea65324e1f8f31f03f5cf3d0838dd45c17b2d9`，
  frontend `sha256:1a3e7815afd79c5cda114abaaca51e1d9da38d086fb4b1ef096815cec594dbea`。
- 数据库从 `b8e3f5a7c9d1` 经技能商店迁移 `c8e0a2b4d6f1` 升至 Ask 迁移
  `d9e1f3a5b7c2`。先在同机隔离副本执行“升级 → 回退 → 再升级”，44 张原表行数
  以及所检查的用户、工作空间、项目、会话、消息、账单等关键数据指纹保持一致。
  正式切换先为 API / WebSocket 设置临时 503 维护门禁，停止唯一旧后端，再做停写备份、
  执行迁移、启动新后端，健康后才替换前端；新旧问答 worker 未混跑。
- 只更新 `docker-compose.override.yml` 的两条 image。`.env`、`config/backend.env`、
  `config/openbox.json`、基础 compose 的 SHA-256 前后完全一致。继续保持
  `APP_ENV=prod`、`WUYING_MODE=per_user`、`WUYING_ROUTING=per_desktop`、
  生产 relay `106.15.105.236` / `18001`、生产 Logto、`POOL_AUTO_PURCHASE=false`；
  没有带入本地开发桌面 / `18003`、本地密码登录配置或本地数据库。
- 四服务 healthy、重启计数 0；postgres `98258cffb1f7`、redis `4c1a6fb5613a` 容器 ID
  未变。验证时 53 个会话均 idle，无遗留 pending / running 的旧 question，没有伪造批准。
  公网首页与本地镜像字节一致，**99 个静态资源全部 SHA-256 一致**；生产环境标识、
  Logto 配置、OG / robots 通过，匿名问答 / Agent 配置入口均 401。
- 发布期间及之后共 90 次匿名采样：首页 90 次为 200；API 12 次为维护 503、78 次为
  200，首个维护样本至恢复样本约 26.6 秒，之后持续恢复。采样未捕获首页失败，
  但单实例前端替换不能因此宣称绝对零瞬断。
- 此次复跑 Web check 397 tests、Chromium 14 tests、Flutter 120 tests 及 locale
  逐字节对齐均通过；Web Docker build 通过，生产 npm 依赖审计无已报漏洞。
  没有登录其他用户的生产会话，也未把匿名健康检查当作真实用户 Ask 端到端测试。
- 备份与报告：`/opt/openbox/backups/20260909-ask-2183504/`（权限 0700），含旧配置、
  `preflight.dump`、停写后的 `stopped.dump`、`rehearsal.json`、`activation.json`、
  `verification.json`；两个 dump 均经 `pg_restore --list` 验证。镜像包保留在
  `/opt/openbox/releases/20260909-ask-2183504/`。临时迁移副本和 OSS 中转对象已清理，
  正式数据库、历史镜像与备份保留；本地开发服务继续运行。
- **回滚注意**：旧镜像不认识新迁移，不可直接改旧 tag 后运行旧启动迁移。
  发布时的自动回退仅允许在维护门禁内、无新持久化问答或新类型技能安装时执行；
  上线产生新数据后，须先停写、备份并审查兼容性，不能直接降级删除 checkpoint 表。
  原 backend `20260908-a5fix-7c891ee` / frontend `20260908-landing-8b80e28` 仍保留。

## 历史发布：2026-09-08 20:30 A5 验收回归修复（AWS + 阿里云 + 15 台桌面）

- AWS：backend + frontend `20260908-a5fix-7c891ee`（`main@7c891ee`）；gw2：backend 同 tag（override 的 backend 行已改，`.bak-<戳>` 留档），frontend 仍是队友钉的 `20260908-landing-8b80e28`。无迁移。
- 修什么：`GET /api/platforms` 默认只返回 OAuth 平台（云电脑站点需 `?kinds=oauth,desktop`），旧前端打开授权中心不再因 `capabilities.includes` 崩溃。
- 桌面：dev-browser 技能（含登录态前置段）改用 `sandbox.browser_runtime.runtime_cloud_commands()` 生成的分片安装脚本经云助手下发 15 台，桌面 `--check` 保持 `20260907.4 ready`。**禁止直接把 `container/dev-browser/**` 文件拷到桌面**：`--check` 会因与 `dev-browser-sources.json` 不一致而失败，后端随即走镜像内做不到的修复路径，模型看到"浏览器无法启动"。
- 详见 `docs/A5_DESKTOP_LOGIN_STATE.md` §7.6。

## 历史前端发布：2026-09-08 经营定位落地页与静态 SEO

- 两边 frontend 均为 `openbox-frontend-v2:20260908-landing-3f7f308`，源码为 PR #2 的
  `3f7f308`（= `origin/main@6ed65f3` + 落地页一提交，PR 发布时尚未合并）。EC2
  `/opt/openbox/build-main` 构建（镜像 ID `28d7e2114d51`），`docker save` 落盘后
  scp 到 gw2 装载，传输包 SHA-256
  `fdf77a5ce0ea8cf7e13044b6105d4f0701f7853010a043d19a2bfe0cdcb0080c`。
- 仅重建 frontend（`docker compose up -d --no-deps frontend`）；backend 两边仍为
  `20260907-d1-c51a24c`，无迁移，postgres/redis 未动。随本次一起发出的还有 main 上
  未发布的前端提交 `78700b8`（移动端授权中心与投稿）。
- **AWS 的 `docker-compose.override.yml` 现在也把 backend 钉在
  `openbox-backend:20260907-d1-c51a24c`**，与 gw2 同一约定：`.env` 的
  `OPENBOX_IMAGE_TAG` 只驱动 frontend，发 backend 必须改 override 的 `image:`。
- 内容：落地页 `/` 改为老板/经营团队定位（参考 PR #1 的 VI 与文案，PR #1 不合并）；
  `index.html` 补静态 title/description/canonical/OG/JSON-LD，新增 `og-image.png`、
  `apple-touch-icon.png`、`robots.txt`（屏蔽 /app、/api/、/login、/register、/invite/）；
  工作台空白页三条引导改为经营场景。
- 验收：gw2 公网 `https://ai.bossipai.com.cn/` 200，title 为「BossIP | 云端 AI 经营工作台」，
  `/og-image.png` 200 image/png，`/robots.txt` 200，`/api/environment` 仍为 `prod`；
  AWS 经令牌闸门同样 200，环境 `dev`。浏览器无控制台错误。
- 备份：gw2 `/opt/openbox/backups/20260908-landing-3f7f308/activation-<戳>/`、AWS 同路径
  （各含 `.env`、两份 compose）。回滚：`.env` 的 tag 改回 `20260907-d1-c51a24c` 后
  `docker compose up -d --no-deps frontend`，旧镜像仍在机上。

## 上一发布：2026-09-08 D1 浏览器调试监控（AWS + 阿里云 + 15 台桌面）

- 最终镜像 `20260907-d1-c51a24c`（源码 `main@c51a24c`），AWS 与阿里云 gw2 后端均已切换。前端自
  `2620fcd` 起无变化，之后的前端 tag 只是重打标签；gw2 前端容器仍跑 `2620fcd` 镜像（内容相同）。
  迁移新增 `b6d1e2f3a4b5`（`desktop_events` 表），两边库均已到该 head。
- 内容：探针分层（transport/connect/http/parse）、失败自动采集桌面诊断快照并在工具错误里引用
  `[diag:<id>]`、`desktop_events` 时间线、Fleet 页「诊断」抽屉、设置页浏览器不可用原因。
  详见 `docs/D1_ECD_BROWSER_DEBUG.md` §7 与 `docs/WUYING_SANDBOX.md`「Reading a broken desktop」。
- 桌面端：action server `2026.09.07-browser-diag-v1` 已下发 15 台（共享桌面 ecd-4zjxaq5g45dr5qr0i、
  gw2 的 9 台 assigned 重启生效、5 台 prewarm 只换文件，待分配时随通道安装启动）。
  文件经私有 OSS 预签名链接分发并校验 SHA-256，临时对象已删。**重启 action server 会连带杀掉
  它 cgroup 里的 Chrome/relay**（用户登录态在 profile 里不丢，页面状态丢），下一次浏览器使用自动重拉。
- 发布过程中被埋点当场抓到并修掉的三个问题（都在 `main`）：
  1. `cf5eb1d`：后端镜像只打包 `backend/`，`container/obx_diag.py` 不在镜像里 → 采集脚本改放
     `backend/sandbox/obx_diag.py`。
  2. `35707a8`：**所有历史镜像里都没有 `/container/dev-browser`**，镜像内的 runtime 修复路径
     （`runtime_install_script` / `ensure_desktop_browser_runtime`）从来跑不了，只是此前
     RUNTIME_VERSION 一直匹配没触发；`80fb70a` 升到 `.5` 后 gw2 两台桌面通道校验立刻循环失败
     （时间线里 `browser.runtime_check`/`runtime_repair` fail）。已退回 `20260907.4`，并让该路径报出
     明确错误。**根治需要把构建上下文改成仓库根目录，属于发布流程改动，未做。**
  3. `7d59c16` + `94b2a98`（`c51a24c` 再修采集器解析 Chrome 空格分隔的 argv）：共享桌面的 action server 自 8 月 31 日起带 `runner-isolation.conf`
     加固（无 CAP_SYS_PTRACE），重启后以 root 跑：`obx-x` 读不到 gnome-shell 的 environ 拿不到
     XAUTHORITY；且 `/tmp/obx-*.log` 属主仍是旧的 `sandbox` 用户，`fs.protected_regular=2` 让 root
     的 `>` 重定向失败并被吞进 /dev/null，Chrome/relay 根本没启动。`obx-x` 增加 xauth 文件回退，
     三个启动脚本先回收日志再重定向。修后共享桌面 `ensure_browser` 17s 成功。
- 备份：AWS `/opt/openbox/backups/20260907-d1-{2620fcd,35707a8,94b2a98,c51a24c}/<戳>/`，gw2
  `/opt/openbox/backups/20260907-d1-{2620fcd,94b2a98,c51a24c}/<戳>/`（含 pg_dump 与 override）。
- 回滚：改回 `.env`（AWS）/ `docker-compose.override.yml` 的 backend image（gw2）到
  `20260907-browser-selfheal-73ad1c9`，`docker compose up -d --no-deps backend`；迁移 `b6d1e2f3a4b5`
  只加表，旧代码不读它，无需降级。

## 当前阿里云发布：2026-09-07 dev-browser 平台修复

- 17:40（北京时间）阿里云 gw2 后端已切换至
  `openbox-backend:20260907-browser-1b5dbdd`，源码 `main@1b5dbdd`，运行时版本
  `20260907.3`。本机 Docker 构建 `linux/amd64`，私有 OSS 中转、校验 SHA-256
  后在服务器装载；未在阿里云服务器构建源码。
- 镜像 ID `sha256:9d57d3651229d9ba67b3b4372b27971f5ed85fd5a7fc02c8fcaa0219552d480f`，
  传输包 SHA-256 `3f28bee1ad8ac7d95736d66f4056e5ed22dd4f1195dc04ba550087d2e0c77b9c`。
  镜像检查通过，包含锁定运行时与 A5 的 `segno`，不包含本地 `skill_jobs.db`。
- 本次仅改 `docker-compose.override.yml` 的 backend image。frontend 保持
  `openbox-frontend-v2:20260907-a5p2-4667a8c`；frontend、postgres、redis 容器 ID
  未变，四服务 healthy，迁移仍为 `a5c0d1e2f3a4`，环境仍为 `prod`。
  `.env`、基础 compose、`config/backend.env`、`config/openbox.json` 均逐字节核对未变。
  **后续发布必须更新 backend 的 compose override，不能只修改 `.env` 的 tag。**
- 激活前的配置及经 `pg_restore --list` 校验的数据库备份位于
  `/opt/openbox/backups/20260907-browser-1b5dbdd/activation-20260907T094029Z/`，
  目录权限 `0700`。应用回滚可恢复其中的 compose override、仅重建 backend 并
  等待 healthy 后 reload Nginx；本次无迁移，不需要恢复数据库或用户浏览器数据。
  传输用临时 OSS 对象已删除，本地及服务器镜像包、历史镜像和备份保留。
- 发现另一类真实故障：桌面 `ecd-b9oizzx4rfhbsm1uh` 的 action service 原先
  `TasksMax=512`，`pids.events` 已记录 20 次触顶，Chrome 日志有与测试超时对应的
  `pthread_create: Resource temporarily unavailable`。Chrome/IBus/Node 的线程均计入
  上限；已在线提高至 2048，未重启 action service、未改变 6 GiB 的内存硬限制。
  原属性保存在该桌面的 `/opt/openbox/backups/browser-task-budget-4lvtcpmp/`。
  随后检测到该桌面 Chrome 已换为新进程，技能原样 `npx --no-install tsx` 的网页、
  中文输入、点击、快照全部通过；没有再对已恢复的新进程执行重复重启。
- 相同资源配置已接入版本化修复器及 bootstrap：持久化单独的资源 drop-in，在线
  修改不足的 live cgroup 限额，保留更高/无限的既有设置。只读检查不要求写锁或
  systemd D-Bus，兼容旧 action 容器。仅提高上限不能保证恢复已损坏的 renderer，
  此类浏览器仍需要单独确认后的备份重启，不能把端口通等同于页面操作通。
- 最终版本在未分配预备机的真实重启后，运行时 `20260907.3` 检查通过，开机服务
  `active / Result=success / ExecMainStatus=0`，持久化 TasksMax 为 2048。
  boot ID 为 `355f647c-33db-474b-9e19-040ade25b82a`；随后已归还预热池。
  没有重启任何已分配用户的云电脑。
- 本地 **197 项相关回归通过**，覆盖运行时、线程限额、启动/重启门禁、只读兼容、
  桌面激活、池、浏览器/拼音、租约、技能以及现有订阅/A5 功能。全量测试的旧夹具与
  私有模型配置失败仍单独记录在下文，不宣称全量测试通过。
- 旧机 `ecd-8zp47qagrsc95h67t` 还存在 `media.conf` 的 `TasksMax=512`；按 systemd
  的文件名顺序，它会覆盖早于自己的资源 drop-in，单独 `set-property` 也会在配置
  重载后回退。最终版本使用 `zz-openbox-browser-resources.conf`，保留原 media
  文件与内存设置；实际安装、重载后的只读检查及幂等执行均通过。
- 最终全量结果：**14/14** 台运行时 `20260907.3` 检查通过，开机检查均已启用。
  17:43 只读快照为 9 台 assigned、5 台 prewarm，激活记录 8 个 ready、1 个 suspended；
  预备机保留标记已清除，没有新增云电脑、账号或测试订单。
- **8/8** 个已激活账号经真实的租约及套餐权限检查，通过技能原样
  `npx --no-install tsx` 连接、公开网页访问、中文填入、按钮点击和无障碍快照。
  最终版本复测仍为 8/8，前后 Chrome CDP 标识相同，测试页全部关闭；
  包含验收期间刚从预热池分配的 `ecd-c4qndqrko3db7kjfz`。停用旧机只做管理员
  运行环境检查，未绕过订阅给它开通浏览器操作；其只读 action 环境也通过新版本检查。
- 生产域名首页请求成功，`/api/environment` 返回 `{"name":"prod"}`；最后复核四个
  服务均 healthy、后端源码标记 `1b5dbdd`。未接入图形桌面时的浏览器仍为无头模式，
  不会显示在 Web SDK 的桌面画面中；工具会明确告知，且不会为切换显示方式关闭会话。

## 平台修复机制：2026-09-07 dev-browser

- 同一修复器接入云电脑初始化、预热池验收、通道激活、开机前检查和浏览器首次使用；
  修复失败时不返回 Ready，保留原桌面供重试，不新增购买或重建。
- 固定 npm 锁文件，使用 `npm ci --ignore-scripts`，隔离 npm 配置、串行修复、暂存验证
  后切换；已健康的环境不重复安装。Chrome 仅放行自有专用 profile，不读取旧 worker
  登录信息；保留正在运行的浏览器及拼音环境。
- 未连接 Web SDK、尚无图形会话时，使用独立低权限用户的无头 Chrome。浏览器自动化
  与可见桌面可用性分别报告，不创建第二个 X 桌面，也不强制切换正在运行的浏览器。
- 已在未分配预热机 `ecd-0b7gj174mc6f23ctq` 上验证修复、幂等执行、真实网页访问、
  中文输入、点击、无障碍快照及一次真实重启后的恢复。测试期间从预热分配中保留该机，
  没有创建新账号、订单或额外云电脑。批量及应用发布结果见后续验收记录。
- 相关回归 **156 项通过**。全量测试仍存在数据库 readiness 测试夹具、旧工具上下文
  与私有视频模型配置的失败，隔离的原始 main 也能复现这些类别；不能称为全量测试通过。
- 黄金镜像制作脚本也增加相同运行时和开机检查。未从任何现有用户桌面创建新镜像；
  即使配置继续使用旧镜像，新建/重建实例也必须经过运行时修复和真实 CDP/relay 验收。

## 单桌面修复：2026-09-07 dev-browser 运行环境

- 仅修复目标桌面 `ecd-4y9s9igraz7hc58ea`，未重启云电脑、action server、隧道或
  gw2 应用容器，未改动套餐、订阅、数据库、前后端镜像和其他桌面。
- 旧 BossIP Chrome 启动包装脚本把 OpenBox profile 改写到旧 worker 的目录；该
  目录属于另一 Linux 用户且权限为 `0700`，Chrome 无法读写，退回默认目录后又被
  Chrome 151 的远程调试限制拦截。修复只放行当前用户自有、非符号链接的
  `$HOME/.config/obx-chrome`，不开放旧 worker 目录权限。
- 为缺失的 `node/npm/npx` 命令接入镜像已有 Node `22.23.1` 运行时。relay 依赖在
  独立临时目录安装，禁止安装脚本，校验 `tsx`、Playwright、Hono 后再放入正式目录；
  未升级系统 Node 或其他应用依赖。bootstrap 原先的 `npm install | tail` 会掩盖
  npm 不存在的错误，现改为调用可备份、失败即停止的修复脚本。
- 14:54（北京时间）在桌面租约内正常结束该用户的旧 Chrome，备份并复制其本人的
  默认 profile 到独立 OpenBox profile，再通过生产的 `ensure_browser` 启动。
  默认 profile 原目录保留，未读取/迁移旧 worker 的登录数据；未修改拼音相关代码。
- 14:56 实际运行技能所用 `npx --no-install tsx` 客户端：打开 Example Domain、
  中文填入、按钮点击、页面无障碍快照均通过，临时测试页已关闭。
  `9333/9222` 均仅监听 `127.0.0.1`，relay 返回 `chromeAvailable=true`，
  IBus 拼音引擎和候选面板进程存在，action server uptime 连续。
  本地运行时修复、浏览器、技能执行和桌面租约相关测试共 **37 项通过**。
- 回滚材料均留在该桌面，不在 gw2：
  `/opt/openbox/backups/browser-runtime-20260907T064920Z-kgjhva_r/` 保存旧 Chrome
  包装脚本；`browser-runtime-20260907T065222Z-x9v_sa4z/` 保存成功安装记录；
  `/opt/openbox/backups/browser-profile-20260907T065417Z-d_pts_yp/default-profile.tar.gz`
  保存浏览器原数据。目录权限为 `0700`。
- 此处是 14:56 单桌面修复的历史记录；后续平台修复将真源归并到
  `backend/sandbox/browser_runtime_repair.py`，见上方平台修复机制及后续验收记录。

## 历史配置：2026-09-07 切换 prod 环境标识

- 按用户确认，将阿里云 gw2 的 `/opt/openbox/config/backend.env` 中
  `APP_ENV=staging` 改为 `APP_ENV=prod`。公网 `/api/environment` 已返回
  `{"name":"prod"}`，浏览器刷新后不再显示“内测环境”角标。前端在页面会话中缓存
  环境值，已打开的页面需要刷新。后续发布应保留 `APP_ENV=prod`。
- 当时前后端镜像统一标签为 `20260907-subscription-129e758`，源码提交为
  `129e758`，包含订阅驱动的无影云自动开通及统一测试价格。本次仅修改环境标识，
  未重建镜像；专业版、旗舰版的月付和年付总价仍均为 **0.10 元**，免费版仍为 0 元。
  `BILLING_MODE=shadow`、访问控制、订阅、积分与桌面配置均未改动。
- 切换前的配置与数据库备份位于
  `/opt/openbox/backups/20260907-env-prod/activation-20260907T043314Z/`。
  12:33:15 至 12:33:36（北京时间）仅重建 backend，健康后 reload 前端 Nginx；
  frontend、postgres、redis 容器未重建，四个服务均 healthy，数据库 revision 仍为
  `a4b6c8d0e2f5`。仅回退本次配置时恢复该备份的 `config/backend.env`，再执行
  `docker compose up -d --no-deps backend`；等待 healthy 后 reload 前端 Nginx，
  不需要回退镜像或恢复数据库。

## 上一生产版本：2026-09-07 环境角标与 10:22 短暂 502 复盘

- 阿里云 gw2 当前统一标签为 `20260907-main-33edc66`，源码提交为
  `33edc66`（包含此前 `acbc1b2` 的视频模型强约束）。后端 image ID 为
  `sha256:7c912f8a019ad0e1a3949aa4fdfe6b23fe659982c05aed6b5fb7be370c11b665`，
  前端 image ID 为
  `sha256:b4ec35d1d7ad41e125c0fe6f8de279a4dc22035b98627568f430f4c265816854`；
  `/api/environment` 返回 `staging`。
- 10:22 发布时执行了整栈 `docker compose up -d`，唯一的 backend/frontend
  被同时替换。backend 创建于 10:22:02、启动于 10:22:14；frontend 创建于
  10:22:04、启动于 10:22:30。gw2 的 `:80` 在旧 frontend 停止与新 frontend
  启动之间没有可用容器，腾讯 Lighthouse 前置 Nginx 因 upstream 不可达短暂返回
  502。根因是**单实例 Compose 的发布断档**，不是应用持续崩溃、数据库故障或迁移失败。
- 10:24 后连续 12 轮公网首页与 `/api/auth/logto/config` 探测全部为 200；两个容器
  均为 healthy、`RestartCount=0`，会话、账单、舰队与 WebSocket 请求正常。数据库仍为
  `f3a5b7c9d1e4 (head)`，无需回滚。
- 本次发布没有留下独立的版本化激活备份；最近的有效备份仍是
  `/opt/openbox/backups/20260907-video-model-acbc1b2/activation-101224/`。后续发布必须先
  备份，再按下文“发布可用性要求”逐服务切换，禁止直接无差别重建整栈。

## 上一生产版本：2026-09-07 用户视频模型强约束

- 阿里云 gw2 已部署统一标签 `20260907-video-model-acbc1b2`，源码提交为
  `acbc1b2`。后端 `linux/amd64` 镜像 ID 为
  `sha256:14d53bf01a2e21ccb87fc86b293dea0e0bef6dd9cb970236843ba6def7035300`；
  前端没有代码变化，沿用上一版 image ID
  `sha256:d787f253315811ad34b272fcd0e6a889380e7a15cdc4dcc3927465bf9b001364`
  并只追加统一标签。
- 修复生产实锤的静默换模型：会话已选 `MiniMax-H3 / 720p`，Agent 却显式用
  `doubao-seedance-2-0-260128 / 1080p` 报价并付费提交。现在
  `sessions.video_model/video_resolution` 是工具层强约束；Agent 参数不一致会在任何
  provider 请求和扣费前拒绝，省略参数则精确继承用户选择。工具 Schema、实际视频
  SKILL、model-guide 和 C5 偏差记录同步更新。
- 生产零费用复测直接复用原事故会话：豆包覆盖请求返回 `VideoRequestError`，省略
  参数解析为 `MiniMax-H3 / 720p`。新增 4 项强约束测试、视频选择存储测试及舰队相关
  12 项测试通过；整套测试剩余的 5 项私有视频配置基线失败与上一版本记录一致，WS
  套件顺序污染项单独重跑通过。
- Logto 用户 `andrewwang`（`01M1PC7RCXXJWQFZZX2HVCCY2H`）的 OpenBox 全局角色
  已从 `user` 提升为 `admin`，默认空间角色仍为 `owner`。舰队权限读取 OpenBox access
  JWT，不读取 Logto 控制台角色；需刷新 token 或重新登录，旧 access token 最长 15
  分钟失效。
- 本次没有数据库迁移，发布后仍为 `f3a5b7c9d1e4 (head)`；四个 compose 服务均
  healthy，公网首页与 Logto config 为 200，匿名舰队接口为 401。有效备份在
  `/opt/openbox/backups/20260907-video-model-acbc1b2/activation-101224/`，数据库 dump
  SHA-256 为
  `f73c41084a2a3664b74d111fad95d2450171d29dbfe4d9f683a48336a66334cb`；
  回滚标签为 `20260907-a3-1c242da`。

## 上一生产版本：2026-09-07 舰队页显示实时 ECD 绑定用户

- 阿里云 gw2 已部署统一标签 `20260907-a3-1c242da`，源码提交为
  `1c242da`。后端镜像 ID 为
  `sha256:a0ecd1a9a7d0b5fc880366665c5b46f8606e5b6818bf6d222024b7c732294a3c`，
  前端镜像 ID 为
  `sha256:d787f253315811ad34b272fcd0e6a889380e7a15cdc4dcc3927465bf9b001364`。
- `/admin/fleet` 的桌面表新增“ECD 绑定用户”：绑定关系实时读取 ECD
  entitlement，用户名优先关联 OpenBox workspace 所属用户，外部账号回退到 ECD
  EndUser 昵称；无法关联时保留 EndUser ID。ECD 读取失败显示“未知”，不会把 DB
  历史字段冒充实时状态。
- 本次没有数据库迁移，发布后仍为 `f3a5b7c9d1e4 (head)`。相关后端 12 项测试、
  前端 206 项测试及 i18n/lint/typecheck 通过。生产真实管理员请求返回 200，20 条
  桌面记录中当前 2 个 ECD 绑定均成功解析出用户名；匿名舰队接口仍返回 401，四个
  compose 服务均 healthy。
- 有效发布备份在
  `/opt/openbox/backups/20260907-a3-1c242da/activation-094023/`，数据库 dump
  SHA-256 为
  `45892477e6be04e0e4b34eb4dd721946178c89f0334d6c847cb81c57e2d7f543`；
  回滚标签为 `20260907-main-61227cc`。首次宿主机校验工具缺失产生的未完成备份已
  改名为 `incomplete-093956`，不得用于回滚。

## 上一生产版本：2026-09-06 Logto 完整退出修复

- 阿里云生产统一标签已更新为
  `20260906-logto-logout3-3586742`。后端镜像 ID 为
  `sha256:f27f1ba00de0491623eaacd830cbe6dd1a1b2cbfb21649db797b1d250f590114`，
  前端镜像 ID 为
  `sha256:ed042053905cf18749e659158ac5c964e1b8791225702eee4da3914b02b8f0d7`；
  均为本地构建的 `linux/amd64` 镜像。
- 根因不是 Logto 控制台缺少回调地址，而是 Web 点击退出时先清 Zustand 并渲染
  `/login`，自动 SSO 入口在 Logto end-session 完成前又发起 authorize，形成竞态并
  把同一账号重新登录。对照 `workspace/bossip` 后改为一次完整页面导航到
  `GET /api/auth/logto/logout`：后端在同一个 302 响应中撤销/删除 OpenBox refresh
  Cookie，再跳 Logto `{issuer}/session/end`；前端不再提前渲染登录页。
- Web authorize 使用 `prompt=login consent`：`login` 防止持久浏览器残留 SSO Cookie
  静默恢复刚退出的账号，`consent` 保留 `offline_access` 所需语义。移动端在
  2026-09-08 Android 实测后改为 `prompt=consent`；其 SDK 已启用 ephemeral Custom
  Tab，退出还会调用 `signOut(postLogoutRedirectUri)`，并在失败路径强制删除 SDK 的
  access/refresh/ID token。移动端强制 `login` 会在当前生产 Logto 上卡进
  `/oidc/session/end/confirm` 的空白 `Submitting Callback` 页。
- 自动验证：Web i18n/lint/typecheck 与 31 个测试文件、206 项测试通过（lint 只有
  24 条既有 warning）；移动端 locale 逐字节门禁、`flutter analyze`、26 项测试通过；
  后端认证相关 29 项测试通过。Android release APK 和 iOS no-codesign release 均
  已重新构建。
- 生产验证：四个容器 healthy，首页与 Logto config 均为 200，退出路由为 302 且
  同时返回 `refresh_token Max-Age=0` 和 Logto end-session Location；Web 生产静态包含
  `login consent`。真实 Chrome 先在同一退出实现中从 `andrewwang` 点击登出并稳定
  回首页；最终标签部署后再点击登录，停在 Logto“登录你的账号”页，不再静默回到
  原账号。
- 本次没有数据库迁移，发布前后均为 `f3a5b7c9d1e4 (head)`。最终备份在
  `/opt/openbox/backups/20260906-logto-logout3-3586742/activation-233415/`，数据库
  dump 的 SHA-256 校验已通过；回滚标签为
  `20260906-logto-logout2-38ef802`。中间标签
  `20260906-logto-logout-c5c86bf` 仍有 SPA 自动登录竞态，不能作为后续基线；
  `20260906-logto-logout2-38ef802` 已解决退出问题，但授权 prompt 尚未合并
  `consent`，仅用作紧急回滚。三个批次的 OSS 中转对象已全部删除；本地临时镜像
  压缩包已移入废纸篓，服务器上的镜像与版本化备份继续保留。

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

- 15/15 台（含共享桌面与 prewarm）`/opt/openbox/skills/{video-production,douyin-publish}` 已同步到 `origin/main` 版本；旧目录备份在各桌面 `/opt/openbox/backups/`。下发方式见 `docs/A5_AUTHORIZATION_CENTER.md` §9.5。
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

#### 动作模板规格兼容性

**只要带音色、多段或保留原声的版本已入库，就不能回到旧镜像。** 这个限制适用于已下架版本。
旧版（如 `6dc6231d`）会拒绝新版规格，作者列表、审核列表和已选模板会话可能返回 409。
旧版还缺少私有音色的按名下发、托管缓存恢复和直接对象键读取保护，对商家录音也会继续签发可被覆盖的上传对象。
清空规格或下架模板都无法撤销已保存的会话、任务和私有素材。

##### 准备兼容回退镜像

在发布前从候选版本建立兼容回退提交，保留当前已入库规格的读取能力、任务恢复、私有素材过滤和迁移链。
E（音色）的镜像须支持原声白模、音色引用和私有录音快照。D（分段）上线后，还须支持分段草稿、批次和人工核验入口。
F（保留原声）上线后，还须支持原声音轨窗口、混音恢复和对应私有缓存。按已上线功能选择匹配的前端。
从干净的 checkout 构建并记录镜像 ID、源码提交和导出文件校验和。

```bash
set -e
rollback_sha="$(git rev-parse HEAD)"
test -z "$(git status --porcelain)"
rollback_image="openbox-backend:motion-rollback-$(git rev-parse --short HEAD)"
docker build --platform linux/amd64 \
  --label "org.opencontainers.image.revision=$rollback_sha" \
  -f backend/Dockerfile -t "$rollback_image" .
docker image inspect --format '{{.Id}} {{.Config.Labels}}' "$rollback_image"
docker save "$rollback_image" -o motion-rollback.tar
sha256sum motion-rollback.tar
```

用独立的 Compose 项目、PostgreSQL 副本、Redis 和隔离的 OSS 测试对象演练兼容回退。
在副本运行镜像中的 `alembic heads`、`alembic current` 和启动过程的 `alembic upgrade head`。
确认单头、已有修订均能识别、`md04a2b3c4d5` 在迁移链上，且两个软删除列和数据仍在。
禁止对正式库运行 downgrade 来迁就旧镜像。该迁移降级会删掉两张表的 `deleted_at` 并丢失软删除记录。
同时核对 `/health`、作者与审核列表、含已上线规格的详情、已有草稿和会话，以及在途任务恢复。
D 或更高版本须额外核对人工核验。用桩验证待派发和原任务恢复的调用次数，并用普通工作区走按名下发、缓存、分析和合成，确认私有音色拒绝读取。
在副本复刻发布环境的 `OPENBOX_H3_QUEUE_ENABLED` 和 `OPENBOX_MANAGED_CACHE`，按后端设置分别核对队列和托管缓存行为。

##### 暂停动作模板入口

在已批准的维护窗口，将每个承接动作模板请求的后端实例的 `config/backend.env` 中
`OPENBOX_MOTION_ADMISSIONS_PAUSED` 设为 `1`。按正常后端切换流程重新创建容器使环境生效。
gw2 的 Compose 单后端示例如下。后端切换仍有正常的服务切换窗口，前端可以保持运行。

```bash
cd /opt/openbox
docker compose up -d --no-deps backend
docker compose exec -T backend python -c 'from light.motion_admissions import paused; assert paused()'
docker compose ps backend
```

核对所有后端实例的开关和健康状态。在隔离环境演练工坊新建、编辑、重开、送审和上架，新白模、样片、规则起草和转写，以及商家选模板、改编确认、录音上传和提交成片。
新请求应返回 `MOTION_ADMISSIONS_PAUSED`，普通视频应可提交。用原请求重查已受理的作业仍可取回回执。
已受理的任务可以对账、完成或取消，已待派发的任务仍由原消费者处理。只有开始准备图片的样片等到恢复开关后才继续付费步骤。
暂停期间独立运维命令应在同样设置 `OPENBOX_MOTION_ADMISSIONS_PAUSED=1` 的进程内运行，`import_motion_template.py --apply` 会拒绝写入。
已经签发的 OSS PUT 地址仍可向原对象写字节，动作会话内的上传完成登记和材料选用会被拦截。暂停窗口内冻结外部 OSS 管理写入。
保留当前消费者直到完成在途任务盘点。生成最终快照前停止会改变快照的后端和队列写入进程，锁定当前运维导入窗口，再从同一个一致性副本导出和验收。恢复时只启动一套消费者。

保存数据库快照，并在隔离副本中盘点动作版本、草稿、会话和任务。导出文件可能含私有素材路径，
放在权限受限的目录中。以下查询使用副本连接。

```bash
umask 077
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -v ON_ERROR_STOP=1 -c \
  "SELECT json_build_object('id', id, 'status', status, 'video_spec', video_spec, 'motion_spec', motion_spec)
   FROM media_template_editions WHERE video_spec->>'mode' = 'motion' ORDER BY id" > motion-editions.jsonl
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -v ON_ERROR_STOP=1 -c \
  "WITH pins AS (
     SELECT id, light_production->'media_template' AS live,
                light_production #> '{_mobile_draft,baseline,media_template}' AS baseline
     FROM sessions WHERE NOT is_deleted
   ), motion AS (
     SELECT pins.id,
       CASE WHEN live->'video_spec'->>'mode' = 'motion' OR live::jsonb ? 'motion_spec'
                  OR e.video_spec->>'mode' = 'motion' THEN live END AS pin,
       CASE WHEN baseline->'video_spec'->>'mode' = 'motion' OR baseline::jsonb ? 'motion_spec'
                  OR b.video_spec->>'mode' = 'motion' THEN baseline END AS draft_pin
     FROM pins
     LEFT JOIN media_template_editions e ON e.id = live->>'id'
     LEFT JOIN media_template_editions b ON b.id = baseline->>'id'
   ) SELECT json_build_object('id', id, 'pin', pin, 'draft_pin', draft_pin)
     FROM motion WHERE pin IS NOT NULL OR draft_pin IS NOT NULL ORDER BY id" > motion-session-pins.jsonl
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -v ON_ERROR_STOP=1 -c \
  "SELECT json_build_object('id', id, 'edition_id', edition_id, 'revision', revision,
                            'deleted_at', deleted_at, 'data', data)
   FROM motion_workshops ORDER BY id" > motion-workshops.jsonl
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -v ON_ERROR_STOP=1 -c \
  "SELECT json_build_object('id', id, 'session_id', session_id, 'status', status, 'model', model,
                            'provider_task_id', provider_task_id, 'output_asset_id', output_asset_id,
                            'request_data', request_data, 'result_data', result_data,
                            'batch_uses_original_soundtrack', EXISTS (
                              SELECT 1 FROM sessions s WHERE s.id = video_jobs.session_id AND NOT s.is_deleted
                                AND s.light_production #>> '{run,job_prefix}' = video_jobs.request_data->>'motion_batch'
                                AND s.light_production #>> '{media_template,motion_spec,use_original_soundtrack}' = 'true'
                            ))
   FROM video_jobs
   WHERE request_data::jsonb ?| ARRAY['motion_batch','motion_queue_approval','motion_soundtrack','motion_approval_hash']
      OR result_data::jsonb ?| ARRAY['motion_failure','soundtrack_processing','soundtrack_fallback','clip_review']
      OR session_id IN (SELECT session_id FROM motion_workshops)
      OR session_id IN (SELECT id FROM sessions WHERE light_production->'media_template'->'video_spec'->>'mode' = 'motion')
   ORDER BY id" > motion-jobs.jsonl
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -v ON_ERROR_STOP=1 -c \
  "SELECT json_build_object('id', id, 'user_id', user_id, 'workspace_id', workspace_id, 'session_id', session_id,
                            'oss_key', oss_key, 'mime', mime, 'size', size, 'transient', transient,
                            'recording', meta->'motion_merchant_recording')
   FROM file_assets WHERE NOT is_deleted AND deleted_at IS NULL
     AND (starts_with(id, 'asset_motion_voice_') OR meta::jsonb ? 'motion_merchant_recording') ORDER BY id" > motion-voice-assets.jsonl
psql "$ROLLBACK_CLONE_DATABASE_URL" -X -At -F $'\t' -v ON_ERROR_STOP=1 -c \
  "SELECT version_num FROM alembic_version;
   SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public'
     AND table_name IN ('motion_workshops','media_templates') AND column_name = 'deleted_at';
   SELECT 'deleted_templates', count(*) FROM media_templates WHERE deleted_at IS NOT NULL;
   SELECT 'deleted_drafts', count(*) FROM motion_workshops WHERE deleted_at IS NOT NULL;
   SELECT 'private_motion_assets', count(*) FROM file_assets
     WHERE starts_with(id, 'asset_motion_voice_') OR starts_with(id, 'asset_motion_clip_')
        OR meta::jsonb ? 'motion_merchant_recording';" > motion-schema.tsv
```

用拟回退镜像中的源码和依赖运行下列命令。工作目录为镜像的 `/app`，将导出目录只读挂载到 `/rollback-snapshot`。
探针验证版本规格、会话和移动草稿恢复点的模板快照、工坊进行中操作、待发送任务的确认快照、私有音色和商家录音，以及裁定和原声恢复所需的状态。
下架或被取代的版本若已清空数据库规格，单独的归档行可保留。仍引用它的使用中会话会列为不兼容。
已完成、失败和取消任务里保留的原声字段及计数用于追溯。进行中的作业按实际原声请求、当前批次绑定的模板以及原声处理状态判断。普通拼接的租约和交付重试计数可以独立存在。当前仍依赖原声处理的作业须使用支持这项能力的镜像。
只要有一条不兼容记录就以非零状态退出，输出记录 ID 和失败原因。按上一节的能力层级核对探针报告。

```bash
python -m scripts.check_motion_rollback /rollback-snapshot
```

再用副本在兼容镜像中实际打开已保存会话、软删除记录和已验证的录音，核对 `motion-recordings/` 快照作用域。
F 上线过的环境同时保存配置桶里 `media-templates/motion/assembly-cache/` 下的对象清单，记录键、大小和 ETag。
在副本用经过隔离的相同类型对象演练该缓存的读取和原任务恢复。E 和 D 的副本不要求这个缓存目录。
暂停写入前后比较版本数、软删除数、在途任务 ID、已扣费用和 OSS 引用，确认状态可继续处理。

如果兼容镜像验收失败，保持暂停并准备另一份兼容镜像。验收通过后在 gw2 的 Compose override 中固定已核对的镜像。
先启动 backend 和相应 worker，复核健康、迁移和原任务恢复，再完成前端和网关的镜像切换。
需要恢复新任务时，将 `OPENBOX_MOTION_ADMISSIONS_PAUSED` 设回 `0` 并按相同流程重建 backend，检查各实例开关值和动作模板入口。
保留快照、镜像、校验和和验收记录。

#### 常规镜像回滚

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
`docker.sock`、用的还是旧版 `frontend/`），**不是线上那份**，不要混用。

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

## 五、会话轨迹 worker 拓扑与发布流程（轨迹改造，尚未上线）

> 状态：随 `feat/trajectory-rearch` 准备（SPEC §12），**尚未在任何环境发布**；上线后照惯例在本文开头追加发布记录。
> 命令、校验、回滚、告警与演练的完整步骤见 [deploy/gw2/RUNBOOK.md](../deploy/gw2/RUNBOOK.md)，设计见 [trajectory-rearch/SPEC.md](trajectory-rearch/SPEC.md)。

### 拓扑

```
浏览器 → 反向代理 → frontend 容器(nginx)
                      ├── /api/admin/trajectories/*、/ws/admin/trajectories → trajectory-worker:8090
                      ├── /api/、/ws/                                        → backend:8080
                      └── /                                                  静态 SPA
backend ──(追加 JSONL)──► trajectory-spool 卷（只挂给 backend 与 worker）──► trajectory-worker
trajectory-worker ──► postgres 的 openbox_trace 库、OSS <桶>/trajectories/、redis、backend 内部接口（viewer / audit）
宿主机 systemd 定时器 ──► 云监控自定义指标、OSS backups/postgres/、镜像清理
```

- **新服务 `trajectory-worker`**：与 backend 同一镜像，override 里与 backend 钉同一 tag。命令只跑轨迹库迁移
  （`alembic -c alembic_trajectory.ini upgrade head`）再 `python -m trajectory.worker`，不覆盖命令就会跑业务迁移并再起一个 uvicorn。
  单实例单写者（advisory lock），禁止 `--scale`；服务名不能叫 `backend-worker`（`make retire-legacy-worker` 会删除它）。
  以专用角色 `openbox_trace` 连接轨迹库（`TRAJECTORY_DATABASE_URL=postgresql+asyncpg://openbox_trace:${OPENBOX_TRACE_DB_PASSWORD}@postgres:5432/openbox_trace`），
  并把 `DATABASE_URL` 置空，`backend.env` 里的业务库连接串不会进入 worker。worker 默认走 OSS 内网端点；AWS 开发环境访问不到该端点，
  那里的 worker 必须设 `TRAJECTORY_OSS_INTERNAL=false`（写在 `config/backend.env`）。
- **backend**：`TRAJECTORY_WORKER_MODE=external`，挂 spool 卷；业务请求只做内存入队与追加写，业务库不再有轨迹读写。
  `TRAJECTORY_WORKER_MODE=off` 时整条轨迹链路关闭：不启动 emitter 与元数据同步，也没有 worker。
- **frontend**：`TRAJECTORY_HOST=trajectory-worker:8090`，nginx 把两条管理端轨迹路径转给 worker（镜像内默认仍指向 backend）。
- **postgres**：`mem_limit 2g`，`shared_buffers=512MB`、`effective_cache_size=1GB`、`pg_stat_statements`、`max_connections=200`；生效要重建 postgres，需维护窗口。
- **新库 `openbox_trace` 与角色 `openbox_trace`**：同一 postgres 实例，`deploy/gw2/scripts/create-trace-db.sh` 幂等创建角色（LOGIN，
  密码取 `.env` 的 `OPENBOX_TRACE_DB_PASSWORD`，经 stdin 交给 psql，不出现在任何进程参数里，缺密码时拒绝执行；角色默认
  `statement_timeout = '5s'`、`work_mem = '32MB'`）和属于该角色的 `openbox_trace` 库（含 `pg_trgm`），并在业务库 `openbox` 装 `pg_stat_statements`；日常备份一并覆盖。
- **编排文件**：`deploy/gw2/docker-compose.trajectory.yml` 放在基础 compose 与 override 之间，`.env` 增加
  `COMPOSE_FILE=docker-compose.yml:deploy/gw2/docker-compose.trajectory.yml:docker-compose.override.yml`，
  这样所有裸 `docker compose` 命令都带上 overlay，override 的镜像钉版仍然最后生效。`deploy/gw2` 随发布包下发到 `/opt/openbox/deploy/gw2`（服务器无源码）。
- **`.env`**：发布后有 `OPENBOX_IMAGE_TAG`、`OPENBOX_DB_PASSWORD`、`OPENBOX_TRACE_DB_PASSWORD`、`COMPOSE_FILE`。`OPENBOX_IMAGE_TAG` 在 gw2 上早已过期
  （2026-09-14 仍是 `20260912-videourl-961075e`），镜像以 override 钉版为准。
- `deploy/gw2/docker-compose.base.example.yml`、`docker-compose.override.example.yml`、`env.example` 按 2026-09-14 gw2 上的真实文件脱敏
  （`name: openbox`、postgres 512m / redis 192m / backend 3g / frontend 128m、日志轮转、`condition: service_healthy`、redis `--appendonly yes`、
  `public.ecr.aws/docker/library/postgres:16-alpine`、`alembic upgrade head && exec uvicorn …`、`blob-data:/tmp/openbox-blobs`、override 的端口 `127.0.0.1:8080`、逐个挂载的密钥文件与镜像钉版），
  只用于 `docker compose config` 校验 overlay（单测覆盖）；发布前仍要与服务器上的文件逐项核对。

### 发布顺序（SPEC §12.1）

0. 前置：**发布提交先合入 `origin/main`**。否则其他人从 main 例行发布会让 backend 起不来：main 构建的镜像在迁移脚本里找不到
   `d3b5f7a9c1e2`、`e5c7a9b1d3f4` 两个业务迁移版本，`alembic upgrade head` 失败，backend 无法启动。
   `.env` 先写入 `OPENBOX_TRACE_DB_PASSWORD`（`openssl rand -hex 32`，只含字母数字与 `._~-`，因为它也是连接串的一部分）。
1. 从发布提交**全量**构建 `linux/amd64` 的 backend、frontend 镜像（本次新增 Python 依赖，不能在线上镜像上叠加），frontend 用
   `--build-arg NGINX_IMAGE=nginx:1.31.5-alpine` 固定 nginx 运行时；另打 `deploy/gw2` 包（`git archive`）。
2. 经 OSS `_deploy-tmp/` 中转并装载到 gw2，保留旧 tag，解包 `deploy/gw2`；用完删除中转对象。
3. 备份：`.env`、`config/backend.env`、两份 compose、容器 inspect、`pg_dump openbox`（`pg_restore -l` 校验）。
4. 维护窗口、0 个持有租约的运行：`.env` 写入 `COMPOSE_FILE`，`up -d --no-deps postgres` 让调优生效，
   `create-trace-db.sh` 建角色与 `openbox_trace`，再 `docker compose restart backend` 重置连接池（restart 不改 backend 配置）。
5. override 钉 `trajectory-worker` 镜像，`up -d --no-deps trajectory-worker`，等 healthy：迁移完成、`/health` 的 writer/db/spool/blob_store 均为 true，此时录制仍关闭。
6. `backend.env` 先设 `TRAJECTORY_RECORDING_ENABLED=false`，override 改 backend 镜像，0 活动运行时 `up -d --no-deps backend`；
   业务迁移删除 7 张旧轨迹表，旧录制不保留。核对业务库已没有旧轨迹表、`alembic current` 为 `e5c7a9b1d3f4`（命令见 RUNBOOK §5），
   随后立即在 `openbox` 执行 `SELECT pg_stat_statements_reset();`：迁移的 `DROP TABLE` 语句会命中 `business_trajectory_statements` 的隔离过滤。
7. 删除旧录制的 payload 文件：业务 `blob-data` 卷（backend 内挂在 `/tmp/openbox-blobs`）只删 `trajectories/` 目录（约 1.5 GB，未脱敏），
   保留 `policies/`；先列出大小再删除，不可恢复，命令见 RUNBOOK §5 第 7 步。
8. override 改 frontend 镜像，`up -d --no-deps frontend`，确认两条轨迹路径由 worker 应答。
9. 先在录制关闭时取一个窗口（≥ 60 分钟），再对内部账号开启录制（`TRAJECTORY_RECORD_USER_IDS`）取等长窗口：用前端访问日志的 `rt=` 字段算各 API 路径 p95、
   `docker stats` 采样 backend CPU，两窗口用 `python -m trajectory.ops.latency` 比对；开启前后记录 `SELECT pg_database_size('openbox')`，录制窗口的增长应与关闭窗口相当；
   用 `pg_stat_statements` 核对业务库没有 `trajectory_` 语句、指标正常，再对全部用户开启；backend 与 worker 共用录制开关，改完两者都要重建（backend 仍需 0 活动运行）。
10. `install-timers.sh` 安装定时器；操作机上执行 `apply-oss-lifecycle.sh`、`setup-alarms.sh`；完成演练与备份恢复检查并在本文开头记录。

### 回滚要点

- **worker 异常**（任一步）：`docker compose stop trajectory-worker`，业务不受影响；spool 最多积累到 2 GiB，之后以录制缺口丢弃事件。
- **backend（第 6 步及以后）**，0 活动运行时依次：
  1. 用**新** backend 镜像执行 `docker compose run --rm --no-deps backend alembic downgrade c7e9b1d3f5a7`，重建 7 张旧轨迹表（空表；
     main 构建镜像的就绪检查与会话删除仍依赖这些表）；
  2. `config/backend.env` 保持 `TRAJECTORY_RECORDING_ENABLED`、`TRAJECTORY_ADMIN_ENABLED` 为 false（第 9 步已开启录制时先改回，再做下一步）；
  3. override 把 backend、frontend 改回旧 tag，逐个 `up -d --no-deps` 并等 healthy；
  4. `docker compose stop trajectory-worker`，再从 `.env` 的 `COMPOSE_FILE` 去掉 overlay。

  旧录制在升级与回退两个方向都不保留：重建的旧表是空的，写入 `openbox_trace` 的轨迹旧后台也看不到。
- **frontend**：override 改回旧 tag，`up -d --no-deps frontend`。
- **postgres 调优**：只随整体回退一起撤销（`.env` 去掉 `COMPOSE_FILE` 后在维护窗口重建 postgres）；角色、`openbox_trace` 与 `OPENBOX_TRACE_DB_PASSWORD` 可以保留。
  整体回退顺序 frontend → backend → 停 worker → `install-timers.sh --uninstall` → `.env` → postgres。

### 定时器、告警、生命周期规则与演练

| 项 | 内容 |
|---|---|
| `openbox-trajectory-metrics.timer` | 每分钟：宿主机磁盘、spool 大小与最老文件年龄、近 1 小时 OOM kill、轨迹库大小、backend 的 CPU（单核百分比）与内存（占上限百分比，均取自 `docker stats --no-stream`）、业务库 `pg_stat_statements` 中含 `trajectory_` 的语句数（未装扩展时为 0），加上 worker 的 `/health`、`/metrics`（含 wave 3 新指标），经云监控 `PutCustomMetric` 上报（维度 `instance=gw2`；其他主机如 AWS 开发机要用 `install-timers.sh --instance <名称>` 安装，否则会触发 gw2 的告警） |
| `openbox-pg-backup.timer` | 每天 03:30（北京时间）：`openbox`、`openbox_trace` 的 `pg_dump -Fc` 经预签名 PUT 上传到 OSS `backups/postgres/<日期>/`，校验大小与 sha256 后删除本地文件；旧录制不保留，`openbox` 的 dump 用 `--exclude-table-data` 跳过旧轨迹表的数据（只留表结构，迁移删表后不再匹配任何表）；PostgreSQL 查询失败、导出或上传失败都会让本次运行失败；单次 PUT 上限 5 GiB |
| `openbox-prune-images.timer` | 每周日 04:30（北京时间）：保留容器在用、compose 引用及每个仓库最新 3 个 tag 的镜像，其余删除；读不出 compose 配置时不删除任何镜像 |
| 告警（`setup-alarms.sh`，联系人组 `云账号报警联系人`，共 15 条） | 磁盘 ≥ 80%、spool ≥ 1 GiB、最老 spool 文件 ≥ 60 s、worker 健康检查失败、近 1 小时出现录制缺口、投影积压 ≥ 5000 事件、5 分钟内 blob 上传失败 ≥ 10、轨迹库 ≥ 20 GiB、OOM kill > 0、归档积压 ≥ 50000 事件持续 15 分钟、`hot_partitions` > 10（已挂载且日期不晚于今天的每日事件分区数，按 UTC，不含预建的未来分区与默认分区，健康时约 8 个）、backend CPU 或内存 > 90% 持续 5 分钟、业务库出现 `trajectory_` 语句、`events_ingested_24h` > 1,000,000（近 24 小时摄取的事件数，每 5 分钟采样，INFO）；`--instance`、`--group-id` 要与指标上报一致 |
| OSS 生命周期（`oss-lifecycle.xml`） | `trajectories/`（不含 `_exports/`）30 天转低频（按最后修改时间，小于 64 KB 的对象也会转，并按 64 KB 计费）；`trajectories/_exports/` 与 `backups/postgres/` 30 天过期；两个前缀的未完成分片 7 天清理。桶与用户资产共用且 PUT 会覆盖全部规则，脚本先读现有规则按 ID 合并，默认 dry run |
| 演练（默认 dry run，`--execute` 执行） | `drill-worker-stop.sh`（停 worker 15 分钟，业务不受影响，重启后 5 分钟内排空 spool）、`drill-blob-outage.sh`（OSS 故障注入 30 分钟）、`drill-spool-full.sh`（spool 预算耗尽只产生缺口）、`drill-delete-session.sh`（经业务接口删除内部测试会话，管理端接口返回 404/410，经 `trajectory.ops.deletion` 确认轨迹已墓碑化、无待清理 GC、前缀下无 OSS 对象）、`restore-check.sh`（把备份恢复到临时库 `openbox_restore_check_*` 核对表后删除，不碰线上库）、`rebuild-trace-db.sh`（用 OSS 段恢复到临时库并比对摘要） |
