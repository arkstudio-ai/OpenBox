"""Intent packs for general platform tools.

kernel_plugins.py installs these declarations alongside the video workflow's
pack in video/tool_pack.py. Each pack names existing tools and selects them
by request or activity. The later matching pack owns a shared tool, and
precedence ranks members that compete for the same budget.
"""
from __future__ import annotations

import re

from agent.tools.intent_packs import IntentPack, IntentRequest, IntentToolPack, ResidentCandidate

_IMAGE_ATTACHMENTS = frozenset({"image", "photo", "screenshot", "png", "jpg", "jpeg", "webp"})


def _mentions(pattern: str, flags: int = 0):
    compiled = re.compile(pattern, flags)

    def requested(request: IntentRequest) -> bool:
        return bool(compiled.search(request.text))

    return requested


def _research(request: IntentRequest) -> bool:
    return bool(request.urls) or bool(re.search(
        r"\b(search|research|verify|latest|docs?)\b|搜索|查证|最新|文档|查找|检索|溯源|原片|出处", request.text))


def _image(request: IntentRequest) -> bool:
    return bool(request.attachment_kinds & _IMAGE_ATTACHMENTS) or bool(
        re.search(r"生成.{0,8}(图片|图像)|画一|改图|image", request.text))


PLANNING = IntentPack(
    "planning", ("todo_write", "todo_read", "plan_enter"),
    when_requested=_mentions(r"\bplan\b|计划|多步骤|分阶段"),
    when_active=lambda signals: signals.has_open_todos,
    order=10, precedence=3,
)
#: Listed for discovery and budget ranking only; nothing preloads it.
EFFICIENCY = IntentPack("efficiency", ("batch", "multiedit"), order=20)
RESEARCH = IntentPack("research", ("web_search", "web_fetch"), when_requested=_research, order=30)
# The composite needs the normal image child materialized in this exact
# request. Bash is resident; missing children remain fail-closed under a
# constrained wire budget instead of silently widening execution rights.
BROWSER = IntentPack(
    "browser", ("browser_action", "view_image", "browser_mode", "computer", "desktop_takeover"),
    when_requested=_mentions(r"browser|网页|浏览器|桌面|点击"),
    when_active=lambda signals: signals.browser_workflow_active,
    order=40, precedence=2,
)
VISION = IntentPack("vision", ("view_image",), order=50)
DELIVERY = IntentPack(
    "delivery", ("share_file", "image_to_pdf"),
    when_requested=_mentions(
        r"下载|导出|交付|^(?:请|麻烦)?(?:重发|再发)(?:一[次遍份]|给我)?[吧。！! ]*$|"
        r"(?:重发|再发).{0,8}(?:视频|成片|图片|文件|成品)|"
        r"(?:上一[个条份张部段]|刚才的|之前的)(?:视频|成片|成品|图片|文件)|"
        r"\b(?:share file|resend|(?:send|show|share) (?:it|that (?:clip|video|file|image)) again)\b",
        re.IGNORECASE,
    ),
    when_active=lambda signals: bool(signals.deliverable_asset_ids),
    order=60, precedence=1,
)
AUTOMATION = IntentPack(
    "automation", ("cron",),
    when_requested=_mentions(r"每天|每周|每月|定时|周期|提醒|监控|cron|schedule"),
    order=70,
)
IMAGE = IntentPack(
    "image", ("image_gen", "view_image", "image_to_pdf", "example_pick"),
    when_requested=_image, order=80,
)
SKILL_ADMIN = IntentPack(
    "skill_admin", ("skill_manage", "share_file"),
    when_requested=_mentions(r"(?:创建|导入|导出|制作).{0,12}(?:skill|技能)", re.IGNORECASE),
    order=100,
)


#: B4 (agent_tuning.resident_tool_promotion): the deferred built-ins the
#: behaviour eval used most (4bb0d546:docs/kernel-refactor/eval-results/*-final.json,
#: 2026-11-28: web_search 34-49 calls a round, web_fetch 9-20, cron 8-12),
#: kept resident while the resident budget allows. Ranks order them across
#: packs.
WEB_RESIDENT = (ResidentCandidate("web_search", 10), ResidentCandidate("web_fetch", 20))
AUTOMATION_RESIDENT = (ResidentCandidate("cron", 30),)


class DeliveryToolPack(IntentToolPack):
    async def deliverable_asset_ids(self, user_id, session_id):
        from assets.exposure import deliverable_asset_ids
        return await deliverable_asset_ids(user_id, session_id)


def general_tool_packs() -> tuple[IntentToolPack, ...]:
    return (
        IntentToolPack("platform.planning", PLANNING),
        IntentToolPack("platform.editing", EFFICIENCY),
        IntentToolPack("platform.web", RESEARCH, resident=WEB_RESIDENT),
        IntentToolPack("platform.browser", BROWSER),
        IntentToolPack("platform.vision", VISION),
        DeliveryToolPack("platform.delivery", DELIVERY),
        IntentToolPack("platform.automation", AUTOMATION, resident=AUTOMATION_RESIDENT),
        IntentToolPack("platform.image", IMAGE),
        IntentToolPack("platform.skill_admin", SKILL_ADMIN),
    )


class PlatformToolPacks:
    """Plugin registering the general tool packs (agent/extensions.py ``Plugin``)."""

    name = "platform.tool_packs"

    def register(self, registry) -> None:
        for pack in general_tool_packs():
            registry.add_tool_pack(pack)
