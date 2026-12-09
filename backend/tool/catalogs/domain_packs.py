"""Intent packs for general platform tools.

kernel_plugins.py installs these declarations alongside the video workflow's
pack in video/tool_pack.py. Each pack names existing tools and selects them
by request or activity. The later matching pack owns a shared tool, and
precedence ranks members that compete for the same budget. The web research
pack also says what a stage summary keeps of its work: the evidence ledger.
"""
from __future__ import annotations

import re

from agent.extensions import StageSummary
from agent.tools.intent_packs import IntentPack, IntentRequest, IntentToolPack, ResidentCandidate
from assets.media_intent import requests_media_work, requests_redelivery

_IMAGE_ATTACHMENTS = frozenset({"image", "photo", "screenshot", "png", "jpg", "jpeg", "webp"})


def _mentions(pattern: str, flags: int = 0):
    compiled = re.compile(pattern, flags)

    def requested(request: IntentRequest) -> bool:
        return bool(compiled.search(request.text))

    return requested


def _research(request: IntentRequest) -> bool:
    return bool(request.urls) or bool(re.search(
        r"\b(search|research|verify|latest|docs?)\b|搜索|查证|最新|文档|查找|检索|溯源|原片|出处", request.text))


_IMAGE_SUBJECT = re.compile(r"图片|图像|海报|画一|改图|\b(?:image|photo|picture|poster)s?\b|ảnh")
_IMAGE_ACTION = re.compile(
    r"生成|制作|画|改图|做|修图|\b(?:draw|make|create|generate|edit|paint|retouch)\b|tạo|vẽ|chỉnh sửa"
)


def _image(request: IntentRequest) -> bool:
    return requests_media_work(request.text, _IMAGE_SUBJECT, _IMAGE_ACTION) or (
        bool(request.attachment_kinds & _IMAGE_ATTACHMENTS) and not requests_redelivery(request.text)
    )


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
    when_requested=lambda request: requests_redelivery(request.text) or bool(
        re.search(r"下载|导出|交付|\bshare file\b", request.text)),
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


#: B4: the deferred built-ins the
#: behaviour eval used most (4bb0d546:docs/kernel-refactor/eval-results/*-final.json,
#: 2026-11-28: web_search 34-49 calls a round, web_fetch 9-20, cron 8-12),
#: kept resident while the resident budget allows. Ranks order them across
#: packs.
WEB_RESIDENT = (ResidentCandidate("web_search", 10), ResidentCandidate("web_fetch", 20))
AUTOMATION_RESIDENT = (ResidentCandidate("cron", 30),)


#: A stage summary of a task still in progress keeps the sources the research tools found
#: (agent/context/compaction.py asks the packs, ``ToolPack.stage_summary``).
STAGE_SUMMARY_RULES = """This is a checkpoint for a task still in progress.
Keep an evidence ledger for any source the user asked to trace. For each finding
carry forward the exact source title and original URL, publisher and attribution
when known, original media timestamp or range, and what the passage establishes.
Preserve the distinction between original and secondary material, observations
and derivations, and confirmed and unverified points. Keep paired URL and time
references together. Never infer a missing timestamp, link, or attribution.
Keep any completed evidence ledger from earlier summaries verbatim.
"""
STAGE_EVIDENCE_HEADING = "## Previously reported source evidence (verbatim)"
_SOURCE_URL = re.compile(r"https?://[^\s<>]+")
_MEDIA_TIME = re.compile(r"(?<![\d:])(?:\d{1,2}:)?\d{1,2}:[0-5]\d(?![\d:])")


def stage_evidence_text(messages: list) -> str:
    """Carry forward already-reported citations even if the summarizer omits them.

    The answers that cite a URL with a media time, each once; a stage summary's
    earlier ledger is read past its heading, so it carries over verbatim.
    """
    evidence: list[str] = []
    for message in messages:
        if message.role != "assistant" or message.finish not in {"stop", "tool_calls", "tool-calls"} or message.error:
            continue
        for part in message.parts or ():
            value = part if isinstance(part, dict) else part.model_dump()
            if value.get("type") != "text":
                continue
            text = str(value.get("text") or "").strip()
            if message.summary and message.agent == "compaction":
                _, _, text = text.partition(STAGE_EVIDENCE_HEADING + "\n")
            if _SOURCE_URL.search(text) and _MEDIA_TIME.search(text) and text not in evidence:
                evidence.append(text)
    return f"{STAGE_EVIDENCE_HEADING}\n" + "\n\n".join(evidence) if evidence else ""


class ResearchToolPack(IntentToolPack):
    """The web research pack, whose source evidence a stage summary keeps verbatim."""

    stage_summary = StageSummary(STAGE_SUMMARY_RULES, stage_evidence_text)


class DeliveryToolPack(IntentToolPack):
    async def deliverable_asset_ids(self, user_id, session_id):
        from assets.exposure import deliverable_asset_ids
        return await deliverable_asset_ids(user_id, session_id)


def general_tool_packs() -> tuple[IntentToolPack, ...]:
    return (
        IntentToolPack("platform.planning", PLANNING),
        IntentToolPack("platform.editing", EFFICIENCY),
        ResearchToolPack("platform.web", RESEARCH, resident=WEB_RESIDENT),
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
