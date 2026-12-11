"""Ask for the merchant's motion story and approval using durable questions."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from light import motion_adaptation as motion
from light.media_motion_spec import whitebox_prompt_with_rhythm
from light.mode import LightError
from light.motion_render import MotionSpokenLine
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
_IMAGE_LABELS = {
    "zh-CN": {"hero_image": "主角图", "product_image": "商品图"},
    "en-US": {"hero_image": "Hero image", "product_image": "Product image"},
    "vi-VN": {"hero_image": "Ảnh nhân vật chính", "product_image": "Ảnh sản phẩm"},
}


class SegmentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    shot: int = Field(ge=1, le=4)
    prompt: str = Field(min_length=1, max_length=7000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    spoken_lines: list[MotionSpokenLine] = Field(default_factory=list, max_length=32)
    no_speech: bool = False


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["ideas", "confirm", "reprice"]
    ideas: list[OneSentence] = Field(default_factory=list, max_length=3)
    prompt: str | None = Field(default=None, min_length=1, max_length=32_000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    spoken_lines: list[MotionSpokenLine] = Field(default_factory=list, max_length=32)
    no_speech: bool = False
    continuity: str | None = Field(default=None, min_length=1, max_length=1600)
    segments: list[SegmentDraft] = Field(default_factory=list, max_length=4)
    hero_image_id: AssetID | None = None
    product_image_id: AssetID | None = None
    voice_audio_id: AssetID | None = Field(default=None, description="Merchant's uploaded voice recording, if requested.")
    images: dict[str, AssetID] = Field(
        default_factory=dict, max_length=8,
        description="Reference pictures for the template's other picture slots, keyed by the slot key listed in "
                    "the template's needs. Leave a slot out and the video model casts it from the prompt.")

    @model_validator(mode="after")
    def validate_action(self):
        if self.action == "ideas" and not 2 <= len({idea.casefold() for idea in self.ideas}) == len(self.ideas) <= 3:
            raise ValueError("Offer 2 or 3 distinct one-sentence ideas.")
        if self.action == "confirm" and not (self.segments or (self.prompt and self.mapping)):
            raise ValueError("Include the complete H3 prompt and mapping for the take or its segments.")
        if self.segments and (self.prompt or self.mapping or self.spoken_lines or self.no_speech):
            raise ValueError("Put prompt, mapping and dialogue inside each segment.")
        return self


def _text(value: str) -> str:
    # Keep every value in the plain-text question body used by older clients.
    return " ".join(value.split())


def _display_credits(credits: str) -> str:
    value = format(Decimal(credits), "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


async def _image_summary(ctx, lang: str | None, image_roles: dict[str, str], names: dict[str, str]) -> str:
    if not image_roles:
        return ""
    from assets.service import owned_ready_query
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    async with get_db_session() as db:
        rows = await db.scalars(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
            FileAsset.id.in_(image_roles.values()), FileAsset.mime.like("image/%"),
        ))
        filenames = {asset.id: _text(asset.name) for asset in rows}
    labels = _IMAGE_LABELS.get(lang, _IMAGE_LABELS["zh-CN"])
    return "\n\n" + "\n".join(f"- {_text(names.get(role) or labels.get(role) or role)} · {filenames.get(asset, asset)}"
                              for role, asset in image_roles.items())


def _offer(form: dict, edition: dict) -> dict:
    return {"revision": form["revision"], "edition_id": edition["id"], "run_id": form["run"]["id"]}


async def _has_take(db, session_id: str, form: dict) -> bool:
    from light import motion_batch
    from sqlalchemy import select

    from db.models.video_job import VideoJob

    prefix = form["run"]["job_prefix"]
    key = (VideoJob.idempotency_key.startswith(prefix + ":motion:", autoescape=True)
           if motion_batch.is_batch(motion.pinned(form)) else VideoJob.idempotency_key == prefix + motion.SUFFIX)
    return await db.scalar(select(VideoJob.id).where(
        VideoJob.session_id == session_id, VideoJob.kind == "segment", key,
    ).limit(1)) is not None


async def _answer(db, session, row, payload: dict, option: dict | None) -> dict:
    form = session.light_production or {}
    edition = motion.pinned(form)
    if not edition or not form.get("run") or any(payload.get(key) != val for key, val in _offer(form, edition).items()):
        return {"title": "模板已更新", "output": "The production changed. End this turn and wait for the latest form."}
    if option is None:
        return {"title": "已取消", "output": "The merchant dismissed this card. End the turn without submitting any video."}
    current = motion.state(form)
    base = {**{key: current[key] for key in ("failure_feedback", "rejected_request_hash") if key in current},
            "revision": form["revision"], "edition_id": edition["id"]}
    if motion.choice(current) != payload.get("choice"):
        return {"title": "改编已更新", "output": "The selected idea changed. Use the current production state."}
    if "ideas" in payload:
        idea = payload["ideas"].get(option["id"])
        if not idea or (current.get("approved_request") and await _has_take(db, session.id, form)):
            return {"title": "请查看当前立意", "output": "The idea choice is stale. Use the current production state."}
        saved = {**base, "idea_id": row.id, "idea": idea}
    else:
        previous_credits = payload.get("previous_credits")
        if payload["request"].get("takes"):
            from light import motion_batch
            from tool.video_production import content_hash

            if (current.get("idea") != payload.get("idea")
                    or content_hash(current.get("approved_request")) != payload.get("previous_hash")
                    or not await motion_batch.confirmation_current(db, session, form, payload["request"])):
                return {"title": "改编已更新", "output": "This confirmation is stale. Use the current production state."}
        elif (current.get("idea") != payload.get("idea") or current.get("approved_credits") != previous_credits
                or (previous_credits is not None and
                    (current.get("approved_request") != payload["request"] or await _has_take(db, session.id, form)))):
            return {"title": "改编已更新", "output": "This confirmation is stale. Use the current production state."}
        saved = {**base, "idea_id": motion.choice(current), "idea": current["idea"], "approved_request": payload["request"],
                 "approved_credits": payload["credits"]}
    updated = {**form, "motion_adaptation": saved}
    session.light_production = updated
    return {"title": "已确认改编" if "approved_request" in saved else "已选立意",
            "output": motion.instruction(updated)}


async def execute(args: Args, ctx: ToolContext) -> ToolResult:
    from core.config import get_config
    from core.ui_language import ui_language_for
    from db.base import get_db_session
    from light import motion_batch, motion_render, motion_voice, production
    from tool.video_model_card import unattended
    from tool.video_production import MotionTake, content_hash, validate_motion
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
            if args.voice_audio_id and edition["motion_spec"].get("use_original_soundtrack"):
                from light.motion_soundtrack import VOICE_ERROR

                raise VideoRequestError(VOICE_ERROR)
            current = motion.state(form)
            offer = {**_offer(form, edition), "choice": motion.choice(current)}
            previous = current.get("approved_request")
            if (args.action == "ideas" or (args.action == "reprice" and not motion_batch.is_batch(edition))) and previous and await _has_take(db, ctx.session_id, form):
                return ToolResult(title="动作参考模板", output=motion.instruction(form))
        lang = await ui_language_for(ctx.user_id)
        ideas_title, ideas_question, confirm_title, mapping_title, lines_title, silent, price, go, cancel, back = _TEXT.get(lang, _TEXT["zh-CN"])
        if args.action == "ideas":
            ideas = {str(i): idea for i, idea in enumerate(args.ideas, 1)}
            await ask_card(ctx, kind=IDEAS_KIND, header=ideas_title, question=ideas_question,
                           options=[*[CardOption(id=key, label=f"{key}. {value}") for key, value in ideas.items()],
                                    CardOption(id="back", label=back, role="cancel")],
                           payload={**offer, "ideas": ideas})
        if current.get("idea") and motion_batch.is_batch(edition):
            return await _confirm_batch(args, ctx, form, edition, offer, lang)
        if args.segments or args.continuity:
            raise LightError("MOTION_PRODUCTION_REQUIRED", "当前模板只有一段，请提交单段改编。", 422)
        if not current.get("idea") or (args.action == "reprice") != bool(previous):
            return ToolResult(title="动作参考模板", output=motion.instruction(form))

        if previous:
            request = MotionTake(action="validate", **previous)
        else:
            model, resolution, _ = motion.settings(get_config(), edition, form.get("video_resolution"))
            segment = edition["motion_spec"]["segments"][0]
            whitebox_id = await motion_render.ensure_whitebox(ctx, edition)
            image_roles = {role: asset for role, asset in (("hero_image", args.hero_image_id),
                                                          ("product_image", args.product_image_id),
                                                          *args.images.items()) if asset}
            voice_id = await motion_voice.ensure(ctx, edition, args.voice_audio_id)
            prompt = whitebox_prompt_with_rhythm(args.prompt, has_audio=segment.get("has_audio", False))
            if voice_id:
                prompt = motion_voice.with_voice_prompt(prompt, no_speech=args.no_speech)
            inputs = [{"asset_id": whitebox_id, "role": "reference_video"},
                      *({"asset_id": asset, "role": "reference_image"} for asset in image_roles.values())]
            if voice_id:
                inputs.append({"asset_id": voice_id, "role": "reference_audio"})
            request = MotionTake(
                action="validate", prompt=prompt, model=model, resolution=resolution,
                duration=segment["duration_sec"], ratio=segment["aspect_ratio"], generate_audio=True, shot=1,
                no_speech=args.no_speech, spoken_lines=args.spoken_lines, motion_mapping=args.mapping,
                motion_image_roles=image_roles,
                input_assets=inputs,
            )
        payload = motion_render.request_payload(request)
        if current.get("rejected_request_hash") == content_hash(payload):
            return ToolResult.failure("请调整改编", "上游已拒绝这份改编。请结合上次失败原因修改内容，再请商家确认。",
                                      "motion_rejected_request_unchanged")
        validation = await validate_motion(request, ctx)
        if (validation.metadata or {}).get("valid") is not True:
            return validation
        credits = (validation.metadata.get("quote") or {}).get("credits")
        if credits is None:
            raise LightError("MOTION_PRICE_UNAVAILABLE", "当前画质无法报价，请选择其他画质。", 409)
        if current.get("approved_credits") is not None and Decimal(credits) == Decimal(current["approved_credits"]):
            return ToolResult(title="动作参考模板", output=motion.instruction(form))
        rules = edition["motion_spec"]["skeleton"]
        mapping_text = "\n".join(f"- {_text(rule['fact'])} → {_text(request.motion_mapping[rule['key']])}" for rule in rules)
        lines = "\n".join(f"{i}. {_text(line.text)}" for i, line in enumerate(request.spoken_lines, 1)) or silent
        # Display all amounts and creative essentials as question text for Apps
        # that only understand the standard question/card protocol.
        images = await _image_summary(ctx, lang, request.motion_image_roles, edition["motion_spec"].get("need_names") or {})
        question = (f"{_text(current['idea'])}{images}\n\n**{mapping_title}**\n\n{mapping_text}\n\n"
                    f"**{lines_title}**\n\n{lines}\n\n**{price} {_display_credits(credits)}**")
        await ask_card(ctx, kind=CONFIRM_KIND, header=confirm_title, question=question,
                       options=[CardOption(id="generate", label=go), CardOption(id="cancel", label=cancel, role="cancel")],
                       payload={**offer, "idea": current["idea"], "request": payload,
                                "credits": credits, "previous_credits": current.get("approved_credits")},
                       requires_confirmation=True)
    except LightError as exc:
        return ToolResult.failure("动作参考模板暂不可用", str(exc), exc.code)
    except (VideoRequestError, ValueError) as exc:
        return ToolResult.failure("请调整改编", str(exc), "motion_adaptation_invalid")
    raise AssertionError("ask_card() always suspends")  # pragma: no cover


async def _confirm_batch(args, ctx, form, edition, offer, lang) -> ToolResult:
    from light import motion_batch
    from tool.video_production import content_hash

    current = motion.state(form)
    previous = current.get("approved_request")
    snapshot, credits = await motion_batch.prepare_confirmation(args, ctx, form, edition)
    if snapshot == previous:
        return ToolResult(title="动作参考模板", output=motion.instruction(form))
    ideas_title, ideas_question, title, mapping, dialogue, silent, price, go, cancel, back = _TEXT.get(lang, _TEXT["zh-CN"])
    sections = []
    rules = {rule["key"]: rule["fact"] for rule in edition["motion_spec"]["skeleton"]}
    for item in snapshot["takes"]:
        if item["request"]["shot"] not in snapshot["pending"]:
            continue
        request = item["request"]
        table = "\n".join(f"- {_text(rules[key])} → {_text(value)}" for key, value in request["motion_mapping"].items())
        lines = " / ".join(_text(line["text"]) for line in request["spoken_lines"]) or silent
        sections.append(f"**{request['shot']} · {_display_credits(item['credits'])}**\n{mapping}\n{table}\n{dialogue} · {lines}")
    roles = snapshot["takes"][0]["request"]["motion_image_roles"]
    images = await _image_summary(ctx, lang, roles, edition["motion_spec"].get("need_names") or {})
    question = "\n\n".join([_text(current["idea"]) + images, *sections, f"**{price} {_display_credits(credits)}**"])
    await ask_card(ctx, kind=CONFIRM_KIND, header=title, question=question,
                   options=[CardOption(id="generate", label=go), CardOption(id="cancel", label=cancel, role="cancel")],
                   payload={**offer, "idea": current["idea"], "request": snapshot, "credits": credits,
                            "previous_hash": content_hash(previous)}, requires_confirmation=True)
    raise AssertionError("ask_card() always suspends")  # pragma: no cover


register(CardKind(kind=IDEAS_KIND, voice_label="选择立意", apply=_answer, voice_answerable=False))
register(CardKind(kind=CONFIRM_KIND, voice_label="确认改编", apply=_answer, voice_answerable=False))

motion_adapt_tool = define_tool(
    "motion_adapt", description=(
        "For a selected motion template in 做一条视频. First show 2 or 3 one-sentence ideas using ideas. "
        "Use ideas again when the merchant asks to change their story before submission. "
        "After the merchant chooses, use confirm with the H3 prompt, mapping, hero dialogue or no_speech, and "
        "current image asset IDs. Each call can suspend while the merchant answers. The confirmation uses a "
        "server quote. Use reprice if video_generate reports a changed price before the take is submitted. "
        "Do not batch this tool."
    ), parameters=Args, execute=execute, sandbox_required=False, parallel_safe=False,
)
