# ADR-0003 搬移后的模块只按所属包导入，删除 `tool.*` 旧路径

- 状态：已接受
- 日期：2026-12-09 · 决策方：v2 Agent 内核与工具运行时
- 关联：取代 [ADR-0002](0002-kernel-module-compatibility.md) 中保留 `tool.*` 旧名的部分 · [第六次审查修复计划 X5](../plans/v2-review6-fixes.md#六记录与结构)

## 背景与约束

[ADR-0002](0002-kernel-module-compatibility.md) 为搬移的模块保留旧路径，让旧路径懒加载同一个模块对象。`agent.*` 与 `session.*` 的旧名已于 12-08 删除。`tool.*` 还有 61 个旧名，生产代码不经它们导入，只有测试在用。上一轮修复计划把这组旧名留到运维清点出各主机的平台插件目录为止，但清点一直没有做。别名表每多保留一天，分层扫描器、结构检查和 wheel 测试就要多处理一层间接导入。

受影响的调用方是管理员安装在后端工作目录下的平台插件：`.openbox/plugins/<名字>/plugin.json` 声明的插件和 `.openbox/tools/*.py`（或 `.openagent/tools/*.py`）中的旧式插件。按 v2 之前的写法，它们从 `tool.tool` 导入 `ToolInfo`、`ToolResult`、`define_tool`。

## 比较过的选项

| 方案 | 后果 |
|---|---|
| 维持现状，等清点 | 别名表和扫描器里的别名换算继续存在，清点没有负责人和时间。 |
| 只保留 `tool.tool` 一个旧名 | 别名机制（`core/module_aliases.py`）和分层检查里的换算都要保留，只为一个未确认存在的调用方。 |
| 全部删除，发布前检查插件目录 | 仓库内只剩规范路径。按旧路径导入的插件在加载时失败并记警告，其他插件照常加载。 |

## 决定与理由

删除 61 个 `tool.*` 旧名和别名机制，模块只按所属包导入。仓库内没有经旧路径的生产导入，插件目录不在仓库和部署配置里，检查放到发布步骤里做一次比长期保留别名的成本低。

## 后果与验证

- 平台插件改为从 `tool.framework.tool` 导入工具类型。其他旧名对应的位置见 [check_main_contract.py](../../backend/scripts/check_main_contract.py) 的 `TOOL_MOVES`，它仍用这张表把 main 的旧文件映射到新位置做比对。
- 发布前按[部署手册](../DEPLOY.md#一两套环境)「发布 v2 前」一节检查各主机的插件目录。漏改的插件加载失败，日志为 `Failed to stage platform plugin`，依赖它的插件随之失败，其余插件不受影响。
- 以后搬移模块时一次改完仓库内的导入和打桩，不再加别名。[旧路径已删除的检查](../../backend/tests/unit/test_kernel_structure.py) · [平台插件测试](../../backend/tests/unit/test_platform_plugins.py)
