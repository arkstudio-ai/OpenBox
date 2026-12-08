# 部署说明（AWS 开发环境 / 阿里云生产环境）

两套线上环境跑的是**同一份 compose 与同一组配置文件**，只有域名、端口绑定和
少数 env 值不同。本文说明各自的拓扑、需要哪些配置文件、以及怎么发布与回滚。

Logto SSO 的取值另见 [LOGTO_PROD.md](LOGTO_PROD.md)。

无影云桌面组件的发布步骤见 [现有无影云组件更新：视频准备与交互延迟修复](WUYING_SANDBOX.md#wuying-latency-rollout)。
该手册说明目标盘点、执行服务补丁、视频技能同步、验收和回滚；须先完成旧桌面兼容更新，
再发布依赖新回执的 Web 后端。手册不是生产已发布记录。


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

- 模型目录的 `models[].max_tokens` 用于限制单次输出。上游模型 ID 精确匹配时，旧的 4096、8192 等低值会缩短回复。单独用 `context_limit` 设置上下文窗口。Anthropic 启用思考预算时，实际输出额度还要给思考预留空间。可在已加载目标环境变量的 `backend/` 中查看默认请求额度，命令只打印模型 ID 和 token 数。
- `SANDBOX_PROVIDER` 接受 `docker`、`wuying`，忽略首尾空白和大小写。空环境变量保留配置文件的选择。
- `AGENT_TUNING_WORKSPACES` 如有设置，须至少列出一个工作区。要将已打开的某项开关放到所有工作区，可显式写 `AGENT_TUNING_ROLLOUT_<开关>=all`。单开关名单优先于全局名单。
- 以下开关已删除，对应改动在所有工作区生效：`relaxed_prompt`、`consistent_prompt_rules`、`tool_name_listing`、`skill_reload_dedupe`、`prune_stale_skill_copies`、`unified_base_prompt`、`batch_tool_fetch`、`resident_tool_promotion`、`unified_skill_registry`。配置文件 `agent_tuning` 下的同名布尔值和 `AGENT_TUNING_<开关>` 变量会被忽略，可在下次改配置时删除。`agent_tuning.rollout` 中的同名条目和 `AGENT_TUNING_ROLLOUT_<开关>` 变量会使配置加载失败，发布前须删除。

```sh
python -c 'from core.config import get_config; from agent.model.llm import request_output_tokens; print(*[(m.id, request_output_tokens(m.id)) for m in get_config().models], sep="\n")'
```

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

拿 `provider` 和 `provider_handle` 到供应商控制台核对结果。云桌面类适配器（`sandbox_tool`、`sandbox_preparation`、`sandbox_runtime`、`computer`）属于助理 Task 的行，由所有者看过桌面后在助理里确认，转为 `failed` 并记下确认人（`acknowledge_effects`）；不要手工改状态。其余行没有放行入口，核对结论记在运维记录里。[副作用账本](../backend/agent/effect_ledger.py) · [媒体通道与恢复](media.md)
