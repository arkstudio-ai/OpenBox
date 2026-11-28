"""When the video workflow's tools are preloaded (B3, agent/intent_packs.py).

The video pack is preloaded when the user asks for video work (or attaches a
video), and pinned while a production or a provider job of the session is
unfinished, so recovery controls never depend on discovery. The tools are
still registered by tool/registry.py. main.py registers ``VideoToolPacks``;
the planner reads the declaration while ``agent_tuning.domain_intent_packs``
is on. Members and trigger match the kernel's legacy table until it goes with
the switch (tests/unit/test_domain_intent_packs.py).
"""
from __future__ import annotations

import re

from agent.intent_packs import IntentPack, IntentRequest, IntentToolPack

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
        registry.add_tool_pack(IntentToolPack("video", VIDEO))
