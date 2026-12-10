"""Ask for the merchant's motion story and approval using durable questions."""
from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from light import motion_adaptation as motion
from light.motion_render import MotionSpokenLine
from light.mode import LightError
from question.cards import CardKind, CardOption, ask_card, register
from tool.tool import ToolContext, ToolResult, define_tool

IDEAS_KIND = "motion_template_ideas"
CONFIRM_KIND = "motion_template_confirm"
OneSentence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
AssetID = Annotated[str, StringConstraints(min_length=1, max_length=64)]

_TEXT = {
    "zh-CN": ("选择立意", "这条视频想拍哪个故事？", "确认改编", "骨架改编", "逐句台词", "无对白",
              "预估积分", "确认并生成", "先不生成", "返回"),
    "en-US": ("Choose a story", "Which idea should this video use?", "Confirm the adaptation", "Action mapping",
              "Dialogue", "No dialogue", "Estimated credits", "Confirm and generate", "Cancel", "Back"),
    "vi-VN": ("Chọn ý tưởng", "Bạn muốn dùng ý tưởng nào cho video này?", "Xác nhận kịch bản", "Cách chuyển thể",
              "Lời thoại", "Không có lời thoại", "Điểm ước tính", "Xác nhận và tạo", "Hủy", "Quay lại"),
}


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["ideas", "confirm", "reprice"]
    ideas: list[OneSentence] = Field(default_factory=list, max_length=3)
    prompt: str | None = Field(default=None, min_length=1, max_length=32_000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    spoken_lines: list[MotionSpokenLine] = Field(default_factory=list, max_length=32)
    no_speech: bool = False
    hero_image_id: AssetID | None = None
    product_image_id: AssetID | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "ideas" and not 2 <= len({idea.casefold() for idea in self.ideas}) == len(self.ideas) <= 3:
            raise ValueError("Offer 2 or 3 distinct one-sentence ideas.")
        if self.action == "confirm" and not (self.prompt and self.mapping):
            raise ValueError("Include the complete H3 prompt and the skeleton mapping.")
        return self


def _text(value: str) -> str:
    # Keep every value in the plain-text question body used by older clients.
    return " ".join(value.split())


def _offer(form: dict, edition: dict) -> dict:
    return {"revision": form["revision"], "edition_id": edition["id"], "run_id": form["run"]["id"]}


async def _has_take(db, session_id: str, form: dict) -> bool:
    from sqlalchemy import select

    from db.models.video_job import VideoJob

    return await db.scalar(select(VideoJob.id).where(
        VideoJob.session_id == session_id, VideoJob.kind == "segment",
        VideoJob.idempotency_key == form["run"]["job_prefix"] + motion.SUFFIX,
    )) is not None


async def _answer(db, session, row, payload: dict, option: dict | None) -> dict:
    form = session.light_production or {}
    edition = motion.pinned(form)
    if not edition or not form.get("run") or any(payload.get(key) != val for key, val in _offer(form, edition).items()):
        return {"title": "模板已更新", "output": "The production changed. End this turn and wait for the latest form."}
    if option is None:
        return {"title": "已取消", "output": "The merchant dismissed this card. End the turn without submitting any video."}
    current = motion.state(form)
    base = {"revision": form["revision"], "edition_id": edition["id"]}
    if "ideas" in payload:
        idea = payload["ideas"].get(option["id"])
        if not idea or current:
            return {"title": "请查看当前立意", "output": "The idea choice is stale. Use the current production state."}
        saved = {**base, "idea": idea}
    else:
        previous_credits = payload.get("previous_credits")
        if (current.get("idea") != payload.get("idea") or current.get("approved_credits") != previous_credits
                or (previous_credits is not None and
                    (current.get("approved_request") != payload["request"] or await _has_take(db, session.id, form)))):
            return {"title": "改编已更新", "output": "This confirmation is stale. Use the current production state."}
        saved = {**base, "idea": current["idea"], "approved_request": payload["request"],
                 "approved_credits": payload["credits"]}
    updated = {**form, "motion_adaptation": saved}
    session.light_production = updated
    return {"title": "已确认改编" if "approved_request" in saved else "已选立意",
            "output": motion.instruction(updated)}


async def execute(args: Args, ctx: ToolContext) -> ToolResult:
    from core.config import get_config
    from core.ui_language import ui_language_for
    from db.base import get_db_session
    from light import motion_render, production
    from tool.video_model_card import unattended
    from tool.video_production import VideoGenerateArgs, execute_generate
    from tool.video_providers import VideoRequestError

    try:
        async with get_db_session() as db:
            row = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
            form = production._form(row)
            edition = motion.pinned(form)
            if row.light_entry != "video" or not edition or (form.get("run") or {}).get("action") != "render":
                raise LightError("MOTION_PRODUCTION_REQUIRED", "请先在做一条视频中选用动作参考模板并开始制作。", 409)
            if unattended(row, ctx.session_id) or row.parent_id:
                raise LightError("MOTION_CONFIRMATION_REQUIRED", "动作参考模板需要商家在当前会话中确认。", 409)
            offer = _offer(form, edition)
            current = motion.state(form)
            previous = current.get("approved_request")
            if args.action == "reprice" and previous and await _has_take(db, ctx.session_id, form):
                return ToolResult(title="动作参考模板", output=motion.instruction(form))
        lang = await ui_language_for(ctx.user_id)
        ideas_title, ideas_question, confirm_title, mapping_title, lines_title, silent, price, go, cancel, back = _TEXT.get(lang, _TEXT["zh-CN"])
        if args.action == "ideas" and not current:
            ideas = {str(i): idea for i, idea in enumerate(args.ideas, 1)}
            await ask_card(ctx, kind=IDEAS_KIND, header=ideas_title, question=ideas_question,
                           options=[*[CardOption(id=key, label=f"{key}. {value}") for key, value in ideas.items()],
                                    CardOption(id="back", label=back, role="cancel")],
                           payload={**offer, "ideas": ideas})
        if (not current.get("idea") or args.action == "ideas"
                or (args.action == "reprice") != bool(previous)):
            return ToolResult(title="动作参考模板", output=motion.instruction(form))

        if previous:
            request = VideoGenerateArgs(action="validate", **previous)
        else:
            model, resolution, _ = motion.settings(get_config(), edition, form.get("video_resolution"))
            segment = edition["motion_spec"]["segments"][0]
            whitebox_id = await motion_render.ensure_whitebox(ctx, edition)
            image_roles = {role: asset for role, asset in (("hero_image", args.hero_image_id),
                                                          ("product_image", args.product_image_id)) if asset}
            request = VideoGenerateArgs(
                action="validate", prompt=args.prompt, model=model, resolution=resolution,
                duration=segment["duration_sec"], ratio=segment["aspect_ratio"], generate_audio=True, shot=1,
                no_speech=args.no_speech, spoken_lines=args.spoken_lines, motion_mapping=args.mapping,
                motion_image_roles=image_roles,
                input_assets=[{"asset_id": whitebox_id, "role": "reference_video"},
                              *({"asset_id": asset, "role": "reference_image"} for asset in image_roles.values())],
            )
        validation = await execute_generate(request, ctx)
        if (validation.metadata or {}).get("valid") is not True:
            return validation
        credits = (validation.metadata.get("quote") or {}).get("credits")
        if credits is None:
            raise LightError("MOTION_PRICE_UNAVAILABLE", "当前画质无法报价，请选择其他画质。", 409)
        if credits == current.get("approved_credits"):
            return ToolResult(title="动作参考模板", output=motion.instruction(form))
        rules = edition["motion_spec"]["skeleton"]
        mapping_text = "\n".join(f"- {_text(rule['fact'])} → {_text(request.motion_mapping[rule['key']])}" for rule in rules)
        lines = "\n".join(f"{i}. {_text(line.text)}" for i, line in enumerate(request.spoken_lines, 1)) or silent
        # Display all amounts and creative essentials as question text for Apps
        # that only understand the standard question/card protocol.
        question = (f"{_text(current['idea'])}\n\n**{mapping_title}**\n\n{mapping_text}\n\n"
                    f"**{lines_title}**\n\n{lines}\n\n**{price} {credits}**")
        await ask_card(ctx, kind=CONFIRM_KIND, header=confirm_title, question=question,
                       options=[CardOption(id="generate", label=go), CardOption(id="cancel", label=cancel, role="cancel")],
                       payload={**offer, "idea": current["idea"], "request": motion_render.request_payload(request),
                                "credits": credits, "previous_credits": current.get("approved_credits")},
                       requires_confirmation=True)
    except LightError as exc:
        return ToolResult.failure("动作参考模板暂不可用", str(exc), exc.code)
    except (VideoRequestError, ValueError) as exc:
        return ToolResult.failure("请调整改编", str(exc), "motion_adaptation_invalid")
    raise AssertionError("ask_card() always suspends")  # pragma: no cover


register(CardKind(kind=IDEAS_KIND, voice_label="选择立意", apply=_answer, voice_answerable=False))
register(CardKind(kind=CONFIRM_KIND, voice_label="确认改编", apply=_answer, voice_answerable=False))

motion_adapt_tool = define_tool(
    "motion_adapt", description=(
        "For a selected motion template in 做一条视频. First show 2 or 3 one-sentence ideas using ideas. "
        "After the merchant chooses, use confirm with the H3 prompt, mapping, hero dialogue or no_speech, and "
        "current image asset IDs. Each call can suspend while the merchant answers. The confirmation uses a "
        "server quote. Use reprice if video_generate reports a changed price before the take is submitted. "
        "Do not batch this tool."
    ), parameters=Args, execute=execute, sandbox_required=False, parallel_safe=False,
)
