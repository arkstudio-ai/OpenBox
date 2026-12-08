"""Video tool definitions, model switching card and intent-based preloading."""
from __future__ import annotations

import re

from agent.tools.intent_packs import IntentPack, IntentRequest, IntentToolPack
from assets.media_intent import affirmed, requests_media_work, requests_redelivery

_VIDEO_ATTACHMENTS = frozenset({"video", "mp4", "mov", "m4v", "quicktime"})
# 你拍我剪 speaks of cutting footage, not of video: 「素材传好了，帮我剪」「就这么剪」.
_VIDEO_WORK = re.compile(r"视频|短片|口播|成片|video|字幕|逐字稿|剪辑|剪成|帮我剪|这么剪|素材|footage|clip\b|phụ đề")


_VIDEO_ACTION = re.compile(
    r"生成|制作|做|创建|拍|剪|复刻|合成|分析|转录|提取|加字幕|加配乐|拼接|导出|发布|来一|"
    r"\b(?:make|create|generate|produce|edit|compose|trim|transcribe|analy[sz]e|export|publish|render)\b|"
    r"tạo|dựng|chỉnh sửa|ghép|cắt"
)


# Existing footage, multiple shots, or post-production can need several controls at once.
_VIDEO_WORKFLOW = re.compile(
    r"剪|配乐|字幕|逐字稿|分镜|拼接|转场|多镜|多段|口播|素材|项目|脚本|发布|导出|"
    r"\b(?:edit(?:ing)?|montage|captions?|subtitles?|storyboard|project|script|publish|compose|music|footage|multi[- ]?shot|transcrib\w*)\b|"
    r"phụ đề|chỉnh sửa|dựng phim|nhạc nền|đăng video"
)


def _requested_pack(request: IntentRequest) -> str | None:
    work = requests_media_work(request.text, _VIDEO_WORK, _VIDEO_ACTION)
    attached = bool(request.attachment_kinds & _VIDEO_ATTACHMENTS)
    if attached and (work or not requests_redelivery(request.text)):
        return "video"
    if work:
        return "video" if affirmed(request.text, _VIDEO_WORKFLOW) else "video_clip"
    return None


CLIP = IntentPack(
    "video_clip", ("video_generate",),
    when_requested=lambda request: _requested_pack(request) == "video_clip",
    when_active=lambda signals: signals.only_standalone_video_jobs and not signals.has_active_video_production,
    order=89,
)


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
    when_requested=lambda request: _requested_pack(request) == "video",
    when_active=lambda signals: signals.has_active_video_production or (signals.has_active_video_job and not signals.only_standalone_video_jobs),
    # Paid video outputs come first when packs compete for budget.
    order=90, precedence=0,
)


class VideoToolPacks:
    """Plugin registering the video tool pack (agent/extensions.py ``Plugin``).

    Its lifecycle re-drives direct video finalizations a stopped process left
    (after the scheduler started, cron/plugin.py) and runs the shot review worker.
    """

    name = "video"
    background_services = frozenset({"shot_review"})

    def register(self, registry) -> None:
        from agent.extensions.contracts import InboxSubscription
        from agent.extensions.inbox import ClaimedInputs, InputOptions
        from video.tools.model_card import CARD, apply_composer_pick, take_composer_pick
        from video.review_quote import VideoReviewQuote
        registry.add_card_kind(CARD)
        registry.add_inbox_handler(InputOptions, InboxSubscription("video.composer_pick", take_composer_pick))
        registry.add_inbox_handler(ClaimedInputs, InboxSubscription("video.composer_pick", apply_composer_pick))
        # Asking for another video model than the conversation's files the switch card.
        registry.add_question_tools({"video_generate"})
        registry.add_spending_tool("video_generate", {"submit"})
        registry.add_spending_tool("video_compose", {"submit", "replace_music"})
        registry.add_question_interaction(VideoReviewQuote())
        registry.add_tool_catalog(VideoToolCatalog())
        registry.add_tool_pack(IntentToolPack("video", CLIP, VIDEO))

    async def startup(self, app) -> None:
        # Re-drive direct video finalizations stranded by a previous process
        # exit (multi-user mode). The periodic sweep piggybacks on the cron
        # timer tick; this pass lets provider-completed jobs converge promptly.
        from core.config import get_config
        if not get_config().jwt_secret:
            return
        try:
            from video.job_recovery import schedule_startup_recovery
            schedule_startup_recovery()
        except Exception as e:
            from core.log import create_logger
            create_logger("video.plugin").warning(f"Failed to schedule video job recovery: {e}")

    async def start_background(self, app) -> None:
        from video import shot_review
        shot_review.start()

    def stop_background(self, app) -> dict:
        from video import shot_review
        return {"shot_review": shot_review.stop()}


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
