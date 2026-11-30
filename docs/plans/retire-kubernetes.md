# 退役 Kubernetes 沙箱及其工作区备份接口

- 状态：已完成（v2 本地代码与配置验证）
- 负责模块：沙箱、容器 Action Server、部署
- 基于：`v2@97a8637b`

## 现状与问题

基线的 Makefile 可以下发 GKE 和 AKS 清单。Kubernetes 沙箱在工作区回收和重建时调用容器的 `POST /backup` 与 `POST /restore`。仓库内对这两个接口的生产调用都来自该实现。当前部署手册中的两个环境均使用无影。[部署拓扑](../DEPLOY.md)

## 目标与范围

后端支持本地 Docker 和无影桌面。退役 Kubernetes 的部署命令、SDK、专属配置以及上述两个容器接口。数据库备份、业务文档的 GCS 存储和无影桌面文件迁移各有独立调用方，继续使用原流程。

## 方案与取舍

配置加载时校验 provider 的两个合法值，避免旧环境意外连接到本地 Docker。容器仍通过隔离文件进程读写 MCP 的 JSON 配置。此次仓库清理无需访问集群或修改持久化数据。[配置](../../backend/core/config.py) · [沙箱装配](../../backend/sandbox/__init__.py) · [文件进程](../../container/file_worker.py)

## 验收

| 场景 | 验证方法与结果 |
|---|---|
| 旧环境配置 | 设置 `SANDBOX_PROVIDER=kubernetes` 后加载配置，校验按预期失败。[配置回归](../../backend/tests/unit/test_config.py) |
| 现行部署与桌面 | 本地 Compose 可解析四个服务及其构建路径。桌面选择、提示词和部署资产定向回归通过。本机 Docker 守护进程未运行，容器启动未验证。 |

## 交付与文档去向

使用旧 provider 的环境须在升级前通过原版本导出并核对工作区。旧后端依赖容器的备份接口，如需回退，应配套恢复先前的后端、沙箱镜像与配置。本次验收限于本地工作树。升级说明由[部署手册](../DEPLOY.md)维护。
