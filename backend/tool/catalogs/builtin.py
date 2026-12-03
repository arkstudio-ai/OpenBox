"""Platform tools and their trusted permission targets, installed at application startup."""
from __future__ import annotations


class BuiltinTools:
    name = "builtin"

    def patch_targets(self, args):
        from agent.execution_space import PathTarget
        from tool.builtin.apply_patch import parse_patch
        return [PathTarget(path=op["path"], allow_missing=op["type"] in {"add", "delete"})
                for op in parse_patch(args.get("patch", ""))]

    def tools(self) -> list:
        from tool.builtin.bash import bash_tool
        from tool.builtin.read import read_tool
        from tool.builtin.write import write_tool
        from tool.builtin.edit import edit_tool
        from tool.builtin.apply_patch import apply_patch_tool
        from tool.builtin.glob_tool import glob_tool
        from tool.builtin.grep import grep_tool
        from tool.builtin.task import task_tool
        from agent.extensions import extensions
        from tool.framework.batch import batch_with_guidance
        from tool.builtin.question_tool import question_tool
        from tool.builtin.todo_tool import todo_write_tool, todo_read_tool
        from tool.builtin.plan import plan_enter_tool, plan_exit_tool
        from tool.builtin.web_fetch import web_fetch_tool
        from tool.builtin.web_search import web_search_tool
        from tool.framework.invalid import invalid_tool
        from tool.builtin.multiedit import multiedit_tool
        from tool.builtin.cron_tool import cron_tool
        from tool.builtin.view_image import view_image_tool
        from tool.builtin.share_file import share_file_tool
        from tool.builtin.computer import computer_tool
        from tool.builtin.browser_mode import browser_mode_tool
        from tool.builtin.browser_action import browser_action_tool
        from skill.skill_manage import skill_manage_tool
        from memory.agent_tools.creator_context import creator_context_tool
        from tool.framework.capability_search import capability_search_tool
        from platforms.desktop.login_tool import desktop_login_tool
        from platforms.desktop.takeover_tool import desktop_takeover_tool

        batch = batch_with_guidance(tuple(
            catalog.batch_guidance() for catalog in extensions().tool_catalogs if hasattr(catalog, "batch_guidance")
        ))
        return [
            bash_tool, read_tool, write_tool, edit_tool, apply_patch_tool, glob_tool, grep_tool, task_tool,
            batch, question_tool, todo_write_tool, todo_read_tool, plan_enter_tool, plan_exit_tool,
            web_fetch_tool, web_search_tool, invalid_tool, multiedit_tool, cron_tool, view_image_tool,
            share_file_tool, computer_tool, browser_mode_tool, browser_action_tool, skill_manage_tool,
            creator_context_tool, capability_search_tool, desktop_login_tool,
            desktop_takeover_tool,
        ]


class BuiltinToolsPlugin:
    name = "tool.builtin"

    def register(self, registry) -> None:
        from skill.selection import SelectedSkillProjection
        from skill.tool_catalog import SkillToolCatalog
        from mcp.tool_catalog import MCPToolCatalog

        from cron.confirmation import ScheduleCreation

        registry.add_question_continuation(ScheduleCreation())
        registry.add_tool_catalog(BuiltinTools())
        registry.add_tool_catalog(SkillToolCatalog())
        registry.add_history_projection(SelectedSkillProjection())
        registry.add_tool_catalog(MCPToolCatalog())
