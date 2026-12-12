"""Offer a filtered motion template and pin only an explicit merchant choice."""
from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from core.ui_language import ui_language_for
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.session import Session
from db.models.video_job import VideoJob
from light import media_templates, motion_adaptation, motion_admissions, production
from light.mode import LightError
from light.motion_recommend import MotionFilters, recommend
from question.cards import CardKind, CardOption, ask_card, register
from tool.tool import ToolContext, ToolResult, define_tool

KIND = "motion_template_pick"
_TEXT = {
    "zh-CN": ("选择动作模板", "哪个动作模板更适合这条视频？选中后会采用它的时长和画幅。", "我自己选"),
    "en-US": ("Choose a motion template", "Which template fits this video? It sets the duration and aspect ratio.", "Choose myself"),
    "vi-VN": ("Chọn mẫu chuyển động", "Mẫu nào phù hợp? Mẫu sẽ cố định thời lượng và tỷ lệ khung hình.", "Tự chọn"),
}
_PAUSED_TEXT = {
    "zh-CN": ("动作模板维护中", "动作模板选择暂时暂停。你可以继续制作普通视频。"),
    "en-US": ("Motion templates are paused", "You can continue making a standard video."),
    "vi-VN": ("Mẫu chuyển động đang bảo trì", "Bạn có thể tiếp tục tạo video thường."),
}


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    filters: MotionFilters = Field(default_factory=MotionFilters)
    scene: str | None = Field(default=None, max_length=32)
    industry: str | None = Field(default=None, max_length=32)
    topic_tags: list[str] = Field(default_factory=list, max_length=8)
    exclude_ids: list[str] = Field(default_factory=list, max_length=8)


def _manual() -> ToolResult:
    return ToolResult(title="请手动选模板",
                      output="No compatible motion template was selected. The merchant can browse the video template library.")


async def _paused_result(user_id: str) -> ToolResult:
    title, output = _PAUSED_TEXT.get(await ui_language_for(user_id), _PAUSED_TEXT["zh-CN"])
    return ToolResult.failure(title, output, motion_admissions.CODE, template_id=None)


async def _choose(db, session, question, payload, option) -> dict:
    if option is None:
        return {"title": "继续手动选择", "output": "The merchant will choose a template manually.",
                "metadata": {"template_id": None}}
    if motion_admissions.paused():
        return (await _paused_result(session.user_id)).model_dump()
    form = session.light_production or {}
    if (session.light_entry != "video" or form.get("revision") != payload.get("revision")
            or session.workspace_id != payload.get("workspace_id") or form.get("media_template_trial")):
        return {"title": "制作已更新", "output": "The production changed. Show current options again."}
    # Answering this very card queues the session. Protect the production by
    # its own receipt and jobs, independently of the question's queued state.
    receipt = await db.get(AgentInboxItem, run_id) if (run_id := (form.get("run") or {}).get("id")) else None
    since = datetime.fromisoformat(form["edited_at"]) if form.get("edited_at") else production._utc(session.created_at)
    jobs = (await db.scalars(select(VideoJob).where(
        VideoJob.session_id == session.id, VideoJob.user_id == session.user_id, VideoJob.created_at >= since,
        VideoJob.kind.in_({"segment"} | production._COMPOSITIONS),
    ))).all()
    if (form.get("proposal") or (receipt and receipt.state in {"accepted", "claimed"})
            or any(job.status in production._IN_FLIGHT or (job.status == "completed" and job.output_asset_id)
                   or ((job.result_data or {}).get("submit_error") or {}).get("submission_outcome") == "ambiguous"
                   for job in jobs)):
        return {"title": "制作进行中", "output": "Finish the current production before changing templates."}
    try:
        edition, _ = await media_templates.public_edition(db, "video", option["id"])
        pinned = await media_templates.pin(db, edition, "video")
    except LightError:
        return {"title": "模板已不可选", "output": "That template is no longer available. Show updated options."}
    if not motion_adaptation.pinned({"media_template": pinned}):
        return {"title": "模板已更新", "output": "Show current options again."}
    changes = {"reference_example_id": option["id"], "media_template": pinned, "template": "", "run": None,
               "builtin_h3": False, "video_duration": 0, "reference_duration": pinned["video_spec"]["duration_sec"]}
    if form.get("template_first"):
        changes["template_selected"] = True
    if motion_admissions.paused():
        return (await _paused_result(session.user_id)).model_dump()
    production._apply(session, changes, from_agent=True)
    return {"title": f"已选模板「{pinned['title']}」",
            "output": "The selected motion template is pinned. Continue in 做一条视频. Start generation only "
                      "through the merchant-confirmed motion workflow.",
            "metadata": {"template_id": option["id"], "revision": session.light_production["revision"]}}


async def execute(args: Args, ctx: ToolContext) -> ToolResult:
    from tool.video_model_card import unattended

    await ctx.assert_run_current()
    async with get_db_session() as db:
        row = await db.get(Session, ctx.session_id)
    if (not row or row.user_id != ctx.user_id or row.workspace_id != ctx.workspace_id or row.is_deleted
            or unattended(row, ctx.session_id)):
        return _manual()
    if motion_admissions.paused():
        return await _paused_result(ctx.user_id)
    cards = await recommend(ctx.user_id, args.filters, scene=args.scene, workspace_id=row.workspace_id, industry=args.industry,
                            topic_tags=args.topic_tags, exclude_ids=args.exclude_ids)
    if not cards:
        return _manual()
    form = row.light_production or {}
    if row.light_entry != "video" or not form or form.get("media_template_trial"):
        visible = [{key: card.get(key) for key in ("id", "title", "duration_sec", "aspect_ratio", "industry_labels", "needs")}
                   for card in cards]
        return ToolResult(title="动作模板建议",
                          output="Share these options and direct the merchant to pick in 做一条视频.\n"
                          + json.dumps(visible, ensure_ascii=False))
    header, question, manual = _TEXT.get(await ui_language_for(ctx.user_id), _TEXT["zh-CN"])
    options = [CardOption(id=card["id"], label=f"{number}. {card['title']}",
                          description=" · ".join(str(value) for value in (
                              f"{card['duration_sec']}s", card["aspect_ratio"], *card.get("industry_labels", []))
                                                 if value), recommended=number == 1)
               for number, card in enumerate(cards, 1)]
    options.append(CardOption(id="manual", label=manual, role="cancel"))
    if motion_admissions.paused():
        return await _paused_result(ctx.user_id)
    await ask_card(ctx, kind=KIND, header=header, question=question, options=options,
                   payload={"revision": form["revision"], "workspace_id": row.workspace_id})


register(CardKind(kind=KIND, voice_label="选动作模板", apply=_choose, voice_answerable=False))
motion_template_pick_tool = define_tool(
    "motion_template_pick",
    description=("When a merchant asks to pick a motion video template, rank compatible options. "
                 "Use exact filters only for actual requirements. Unknown image availability stays unset. "
                 "Use topic_tags for preference ranking and exclude_ids after dismissal. The merchant chooses. "
                 "Never batch the question or use it to start generation."),
    parameters=Args, execute=execute, sandbox_required=False, parallel_safe=False,
)
