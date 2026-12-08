"""Video production tools and their model-facing cards."""
from agent.extensions import plugin_state, set_plugin_state

#: Result metadata a video tool's call keeps in history: the job and provider task to recover, its asset and status.
VIDEO_RESULT_METADATA = frozenset({
    "asset_id", "count", "guided_action_finished", "http_status", "job_id", "provider_task_id",
})

#: What a Light turn binds to the step's ToolContext for these tools, in its
#: plugin state (light.workflow, light.finecut): whether the step renders the
#: App's confirmed production (an App submission, or the same render resumed by
#: the backend), and the language of its copy and spoken lines, which also
#: applies to later edits in the conversation.
GUIDED_RENDER_KEY = "video.guided_render"
OUTPUT_LANGUAGE_KEY = "video.output_language"


def guided_video_render(ctx) -> bool:
    return plugin_state(ctx, GUIDED_RENDER_KEY, False)


def set_guided_video_render(ctx, value: bool) -> None:
    set_plugin_state(ctx, GUIDED_RENDER_KEY, value)


def production_output_language(ctx) -> str:
    return plugin_state(ctx, OUTPUT_LANGUAGE_KEY, "")


def set_production_output_language(ctx, language: str) -> None:
    set_plugin_state(ctx, OUTPUT_LANGUAGE_KEY, language)
