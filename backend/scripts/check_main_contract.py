"""Read-only inventory check for removed main routes, fields and tool names.

This is a structural guard, not a behavioral-equivalence test. It deliberately
avoids importing application code, loading credentials, or starting services.
Run from any directory with --base pointing at the main revision to preserve.
"""
import argparse
import ast
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[2]
SCOPES = ("backend/api", "backend/tool", "backend/core/config.py", "backend/models")
# Files that moved out of SCOPES; their inventory is compared at the new path.
# The base keeps the flat tool/ layout: former module name -> module on this branch.
TOOL_MOVES = {
    "apply_patch": "tool.builtin.apply_patch",
    "argument_repair": "tool.framework.argument_repair",
    "asset_delivery": "assets.agent_tools.delivery",
    "assistant_tools": "assistant.tools.catalog",
    "autopilot_run": "autopilot.run_tool",
    "bash": "tool.builtin.bash",
    "batch": "tool.framework.batch",
    "browser_action": "tool.builtin.browser_action",
    "browser_mode": "tool.builtin.browser_mode",
    "builtin_catalog": "tool.catalogs.builtin",
    "capability_search": "tool.framework.capability_search",
    "comfy_pool": "video.providers.comfy_pool",
    "computer": "tool.builtin.computer",
    "creator_context": "memory.agent_tools.creator_context",
    "cron_tool": "tool.builtin.cron_tool",
    "desktop_login": "platforms.desktop.login_tool",
    "desktop_publish": "publish.desktop_tool",
    "desktop_takeover": "platforms.desktop.takeover_tool",
    "douyin_publish": "publish.douyin_tool",
    "edit": "tool.builtin.edit",
    "example_pick": "light.tools.example_pick",
    "filetime": "tool.framework.filetime",
    "footage_analyze": "video.tools.footage_analyze",
    "glob_tool": "tool.builtin.glob_tool",
    "grep": "tool.builtin.grep",
    "hot_trends": "trends.tool",
    "image_gen": "image.tools.generate",
    "image_runninghub": "image.providers.runninghub",
    "image_to_pdf": "image.tools.to_pdf",
    "image_volcengine": "image.providers.volcengine",
    "light_gallery": "light.tools.gallery",
    "light_remake": "light.tools.remake",
    "mcp_tool": "mcp.mcp_tool",
    "multiedit": "tool.builtin.multiedit",
    "music_search": "video.tools.music_search",
    "plan": "tool.builtin.plan",
    "platform_plugins": "tool.platform_loader.discovery",
    "plugin_lifecycle": "tool.platform_loader.lifecycle",
    "product_plugin": "tool.catalogs.products",
    "question_tool": "tool.builtin.question_tool",
    "read": "tool.builtin.read",
    "registry": "tool.framework.registry",
    "share_file": "tool.builtin.share_file",
    "skill_manage": "skill.skill_manage",
    "skill_tool": "skill.skill_tool",
    "task": "tool.builtin.task",
    "todo_tool": "tool.builtin.todo_tool",
    "tool": "tool.framework.tool",
    "truncation": "tool.framework.truncation",
    "video_analyze": "video.tools.analyze",
    "video_comfyui": "video.providers.comfyui",
    "video_compose": "video.tools.compose",
    "video_model_card": "video.tools.model_card",
    "video_production": "video.tools.production",
    "video_providers": "video.providers.router",
    "video_runninghub": "video.providers.runninghub",
    "video_template": "video.storyboard_template",
    "view_image": "tool.builtin.view_image",
    "web_fetch": "tool.builtin.web_fetch",
    "web_search": "tool.builtin.web_search",
    "write": "tool.builtin.write",
}
MOVED = {
    **{f"backend/tool/{name}.py": f"backend/{target.replace('.', '/')}.py" for name, target in TOOL_MOVES.items()},
    "backend/tool/memory_tools.py": "backend/memory/tools.py",
}
SCOPES += tuple(path for path in MOVED.values() if not path.startswith("backend/tool/"))


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True)


def inventory(source):
    result = {"routes": set(), "model_fields": set(), "builtin_tools": set()}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if (isinstance(decorator, ast.Call)
                        and isinstance(decorator.func, ast.Attribute)
                        and decorator.func.attr in {"get", "post", "put", "patch", "delete", "websocket"}
                        and decorator.args
                        and isinstance(decorator.args[0], ast.Constant)):
                    result["routes"].add((ast.unparse(decorator.func.value),
                                          decorator.func.attr, decorator.args[0].value))
        if isinstance(node, ast.ClassDef) and any(
            "BaseModel" in ast.unparse(base) or "Args" in ast.unparse(base) for base in node.bases
        ):
            result["model_fields"].update(
                (node.name, field.target.id) for field in node.body
                if isinstance(field, ast.AnnAssign) and isinstance(field.target, ast.Name)
            )
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "define_tool" and node.args
                and isinstance(node.args[0], ast.Constant)):
            result["builtin_tools"].add(node.args[0].value)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args()
    base = git("rev-parse", "--verify", f"{args.base}^{{commit}}").strip()
    files = git("ls-tree", "-r", "--name-only", base, *SCOPES).splitlines()
    counts = {"routes": 0, "model_fields": 0, "builtin_tools": 0}
    missing = []
    for filename in files:
        if not filename.endswith(".py"):
            continue
        previous = inventory(git("show", f"{base}:{filename}"))
        path = ROOT / MOVED.get(filename, filename)
        current = inventory(path.read_text()) if path.exists() else {key: set() for key in counts}
        for kind, items in previous.items():
            counts[kind] += len(items)
            missing.extend({"file": filename, "kind": kind, "missing": item}
                           for item in sorted(items - current[kind]))
    print(json.dumps({"baseline": base, "counts": counts, "missing": missing},
                     indent=2, ensure_ascii=False))
    return bool(missing)


if __name__ == "__main__":
    raise SystemExit(main())
