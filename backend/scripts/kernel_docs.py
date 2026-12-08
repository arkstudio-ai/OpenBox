"""Write or check the generated kernel pages.

    cd backend && uv run python scripts/kernel_docs.py            # exit 1 when a page is stale
    cd backend && uv run python scripts/kernel_docs.py --write    # rewrite them

docs/kernel-refactor/layers.md is generated whole from backend/layers.toml
(standard library only). The marked tables in docs/kernel-refactor/plugin-interfaces.md
come from the code: each dispatcher's declared failure policy
(agent.extensions.DISPATCHERS) and what the required production plugins register
(backend/kernel_plugins.py); rendering them imports the backend, so they need
the project environment. tests/unit/test_kernel_import_direction.py and
tests/unit/test_kernel_structure.py fail while a committed page differs from
what this script renders.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
REPOSITORY = BACKEND.parent
LAYER_PAGE = REPOSITORY / "docs/kernel-refactor/layers.md"
PLUGIN_PAGE = REPOSITORY / "docs/kernel-refactor/plugin-interfaces.md"
sys.path.insert(0, str(BACKEND))

COMMAND = "cd backend && uv run python scripts/kernel_docs.py --write"


def _code(names) -> str:
    return " ".join(f"`{name}`" for name in names)


def render_layer_page() -> str:
    """docs/kernel-refactor/layers.md from backend/layers.toml."""
    from tests.unit import test_kernel_import_direction as guard

    data = guard.DATA
    titles = {layer["name"]: f"{layer['title']}（{layer['name']}）" for layer in data["layers"]}
    short = {layer["name"]: layer["title"] for layer in data["layers"]}
    lines = [
        "# 后端分层",
        "",
        f"<!-- 由 backend/scripts/kernel_docs.py 从 backend/layers.toml 生成，不要手改。改完 layers.toml 运行 `{COMMAND}`。 -->",
        "",
        "后端的每个顶层包属于一层，层表只写在[分层数据](../../backend/layers.toml)里。"
        "`make check-kernel` 按它检查两个方向的导入，两份基线都只减不增："
        "有「可导入」一栏的层，文件只能导入列出的层（[向上导入基线](../../backend/tests/unit/kernel_import_baseline.txt)）；"
        "内核以外的包只能导入[内核公开接口](#内核公开接口)列出的模块和名字，"
        "任何下划线开头的名字都不行（[进入内核的导入基线](../../backend/tests/unit/kernel_reverse_import_baseline.txt)）。"
        "函数内导入、`TYPE_CHECKING` 下的导入和字面量模块名的动态导入都计入。"
        "[检查规则](../../backend/tests/unit/test_kernel_import_direction.py) · [内核架构](../architecture.md)",
        "",
        "## 层",
        "",
        "自下而上排列。",
        "",
        "| 层 | 包 | 职责 | 可导入 |",
        "|---|---|---|---|",
    ]
    for layer in data["layers"]:
        allowed = "、".join(short[name] for name in guard.LAYER_ORDER if name in layer.get("may_import", ()))
        lines.append(f"| {titles[layer['name']]} | {_code(layer['packages'])} | {layer['role']} | "
                     f"{allowed or '不检查'} |")
    lines += [
        "",
        f"不分层：{_code(data['not_layered'])}。它们不是运行时代码，任何层都不导入。",
        "",
        "## `tool/` 与按模块划分的层",
        "",
        "`tool/` 按子目录分层，子目录里的文件都属于该子目录的层。下表之外的模块随所在顶层包。",
        "",
        "| 位置 | 层 |",
        "|---|---|",
        f"| `tool/` 根目录（{'、'.join(f'`{name}.py`' for name in data['tool']['root_modules'])}） | "
        f"{titles[data['tool']['root_layer']]} |",
    ]
    lines += [f"| `tool/{name}/` | {titles[layer]} |" for name, layer in data["tool"]["packages"].items()]
    lines += [f"| `{module}` | {titles[layer]} |" for module, layer in data["modules"].items()]
    lines += [
        "",
        "## 内核公开接口",
        "",
        "内核以外的包可以导入的内核模块。标「全部公开名字」的模块，下划线开头以外的名字都可以导入；"
        "是包的，它的子模块也可以。其余模块只开放列出的名字，整模块导入也算越界。"
        "新增条目是为了给内核定接口，不是为了放行一条新导入。",
        "",
        "| 模块 | 可导入的名字 |",
        "|---|---|",
    ]
    for module, names in data["kernel_public"].items():
        lines.append(f"| `{module}` | {'全部公开名字' if names == '*' else '、'.join(f'`{name}`' for name in names)} |")
    lines += [
        "",
        "## 同属一个产品的包",
        "",
        "同一产品内的包互相导入不算产品之间的依赖。",
        "",
        "| 产品 | 包 | 说明 |",
        "|---|---|---|",
    ]
    lines += [f"| {product['name']} | {_code(product['packages'])} | {product['note']} |"
              for product in data["products"]]
    lines += [
        "",
        "## 容易误解的名字",
        "",
        "| 名字 | 实际 |",
        "|---|---|",
    ]
    lines += [f"| `{item['name']}` | {item['note']} |" if "/" in item["name"] or "." in item["name"]
              else f"| {item['name']} | {item['note']} |" for item in data["names"]]
    return "\n".join(lines) + "\n"


def _dispatchers():
    import importlib
    import pkgutil

    import agent.extensions as package
    from agent.extensions.registry import DISPATCHERS

    for module in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"{package.__name__}.{module.name}")
    return DISPATCHERS


def render_failure_policies() -> str:
    """The failure policy table: each module's dispatchers under their declared policy, in source order."""
    from agent.extensions.registry import FAILURES

    by_module: dict[str, dict[str, list[str]]] = {}
    for item in sorted(_dispatchers().values(), key=lambda item: (item.module, item.line)):
        by_module.setdefault(item.module, {}).setdefault(item.failure, []).append(item.name)
    lines = ["| 策略 | 含义 |", "|---|---|", *(f"| `{name}` | {meaning} |" for name, meaning in FAILURES.items()), "",
             "| 模块 | " + " | ".join(f"`{name}`" for name in FAILURES) + " |",
             "|---|" + "---|" * len(FAILURES)]
    for module, policies in by_module.items():
        source = f"../../backend/{module.replace('.', '/')}.py"
        cells = ["、".join(f"`{name}`" for name in policies.get(failure, ())) for failure in FAILURES]
        lines.append(f"| [`{module.rpartition('.')[2]}`]({source}) | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def render_required_registrations() -> str:
    """What each required production plugin registers, by slot, with the optional methods each implements.

    Then the lifecycle hooks it defines and the background services it declares.
    """
    from agent.extensions.registry import lifecycle_hooks
    from kernel_plugins import production_extensions

    registry = production_extensions()
    lines = ["| 插件 | 登记（槽位：名字及实现的可选方法） |", "|---|---|"]
    for plugin in registry.plugins:
        if plugin.name not in registry.required_plugins:
            continue
        by_slot: dict[str, list[str]] = {}
        for item in registry.required_registrations():
            if item.plugin == plugin.name:
                members = f"（{_code(item.members)}）" if item.members else ""
                by_slot.setdefault(item.slot, []).append(f"`{item.name}`{members}")
        rows = [f"`{slot}`：{'、'.join(names)}" for slot, names in by_slot.items()]
        hooks = lifecycle_hooks(plugin)
        if hooks:
            services = sorted(getattr(plugin, "background_services", ()))
            rows.append(f"生命周期：{_code(hooks)}" + (f"（后台服务 {_code(services)}）" if services else ""))
        cells = "<br>".join(rows)
        lines.append(f"| `{plugin.name}` | {cells} |")
    optional = [plugin.name for plugin in registry.plugins if plugin.name not in registry.required_plugins]
    lines += ["", f"可选插件：{_code(optional) or '无'}。"]
    return "\n".join(lines) + "\n"


def _section(key: str) -> re.Pattern:
    """A generated section: from its opening marker comment to ``<!-- /generated:key -->``."""
    return re.compile(rf"(<!-- generated:{key} .*?-->\n)(.*?)(<!-- /generated:{key} -->)", re.S)


#: (page, section key or None for the whole page, render) for every generated text.
GENERATED = (
    (LAYER_PAGE, None, render_layer_page),
    (PLUGIN_PAGE, "failure-policies", render_failure_policies),
    (PLUGIN_PAGE, "required-registrations", render_required_registrations),
)


def rendered(page: Path) -> str:
    """``page`` as this script would write it."""
    text = None
    for target, key, render in GENERATED:
        if target != page:
            continue
        if key is None:
            text = render()
        else:
            current = text if text is not None else page.read_text(encoding="utf-8")
            found = _section(key).search(current)
            if found is None:
                raise ValueError(f"{page.relative_to(REPOSITORY)} lacks the markers of the generated section {key!r}")
            text = current[:found.start(2)] + render() + current[found.end(2):]
    return text


def pages() -> list[Path]:
    return list(dict.fromkeys(page for page, _key, _render in GENERATED))


def is_current(page: Path) -> bool:
    return page.exists() and page.read_text(encoding="utf-8") == rendered(page)


def stale() -> list[Path]:
    """The generated pages whose committed text differs from what is rendered now."""
    return [page for page in pages() if not is_current(page)]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="rewrite the stale pages")
    args = parser.parse_args(argv)
    outdated = stale()
    for page in outdated:
        if args.write:
            page.write_text(rendered(page), encoding="utf-8")
            print(f"Wrote {page.relative_to(REPOSITORY)}")
        else:
            print(f"Stale: {page.relative_to(REPOSITORY)} (run `{COMMAND}`)")
    if not outdated:
        print("The generated pages are current.")
    return 1 if outdated and not args.write else 0


if __name__ == "__main__":
    sys.exit(main())
