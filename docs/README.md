# OpenBox 开发与运维文档

| 工作 | 从这里开始 |
|---|---|
| 理解或修改 Agent 执行链 | [v2 内核架构](architecture.md) · [后端分层](kernel-refactor/layers.md) · [开发约定](../backend/AGENTS.md) · [历次重构文档与交付状态](plans/agent-step-context-refactor.md#重构文档与交付状态) |
| 扩展插件与工具 | [插件接口](kernel-refactor/plugin-interfaces.md) · [工具流水线](kernel-refactor/tool-pipeline.md) · [技能 Provider](SKILL_PROVIDER_LIFECYCLE.md) · [行为评测](kernel-refactor/eval-set.md) |
| 修改个人助理、记忆和语音 | [助理与子会话](PERSONAL_ASSISTANT_DESIGN_V2.md) · [会话类型策略](kernel-refactor/assistant-session-kind.md) · [记忆提供者](kernel-refactor/memory-stage2-3.md) · [用户知识库](CONSUMER_KNOWLEDGE_IMPLEMENTATION.md) · [语音通话](VOICE_CALL_SPEC.md) |
| 修改 Light、消息或移动端 | [Light 接口与术语](LIGHT_MODE_BACKEND.md) · [消息中心](MESSAGE_CENTER.md) · [移动通知](MOBILE_NOTIFICATIONS.md) · [Web / App 对齐清单](MOBILE_WEB_PARITY.md) |
| 集成媒体与客户 API | [媒体通道及转存恢复](media.md) · [高德 v1.5 接口](external/bossip-Video-API-Gaode-v1.5.md) · [联调验收](../deploy/gaode/README.md#联调验收) · [通用 v1 路由](../backend/api/v1/app.py) |
| 解释计费、订阅与操作权限 | [计费与管理操作](CREDIT_BILLING.md) · [删除边界](DELETION_BOUNDARY.md) |
| 排查会话轨迹 | [轨迹协议与回放](SESSION_TRAJECTORY_PROTOCOL.md) · [轨迹存储架构](trajectory-rearch/SPEC.md) |
| 部署与恢复 | [部署流程](DEPLOY.md) · [gw2 运行手册](../deploy/gw2/RUNBOOK.md) · [SSO](LOGTO_PROD.md) · [无影桌面](WUYING_SANDBOX.md) · [Android 推送配置](ANDROID_PUSH_VENDORS.md) |

## 模块入口

后端接口从 [api](../backend/api) 查实际路由，定时任务从 [cron](../backend/cron) 查调度、执行、消费和恢复。Web 从 [frontend-v2 路由](../frontend-v2/src/app/router/router.tsx) 开始，App 从[移动开发指南](../mobile/README.md)开始。协议中心的正式页面由[前端构建脚本](../frontend-v2/scripts/build-legal.mjs)生成，授权和用户勾选的实现见[同意记录](../frontend-v2/src/shared/legal/consent.ts)。

## 如何写设计

跨模块或改变行为的工作使用[变更设计模板](templates/change-design.md)。需要看页面、交互或动效时，可用同一提纲写 HTML 主稿。需要长期保留的架构选择使用 [ADR 模板](templates/adr.md)。AI 的选用条件、命名和交付后的归类见[仓库约定](../AGENTS.md#ai-何时写设计)。

## 计划状态

以下按 2026-11-30 的 v2 工作树、提交和原稿中的验收记录整理。状态针对列出的交付范围；发布信息对应记录里的环境和日期。此处统一维护计划状态，原稿保留当时的判断。

| 状态 | 主题与原稿 | 判断依据 | 下一步或收尾去向 |
|---|---|---|---|
| 待验收 | [修复 v2 第九次审查发现的回归与遗漏](plans/v2-review9-fixes.md) | 12-11 对第八次修复（`45389523..7436f110`）的回归审查，13 项：第八次修复引入 4 项，没修完 7 项，原本就有 2 项。最需要先修的：部分模糊编辑报找不到；归档后又取消归档的定时任务永久卡住；语音房间里第二次查看时未完成的回复被吞掉；已归档任务排队中的运行仍会执行；Action Server 安装中途重启后同名技能装不上。五个工作包都已合入 v2（#437–#441），没有加迁移，单回合 SQL 不变，见[实施记录](plans/v2-review9-fixes.md#实施记录)。没有部署。 | 发布 v2 时按[部署手册](DEPLOY.md)「发布 v2 前」核对第九次的变化：上传失败归还名额、删除会话的通知、定时任务与助理、模糊编辑、语音；重建桌面镜像（Action Server `2026.12.11-skill-aliases-yield-to-installs`）。发布后按稿中的验收表逐项验收。 |
| 待验收 | [修复 v2 第八次审查发现的回归与遗漏](plans/v2-review8-fixes.md) | 12-10 对第七次修复（`f00fe9dd..45389523`）的回归审查，分五个领域，21 项：其中 11 项是第七次修复引入的回归，9 项没修完或原本就有，1 项是测试与注释。最需要先修的：闲置项目的快照被每日清理误删；普通模糊编辑报找不到；一次召回失败截掉整个回合的历史；归档运行中的任务让调度重叠；登录锁定从未生效（main 已由 #406 修复）；定时 webhook 响应没有大小限制。六个工作包都已合入 v2（#412–#417），没有加迁移，每回合少一次提交，见[实施记录](plans/v2-review8-fixes.md#实施记录)。没有部署。 | 发布 v2 时按[部署手册](DEPLOY.md)「发布 v2 前」核对第八次的变化：登录锁定、上传链接上限、`/v1/files` 配额、语音准入尾量；重建桌面镜像。发布后按稿中的验收表逐项验收。 |
| 待验收 | [修复 v2 第七次审查发现的安全、定时任务与数据问题](plans/v2-review7-fixes.md) | 12-09 对 `v2@f00fe9dd` 的第七次审查，分七个领域，约 75 项。高危 7 项都在 main 上同样存在：无需登录的预览代理可被用来接管账号；`web_fetch` 解压炸弹；两个卡住的助理运行让全部定时任务停摆；定时触发丢模板、项目和工作区；共享工作区非所有者成员记忆不可用；被移出成员的定时任务和卡片仍有效；完整 diff 解析是平方复杂度。十二个工作包都已合入 v2（#392–#403），生产文本回合的 SQL 从 199/36 降到 185/34，见[实施记录](plans/v2-review7-fixes.md#实施记录)。F5（抖音授权绑浏览器）等产品决定，C15（清除已删除会话的记录）等保留规则的 ADR。没有部署。 | 发布 v2 时按[部署手册](DEPLOY.md)「发布 v2 前」准备：迁移 `ix791c1803e3`，重建桌面镜像，核对存储配额、`PUBLIC_BASE_URL` 和 `/api` 上的 API 密钥调用方，定时任务停旧进程再启新进程。发布后按稿中的验收表逐项验收。 |
| 待验收 | [修复 v2 第六次审查发现的缺陷与性能浪费](plans/v2-review6-fixes.md) | 12-09 对 `v2@886c423c` 的第六次审查，分七个领域，约 65 项。高危 3 项都在 main 上同样存在，已复跑确认：空的 `old_string` 卡死后端；等待回答时注入定时任务结果，损坏会话；模糊匹配阻塞事件循环。九个工作包都已合入 v2（#374–#380、#382、#384、#387、#388），文本回合的 SQL 从 184/45 降到 160/28，见[实施记录](plans/v2-review6-fixes.md#实施记录)。A5 随持久审批 D2 在发布后做。没有部署。 | 发布 v2 时按[部署手册](DEPLOY.md)「发布 v2 前」准备：重建桌面镜像，后端、Web、App 一起发布，检查平台插件目录。发布后按稿中的验收表逐项验收。 |
| 待验收 | [修复 v2 审查发现的缺陷并收敛剩余的内核耦合](plans/v2-review-fixes.md) | 12-08 对 `v2@3edb4bf8` 的第五次审查，对照 `main@22e77932` 和 DSH，记录 30 项缺陷和 25 项重构。第 0 至 6 批已经合入 v2：第 6 批是单租约步骤 1 至 4（#359、#363，四个缺口由 #369 补上）和持久审批 D1（#360、#366）；重构 20 第 4 步由 #367 补上；`main@2630678e` 经 #365 合入 v2。见[实施记录](plans/v2-review-fixes.md#实施记录)。待拍板的九项已定。没有部署。 | v2 发布后按各稿验收；单租约步骤 5、重构 15 的第 5 步和持久审批 D2 在所有环境换完后做。 |
| 实施中 | [一个运行只有一个租约](plans/run-single-lease.md) | 读 `v2@67c07576` 的 Driver、提问运行时、主循环与两套恢复，用 grep 统计调用点。修复计划重构 1 的第二步；第一步已由 PR #316 合入。待拍板的三项已定：步骤 5（迁移 C）留到所有环境跑过 B 之后。步骤 1（迁移 `rl7c4e1a9d35` 与双写，行为不变）经 PR #359 合入 v2。步骤 2 至 4（读取方改读 Driver、删心跳、收尾与恢复并入 Driver 租约的释放和修复）经 PR #363 合入 v2，在 SQLite 和 PostgreSQL 16 上验证，见稿中[交付](plans/run-single-lease.md#交付与文档去向)；未发布。#363 留下的四个缺口经 PR #369 修复，见[已知缺口与修复](plans/run-single-lease.md#已知缺口与修复)。 | 随 B 发布；步骤 5 等 B 在所有环境替换完毕。 |
| 实施中 | [权限审批改成持久的提问卡片](plans/durable-approvals.md) | 读 `v2@67c07576` 的权限请求、提问续跑、助理审批和 Web、App 两端代码。修复计划重构 25 的持久审批部分。待拍板的五项已定。缺陷 28 的执行空间区分已由 PR #342 落地。D1 经 PR #366 合入 v2（含独立审查的 7 项修复），在 SQLite 上验证，见主稿「交付与文档去向」；未发布。 | 随 v2 发布，发布时数 gw2 上 `project_id IS NULL` 的规则；D2 删除旧接口和关闭扫描。 |
| 前序发布与增量适配待验收 | [Agent 重构计划 4 · Skill、上下文与单步执行](plans/agent-step-context-refactor.md) | [六项长期维护与验证](plans/agent-step-context-refactor.md#长期维护实施与验证)已在 v2 实施。标准 24 题三轮共 68/72 通过，先前同模型为 61/72，研究题已按委托逐题复核。 | [日志复核与无影验收](plans/agent-step-context-refactor.md#测试日志复核与无影验收2026-12-01)已完成开发桌面定向验证，生产入口待核实。新一轮见[远程 main 增量适配计划](plans/agent-step-context-refactor.md#远程-main-增量适配计划2026-12-07)，已在本地 PostgreSQL 验证双迁移链、积分单位和任务准入。发布后按路由核对缓存、费用和首文本延迟。[P3 目录实测](plans/agent-step-context-refactor.md#p3-跨步目录指纹实测) · [缓存对照](plans/agent-step-context-refactor.md#动态上下文的路由测量) |
| 待验收 | [停止时把排队消息退回输入框](plans/stop-returns-queued-input.md) | 取代 `5f3000c5` 的「停止后暂停、下次发送复活」。经 PR #303 合入 v2，复查修复经 PR #306 合入 v2，后端、内核、Web 和 Flutter 定向测试通过，尚未部署。 | 发布后在 Web 和 App 各验证一次停止退回；v2 合入 main 前按稿中删除条件清掉暂停过滤。 |
| 实施中 | [自动营销定时任务](plans/AUTO_MARKETING_AUTOPILOT_PLAN.md) | 热点采集等已有实施记录，定时模板已有[实现](../backend/autopilot/template.py)。第 7 节 F1–F4 仍列为后续阶段。 | 先核对 F1 连续五天观察的成本、发布成功率和降级次数，再判断放量条件。 |
| 实施中 | [Light 挑样例](plans/LIGHT_EXAMPLE_PICK_PLAN.md) | M1–M3 有发版记录，后续视频参考卡含剪辑清单（`56c516c8`）。M4 补库是独立的内容交付。 | 按入口和类型复核启用样例数量，补齐缺口后用真机验证选择流程。 |
| 实施中 | [视频复刻与模板中心 · HTML 设计稿](plans/LIGHT_VIDEO_AGENT_REMAKE_PROPOSAL_20261125.html) | `b39556a2` 已接入草稿、试用和审核；[模板测试](../backend/tests/unit/test_media_template_library.py)覆盖复用。HTML 的跨账号成片是拟议验收。 | 用相同 App 构建核对作者发布、另一账号换商品制作及成片回执；把剩余差距回写本稿。 |
| 待验收 | [语音交办](plans/VOICE_DISPATCH_PLAN_20261112.md) | 第 5 节补记 M0–M4 已合并，11 月 12 日 gw2 已切换服务端判定；同节仍列有真实通话和基线指标缺口。 | 用真实通话核对交办判定、应声和任务事实，将结果回写[通话规格](VOICE_CALL_SPEC.md)。 |
| 待验收 | [语音与任务页衔接](plans/VOICE_SEAM_PLAN_20261031.md) | 原稿记录多轮上线；I 轮「盯现场」有实现提交 `7ae47b6e`，第 13 节也记录了通话条变更。 | 补齐真机通话中进出任务页、切换「盯现场」及回复待答问题的验收记录。 |
| 待核实 | [聊天容量与轨迹隔离](plans/CHAT_CAPACITY_PLAN.md) | 第 8 节记录旧 trace 压测已完成，P0–P3 缺少对应验收；v2 已有[持久化 Inbox](../backend/agent/inbox.py)。 | 按现实现重核四阶段缺口，分开记录同时提交且可排队的容量、实际并行执行的容量。 |
| 待核实 | [餐饮门店运营案例](plans/OPS_CASE_PLAN.md) | 餐饮、日报和周报的取舍已记录；[门店接口](../backend/api/stores.py)可定位，M0 商家案例到 M3 周报的证据仍需串联。 | 先找一份 M0 商家案例，核对绑定、九数云授权和首份周报的实际交付。 |
| 待核实 | [10 月用户反馈七项修复](plans/USER_FEEDBACK_FIX_PLAN_20261010.md) | 语音保活已有 `3fa1f4e1`，后续反馈修复合入 `12a5e507`。七项建议横跨 App、后端和舰队。 | 按原编号对照发布与验收，优先确认存量卡片处置和舰队版本，再结项。 |
| 已完成 | [Agent 重构计划 3 · 工具执行、产品插件与内核结构](plans/agent-media-refactor.md) | v2 分支验收通过。上层导入 41 → 37，顶层 31 个实现均已归层。 | [分批提交与验证](plans/agent-media-refactor.md#实施与验收记录)。[所有工作区统一使用插件声明](plans/agent-media-refactor.md#全部工作区统一使用插件声明)。[媒体模型查询与预检验收](plans/agent-media-refactor.md#媒体模型能力查询与预检验收)。 |
| 已完成 | [Agent 内核重构计划 2](plans/agent-kernel-refactor.md) | v2 九批完成，上层导入 88 → 41，默认与内部两组模型回放通过。 | [内核架构](architecture.md) · [兼容决定](decisions/0002-kernel-module-compatibility.md) · [实施与验收](plans/agent-kernel-refactor.md#实施与验收记录) |
| 已完成 | [原任务续跑绑定](plans/run-continuation-binding.md) | v2 三处读取已改走运行参与者。154 项定向测试和 25 项内核检查全部通过。 | 接口与事务约定见[插件契约](kernel-refactor/plugin-interfaces.md)。 |
| 已完成 | [退役 Kubernetes 沙箱](plans/retire-kubernetes.md) | v2 工作树已移除旧部署入口、沙箱实现和专用工作区备份接口，已验证配置拒绝旧值。 | 环境升级前按[部署说明](DEPLOY.md)核对 provider 和存量数据。 |
| 已完成 | [长期记忆静态审查与补修](plans/LONG_TERM_MEMORY_REVIEW_2026-10-03.md) | 限定于第 9 节列明的补修路径。`06614d25` 和隔离 PostgreSQL 回归记录支持结项。 | 保留第 9.4 节的边界；共享会话的记忆策略如有新决定，另立设计。 |
| 已完成 | [11 月 BossIP 六项反馈 · HTML 设计稿](plans/bossip-feedback-2026-11-25.html) | 限定于六项本地实现；`2c2989c3` 对应原稿的交付说明，含账号查询及手机号回填工具。 | 发布时另核对迁移、历史号码回填及 App 分发记录。 |
| 已取代 | [个人助理 V1 实施清单 · JSON 证据](plans/PERSONAL_ASSISTANT_IMPLEMENTATION.json) | 清单记录 31 个具名场景通过、性能项仍开；其下一步已转向[助理 V2 设计](PERSONAL_ASSISTANT_DESIGN_V2.md)。 | 保留旧场景和 QA 证据，后续交付按 V2 设计跟踪。 |
| 已取代 | [个人助理 V1 查询性能方案](plans/PERSONAL_ASSISTANT_PERFORMANCE.md) | 文首已记录方向调整。[V2 设计](PERSONAL_ASSISTANT_DESIGN_V2.md)改变了读取权限和来源重验规则。 | 旧 SQL 数和浏览器用时供对照；新的性能目标用 V2 调用链和当前基准衡量。 |
| 已搁置 | [云老板团购接入](plans/YUNLAOBAN_GROUPBUY_SHELVED.md) | 原稿记录合作方缺少发布商品券接口，产品决定暂停。 | 合作方开放发布接口，或产品确认接受人工上架后，按第 5 节重启。 |

旧架构、分波记录、发版和验收材料从[历史索引](history.md)按专题和版本查找。
