# OpenBox 仓库开发约定

本页适用于整个仓库。修改后端时一并遵循[后端开发约定](backend/AGENTS.md)。在多工作树中，先用 `git status --short --branch` 核对分支和已有修改，将本次编辑限定在用户指定的工作树。

## 代码放在哪里

| 改动 | 归属与入口 |
|---|---|
| Agent、工具与产品能力 | `backend/agent/` 编排回合与单步，模型、上下文、步内工具和扩展按子包维护。工具框架、通用实现、平台加载器分别在 `backend/tool/` 的 `framework/`、`builtin/`、`platform_loader/`。Light、Assistant、图片与视频的工具分别随 `backend/` 下的 `light/`、`assistant/`、`image/`、`video/` 维护。生产插件在 [kernel_plugins.py](backend/kernel_plugins.py) 装配。 |
| 后端 API 与持久化 | HTTP 路由放在 `backend/api/`，业务规则随所属模块维护。修改持久化格式时，一起核对模型、对应的数据库迁移和读取旧数据的入口。 |
| Web 与移动端 | Web 使用 `frontend-v2/src/`，Flutter 使用 `mobile/lib/`。两端都在 `app/` 装配应用，在 `features/` 放业务，在 `shared/` 放跨功能共用的基础能力。Web 的路由页面放在 `src/routes/`。具体分层见 [Web 工程规范](frontend-v2/docs/ENGINEERING_SPEC.md)和[移动端开发指南](mobile/README.md)。 |
| 沙箱、浏览器扩展与部署 | 后端选择和调用沙箱的代码在 `backend/sandbox/`，执行环境内的服务在 `container/`。浏览器扩展源码在 `extension/`。本地启动入口见根目录 [Makefile](Makefile) 和 [Compose 配置](docker-compose.yml)，环境专用的配置和运维脚本归 `deploy/`。 |

新文件先在已有模块中找归属。某个功能独用的模型、组件和辅助函数与该功能放在一起。拆包时随真实调用方迁入实现，避免预建空目录。现行后端边界见[内核架构](docs/architecture.md)，迁移记录见[内核重构计划](docs/plans/agent-kernel-refactor.md)。

## 代码怎么写

- **沿用领域名称。** 类型、字段和函数沿用同模块的命名与类型约定。同一概念在 API、事件和客户端保持一致。注释解释调用顺序、兼容原因或事务约束。
- **按调用方需要的能力设计接口。** 能用现有函数完成的逻辑直接调用。需要替换模型、工具或产品策略时，先找已有协议，由调用方传入实现或在生产入口注册。例如，新增 Light 制作规则时先查 Light 已实现的钩子，避免在 Agent 主循环增加产品分支。[插件契约](docs/kernel-refactor/plugin-interfaces.md)
- **明确谁负责写入和重试。** 涉及任务恢复、计费或外部调用时，写清谁提交事务、用什么标识去重、超时后从哪里确认结果。修改对外接口时，核对实际调用方及存量会话、事件或客户端依赖的语义。
- **清理沿调用链做。** 移动或删除模块前，除静态导入外，检查路由、插件注册、配置字符串、构建脚本和运维入口。同步移除专用依赖、修正引用。临时 demo、运行缓存和可重新生成的发布包放在工作树外或加入对应的忽略规则，测试样本随使用它的测试维护。

## 测试偏好

只运行本次改动直接相关的定向测试和必要回归。仅在用户明确要求时运行全量测试。下表给出可执行的例子，按改动替换测试文件或用例。

| 改动范围 | 运行目录 | 定向命令示例 |
|---|---|---|
| 后端配置 | `backend/` | `uv run --extra test pytest tests/unit/test_config.py -q` |
| 内核文件 | 仓库根目录 | 在相关行为测试之外运行 `make check-kernel`，覆盖依赖方向、结构、执行空间、单轮 SQL 预算和两种开关组合的回放 |
| Web 路由 | `frontend-v2/` | `npm test -- src/app/router/guards.test.tsx` |
| Flutter 路由 | `mobile/` | `flutter test test/app/auth_redirect_test.dart` |
| 浏览器扩展 | `extension/` | `npm run test:run -- __tests__/TabManager.test.ts` |

修复缺陷时，优先通过用户或调用方实际使用的入口复现。现有测试覆盖不到时，补一个能区分修复前后行为的用例。纯文档调整核对相对链接、标题锚点与命令路径即可。

## AI 何时写设计

| 遇到的决定 | 使用哪份文档 |
|---|---|
| 行为明确的局部修复、改名或文案调整 | 在 PR 或任务回复记录改动与验证结果即可。 |
| 要决定用户行为、跨模块接口、数据迁移、发布开关或重试恢复流程 | 按[变更设计模板](docs/templates/change-design.md)写入 `docs/plans/<主题>.md`。同一主题只有一份活跃主稿，评审、实施和验收都更新它。 |
| 需要评审界面状态、交互或动效 | 可用 `docs/plans/<主题>.html` 作为主稿，沿用变更设计提纲并标明演示数据。若 HTML 只是原型附件，由主稿相对链接，索引只登记主稿。 |
| 选择会长期约束后续实现，例如插件事务边界或持久化协议 | 按 [ADR 模板](docs/templates/adr.md)写入 `docs/decisions/NNNN-<主题>.md`，一份记录一项决定。适用已有 ADR 时直接引用。决定改变时新写 ADR，并与原记录互链。 |

## 文档归类与收尾

- 当前行为归对应模块手册，跨模块依赖从[架构说明](docs/architecture.md)进入，部署和恢复归[部署手册](docs/DEPLOY.md)。新增现行文档从[文档目录](docs/README.md)按主题登记。
- 变更设计在[计划状态索引](docs/README.md#计划状态)登记依据与下一步。按事实标记「草案」「已采纳」「实施中」「待验收」「已完成」。依据不足用「待核实」，「已搁置」写明重启条件，「已取代」链接继任稿。
- 交付时同步更新受影响的手册，分别记录代码落地、验证环境和实际发布情况。长期维护的交互示例由模块手册链接。过程稿、截图和验收样本随主稿或固定提交回查，需长期检索的材料登记到[历史索引](docs/history.md)。
