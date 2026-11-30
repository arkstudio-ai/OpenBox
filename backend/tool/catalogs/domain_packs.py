"""The platform's general tool packs and when their tools are preloaded (B3).

Each tool pack below covers the built-in tools of one area and declares the
intent packs that preload their definitions on the first step
(agent/intent_packs.py). The tools are still registered by tool/framework/registry.py:
these packs add none, withhold none and check no call. The video workflow
declares its own pack in video/tool_pack.py. main.py registers both
(``_build_kernel_extensions``); the planner reads them while
``agent_tuning.domain_intent_packs`` is on.

The triggers and members are those of the kernel's legacy table
(agent/tool_exposure.py ``INTENT_PACKS``), which goes with the switch;
tests/unit/test_domain_intent_packs.py keeps the two in step until then.
``order`` reproduces the legacy table order (a tool in several preloaded packs
is attributed to the later pack), ``precedence`` its budget precedence.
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
    when_requested=_mentions(r"下载|导出|交付|share file"),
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
