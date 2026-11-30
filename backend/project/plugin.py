"""The project brief as a kernel prompt section (4bb0d546:docs/kernel-refactor/billing-plugin.md).

``agent.loop._build_system_prompt`` used to import ``project.brief`` and
append the owner's brief between the plugin sections ordered below
``PROMPT_ORDER_PROJECT_BRIEF`` and the rest. The section has that order, so it
renders first among the rest: the same place, the same text, the same
condition (an ordinary session of a user in a project) and the same failure
handling (a debug line on the loop's logger, and no brief).
"""
from __future__ import annotations

from agent.extensions import PROMPT_ORDER_PROJECT_BRIEF
from core.log import create_logger

# The line the loop logged before the brief became a section.
_loop_log = create_logger("agent.loop")


class ProjectBriefSection:
    name = "project.brief"
    order = PROMPT_ORDER_PROJECT_BRIEF

    async def render(self, request) -> str | None:
        if not (request.session_kind == "normal" and request.user_id and request.project_id):
            return None
        try:
            from project.brief import brief_block
            return await brief_block(user_id=request.user_id, project_id=request.project_id)
        except Exception as e:
            _loop_log.debug(f"Could not load project brief: {e}")
            return None


class ProjectPlugin:
    name = "project"

    def register(self, registry) -> None:
        registry.add_prompt_section(ProjectBriefSection())
