"""The platform's built-in tools as a catalog the entry point registers (agent.extensions.ToolCatalog).

``tool/registry.py`` imported every one of these modules itself; the list, its
order (which is the registry's iteration order, and so the order tools reach
the model) and the moment of the imports (inside ``register_builtin_tools()``)
are unchanged. When a product's tools move into its own package they leave
this list for that package's tool pack (docs/KERNEL_DSH_COMPARISON_20261128.md
section 16).
"""
from __future__ import annotations


class BuiltinTools:
    name = "builtin"

    def patch_targets(self, args):
        from agent.execution_space import PathTarget
        from tool.apply_patch import parse_patch
        return [PathTarget(path=op["path"], allow_missing=op["type"] in {"add", "delete"})
                for op in parse_patch(args.get("patch", ""))]

    def tools(self) -> list:
        from tool.bash import bash_tool
        from tool.read import read_tool
        from tool.write import write_tool
        from tool.edit import edit_tool
        from tool.apply_patch import apply_patch_tool
        from tool.glob_tool import glob_tool
        from tool.grep import grep_tool
        from tool.task import task_tool
        from tool.batch import batch_tool
        from tool.question_tool import question_tool
        from tool.todo_tool import todo_write_tool, todo_read_tool
        from tool.plan import plan_enter_tool, plan_exit_tool
        from tool.web_fetch import web_fetch_tool
        from tool.web_search import web_search_tool
        from tool.invalid import invalid_tool
        from tool.multiedit import multiedit_tool
        from tool.cron_tool import cron_tool
        from tool.view_image import view_image_tool
        from tool.share_file import share_file_tool
        from tool.image_gen import image_gen_tool
        from tool.image_to_pdf import image_to_pdf_tool
        from tool.example_pick import example_pick_tool
        from tool.light_production_form import light_production_form_tool
        from tool.media_template import media_template_tool
        from tool.light_remake import light_remake_tool, light_wan_story_tool
        from tool.light_gallery import gallery_tool
        from tool.computer import computer_tool
        from tool.browser_mode import browser_mode_tool
        from tool.browser_action import browser_action_tool
        from tool.skill_manage import skill_manage_tool
        from tool.creator_context import creator_context_tool
        from tool.assistant_tools import assistant_tools
        from tool.capability_search import capability_search_tool
        from tool.video_production import video_generate_tool, video_transcribe_tool
        from tool.video_compose import video_compose_tool
        from tool.music_search import music_search_tool
        from tool.video_analyze import video_analyze_tool
        from tool.footage_analyze import footage_analyze_tool
        from tool.hot_trends import hot_trends_tool
        from tool.desktop_publish import desktop_publish_tool
        from tool.autopilot_run import autopilot_run_tool
        from tool.douyin_publish import douyin_publish_tool
        from tool.desktop_login import desktop_login_tool
        from tool.desktop_takeover import desktop_takeover_tool

        return [
            bash_tool, read_tool, write_tool, edit_tool, apply_patch_tool,
            glob_tool, grep_tool, task_tool, batch_tool, question_tool,
            todo_write_tool, todo_read_tool, plan_enter_tool, plan_exit_tool,
            web_fetch_tool, web_search_tool, invalid_tool,
            multiedit_tool, cron_tool, view_image_tool, share_file_tool, image_gen_tool, image_to_pdf_tool, example_pick_tool,
            light_production_form_tool, media_template_tool, light_remake_tool, light_wan_story_tool, gallery_tool,
            video_generate_tool, video_transcribe_tool, video_compose_tool, music_search_tool, video_analyze_tool, footage_analyze_tool, hot_trends_tool, desktop_publish_tool, autopilot_run_tool,
            computer_tool, browser_mode_tool, browser_action_tool, skill_manage_tool,
            creator_context_tool, capability_search_tool, douyin_publish_tool, desktop_login_tool,
            *assistant_tools,
            desktop_takeover_tool,
        ]


class BuiltinToolsPlugin:
    name = "tool.builtin"

    def register(self, registry) -> None:
        from skill.tool_catalog import SkillToolCatalog
        from mcp.tool_catalog import MCPToolCatalog

        registry.add_tool_catalog(BuiltinTools())
        registry.add_tool_catalog(SkillToolCatalog())
        registry.add_tool_catalog(MCPToolCatalog())
