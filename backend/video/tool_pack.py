"""Video tool definitions, model switching card and intent-based preloading."""
from __future__ import annotations

import re

from agent.tools.intent_packs import IntentPack, IntentRequest, IntentToolPack

_VIDEO_ATTACHMENTS = frozenset({"video", "mp4", "mov", "m4v", "quicktime"})
# 你拍我剪 speaks of cutting footage, not of video: 「素材传好了，帮我剪」「就这么剪」.
_VIDEO_WORK = re.compile(r"视频|短片|口播|成片|video|字幕|逐字稿|剪辑|剪成|帮我剪|这么剪|素材")


def _requested(request: IntentRequest) -> bool:
    return bool(request.attachment_kinds & _VIDEO_ATTACHMENTS) or bool(_VIDEO_WORK.search(request.text))


VIDEO = IntentPack(
    "video",
    (
        # Generate, recover and deliver first: an in-progress production needs
        # these to fetch completed clips without resubmitting (and paying) again.
        "video_generate",
        "share_file",
        "video_compose",
        "music_search",
        "video_transcribe",
        "video_analyze",
        "footage_analyze",
        "creator_context",
        "image_gen",
        "hot_trends",
        "desktop_publish",
        "autopilot_run",
        "example_pick",
    ),
    when_requested=_requested,
    when_active=lambda signals: signals.has_active_video_production or signals.has_active_video_job,
    # Paid video outputs come first when packs compete for budget.
    order=90, precedence=0,
)


class VideoToolPacks:
    """Plugin registering the video tool pack (agent/extensions.py ``Plugin``)."""

    name = "video"

    def register(self, registry) -> None:
        from video.tools.model_card import CARD
        registry.add_card_kind(CARD)
        registry.add_tool_catalog(VideoToolCatalog())
        registry.add_tool_pack(IntentToolPack("video", VIDEO))


class VideoToolCatalog:
    name = "video"
    insert_before = "computer"

    def activity_reader(self, user_id, session_id):
        from video.exposure import activity_reader
        return activity_reader(user_id, session_id)

    def tools(self):
        from video.tools.production import video_generate_tool, video_transcribe_tool
        from video.tools.compose import video_compose_tool
        from video.tools.music_search import music_search_tool
        from video.tools.analyze import video_analyze_tool
        from video.tools.footage_analyze import footage_analyze_tool

        return [video_generate_tool, video_transcribe_tool, video_compose_tool, music_search_tool, video_analyze_tool, footage_analyze_tool]
