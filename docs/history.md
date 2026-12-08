# 历史设计、发布与验收

清理前的 v2 快照为 `4bb0d546e14d7a8c6044c2a277c9225a052e3023`。每组历史报告与它所引用的截图、日志、原始结果都保存在同一提交。源代码注释中的 `4bb0d546:docs/…` 是 Git 对象路径，可用 `git show` 读取。

| 想查什么 | 固定版本 |
|---|---|
| 旧设计、执行单和决策细节 | [完整旧目录](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs) · [早期 OpenAgent 设计](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/OPENAGENT_DESIGN.md) · [九月内核整合](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/AGENT_KERNEL_ARCHITECTURE.md) |
| Light 测试环境退役 | 后端与轨迹 worker 于 2026-11-11 停机。两份数据库备份位于 `oss://bossip/light-test-archive/20261111/`。备份大小、SHA-256 和隔离恢复步骤见[停机存档记录](https://github.com/arkstudio-ai/OpenBox/blob/cbe27f03442a0b565193790de83ddea40c560750/deploy/light-test/README.md#停机与数据存档2026-11-11)。 |
| 部署与事故 | [历次环境、镜像、回滚点](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/DEPLOY.md) · [现场证据](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence) |
| 内核验收 | [重构工作包](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/kernel-refactor) · [测试基线](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/kernel-refactor/test-baseline-a9da02c8.md) · [模型、开关和最终结果](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/kernel-refactor/eval-results) |
| 会话轨迹 | [前端验收报告](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/SESSION_TRAJECTORY_FRONTEND_VERIFICATION.md) · [原始样本](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/trajectory-verification) · [分波验证与压测](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/trajectory-rearch) |
| 高德接入 | [初轮](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence/GAODE_ACCEPTANCE_20260922.md) · [二轮](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence/GAODE_RETEST_20260922.md) · [三轮](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence/GAODE_R3_20260922.md) · [手工执行](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence/gaode-manual-run-20260922) · [闭环复测](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/evidence/gaode-closure-20260923) |
| 产品与运维的历史待办 | [云桌面到期观察](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/A2_PREPAID_DESKTOP.md) · [授权与登录态](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/A5_DESKTOP_LOGIN_STATE.md) · [条款发布需核对的运营材料](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/LEGAL_CENTER_IMPLEMENTATION.md) · [Light 阶段范围](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/LIGHT_MODE_PLAN.md) · [渲染引擎选择和未决项](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/VIDEO_RENDER_ENGINE_SELECTION.md) |
| 功能验收与研究 | [Ask 状态与异常](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/plans) · [自动营销 spike](https://github.com/arkstudio-ai/OpenBox/tree/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/spikes) · [Wiki 验收矩阵](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/WIKI_PLATFORM_IMPLEMENTATION.md) |

例如，在仓库根目录运行 `git show 4bb0d546:docs/AGENT_KERNEL_ARCHITECTURE.md` 可读取旧稿。运行 `git ls-tree -r --name-only 4bb0d546 docs/evidence` 可列出该次归档的全部材料。

## 移动端发版

各条记录保留该版的 build、平台、渠道、源码与验证范围。表中日期取原稿文件名。

| 日期 | 版本记录 |
|---|---|
| 2026-09-10 | [移动端 1.0.17（28）打包记录](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_17_20260910.md) |
| 2026-09-15 | [移动端 1.0.19 (30) 发版记录（2026-09-15）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_19_20260915.md) |
| 2026-09-16 | [原生移动端 1.0.20+31：构建与生产联调记录](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_20_20260916.md) |
| 2026-09-16 | [iOS 1.0.21 (32) TestFlight 发布记录](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_21_20260916.md) |
| 2026-09-16 | [iOS 1.0.22 (33)：Ask 卡片滚动修复](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_22_20260916.md) |
| 2026-09-16 | [移动端 1.0.23 (34) 发版记录（2026-09-16）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_23_20260916.md) |
| 2026-09-18 | [移动端 1.0.24 (35) 发布记录（2026-09-18）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_24_20260918.md) |
| 2026-09-28 | [移动端 1.0.25 (36) 发布记录（2026-09-28）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_25_20260928.md) |
| 2026-09-28 | [移动端 1.0.26 (37) 发布记录（2026-09-28）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_26_20260928.md) |
| 2026-09-28 | [移动端 1.0.27 (38) 发布记录（2026-09-28）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_27_20260928.md) |
| 2026-10-10 | [移动端 1.0.32 (43) 发布记录（2026-10-10）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_32_20261010.md) |
| 2026-10-13 | [BossIP 1.0.34（45）更新简介](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_34_20261013.md) |
| 2026-10-14 | [BossIP 1.0.35（46）更新简介](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_35_20261014.md) |
| 2026-10-21 | [BossIP 1.0.36（47）更新说明](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_36_20261021.md) |
| 2026-10-28 | [Android 1.0.39 (50)](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_39_20261028.md) |
| 2026-10-28 | [Android 1.0.40 (51)](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_40_20261028.md) |
| 2026-10-29 | [Android 1.0.41 (52)](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_41_20261029.md) |
| 2026-10-31 | [移动端 iOS 1.0.42 (53) TestFlight 发布记录（2026-10-31）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_42_20261031.md) |
| 2026-10-31 | [移动端 1.0.43 (54) 双端发布记录（2026-10-31）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_43_20261031.md) |
| 2026-11-02 | [App 1.0.44 (55) 发布记录（2026-11-02）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_44_20261102.md) |
| 2026-11-02 | [App 1.0.45 (56) 发布记录（2026-11-02）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_45_20261102.md) |
| 2026-11-02 | [移动端 Light 线测试包 1.1.0 (101) 发布记录（2026-11-02，阶段 A）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_1_0_101_LIGHT_TEST_20261102.md) |
| 2026-11-02 | [移动端 Light 线测试包 1.1.0 (100) Android 发布记录（2026-11-02）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_1_0_LIGHT_TEST_20261102.md) |
| 2026-11-03 | [App 1.0.46 (57) 发布记录（2026-11-03）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_46_20261103.md) |
| 2026-11-03 | [App 1.0.48 (59) 发布记录（2026-11-03）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_48_20261103.md) |
| 2026-11-03 | [App 1.0.49 (60) 发布记录（2026-11-03）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_0_49_20261103.md) |
| 2026-11-04 | [App 1.1.0 (104) Light 线 iOS TestFlight 发布（2026-11-04）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_1_0_20261104.md) |
| 2026-11-08 | [App 1.1.0 (106) + light-test `20261108-light-d6d26ff1`（2026-11-08）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_1_0_106_20261108.md) |
| 2026-11-12 | [App 1.1.0(113) 发版记录（2026-11-12）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_1_0_113_20261112.md) |
| 2026-11-14 | [App 1.2.0(114) 发版记录（2026-11-14）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_2_0_114_20261114.md) |
| 2026-11-15 | [App 1.2.0(115) 发版记录（2026-11-15）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_2_0_115_20261115.md) |
| 2026-11-16 | [App 1.2.0(116) 发版记录（2026-11-16）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_2_0_116_20261116.md) |
| 2026-11-16 | [App 1.2.0(117) 发版记录（2026-11-16）](https://github.com/arkstudio-ai/OpenBox/blob/4bb0d546e14d7a8c6044c2a277c9225a052e3023/docs/MOBILE_RELEASE_1_2_0_117_20261116.md) |
| 2026-12-01 | [BossIP Android 1.2.9（136）更新说明](https://github.com/arkstudio-ai/OpenBox/blob/9d3676c0deb1c4dae0b8b5bf82ea56ece9b99c71/docs/MOBILE_RELEASE_1_2_9_136_20261201.md) |
