"""Public model choices and resumable, human-selected new-conversation setup.

The model interprets intent. This module deals only in configured model IDs and
persisted card choices; no transcript is classified with words or expressions.
"""
import json

from sqlalchemy import select

from assistant.commands import _authority, _tool_source_locked, command_digest
from assistant.confirmations import CANCEL
from assistant.policy import AssistantError
from db.base import get_db_session
from db.models.question import QuestionCheckpoint

KIND = "assistant_task_setup"
CHOICE_FIELDS = frozenset({"model", "model_confirmed", "work_type", "video_model", "video_model_confirmed",
                           "video_tier", "video_tier_confirmed", "video_resolution"})


def business_video_tiers(config, videos):
    """Expose every configured preset with the same labels as web and mobile."""
    from api.metadata import _model_tiers
    from core.model_tiers import video_label
    presets = _model_tiers(config)["video"]
    offered = {row["id"]: row for row in videos}
    result = []
    for row in presets:
        if row["model"] not in offered:
            continue
        result.append({"id": row["tier"], "name": video_label(row["tier"], row.get("label", "")), "model": row["model"],
                       "resolution": row["resolution"], "resolutions": row["resolutions"],
                       "description": row["description"],
                       **({"qualities": row["qualities"]} if "qualities" in row else {}),
                       **({"models_by_resolution": row["models_by_resolution"],
                           "capabilities_by_resolution": {
                               res: offered[model] for res, model in row["models_by_resolution"].items()
                           }} if row.get("models_by_resolution") else {}),
                       "capabilities": offered[row["model"]]})
    return result


def catalogue():
    from core.config import get_config
    from api.metadata import _chat_models, _video_models
    from agent.compaction import get_model_context_limit
    from agent.vision import supports_vision
    config = get_config()
    videos = _video_models(config)
    for video in videos:
        entry = next((row for row in config.video_generation.models if row.id == video["id"]), None)
        if entry:
            video.update({key: getattr(entry, key) for key in ("duration_range", "ratios",
                "supports_generated_audio", "supports_reference_image", "supports_reference_video",
                "supports_first_last_frame")})
        resolutions = video.get("resolutions") or []
        default = config.video_generation.default_resolution
        video["default_resolution"] = default if default in resolutions else next(iter(resolutions), None)
    return {"chat": _chat_models(config, context_limit=get_model_context_limit,
                                  supports_vision=supports_vision),
            "video": videos, "video_tiers": business_video_tiers(config, videos), "default_chat": config.model,
            "default_video": config.video_generation.model,
            "default_video_resolution": config.video_generation.default_resolution,
            "product_video": config.model_tiers.product_video,
            "note": "Use the user's saved default task AI unless they request another. Video generation and paid "
                    "production still require their own decisions. Describe tiers conversationally; "
                    "model IDs are execution details. Compare specifications and material support without estimating "
                    "credits, pricing alternatives or adding a fee confirmation. "
                    "supports_reference_* describes optional accepted material, not mandatory uploads. "
                    "Validate the exact generation mode before claiming a material is required. "
                    "Capabilities and tier names are not quality or speed guarantees."}


def resolve_video_tier(values, inventory):
    """Validate a semantic selection against the current server-owned preset."""
    if not values.get("video_tier") or not values.get("video_tier_confirmed"):
        return
    tier = next((row for row in inventory.get("video_tiers", []) if row["id"] == values["video_tier"]), None)
    # Previously persisted cards used these aggregate IDs. Their exact model
    # remains binding; never silently reinterpret a confirmed historical choice.
    if tier is None and values["video_tier"] in {"standard", "premium"}:
        candidates = ("medium", "low") if values["video_tier"] == "standard" else ("ultra", "high")
        tier = next((row for key in candidates for row in inventory.get("video_tiers", [])
                     if row["id"] == key and (not values.get("video_model")
                                              or row["model"] == values["video_model"])), None)
    if tier is None:
        raise AssistantError(400, "ASSISTANT_VIDEO_TIER_UNAVAILABLE", "Read status.models and choose an available video tier")
    resolution = values.get("video_resolution") or tier["resolution"]
    if (inventory.get("product_video") and resolution not in tier["resolutions"]
            and values.get("video_model") in (None, tier["model"])):
        # Confirmed cards may still name a quality's previous tier. Keep the
        # exact route and update the tier when that pair has moved.
        moved = next((row for row in inventory["video_tiers"] if resolution in row["resolutions"]
                      and row.get("models_by_resolution", {}).get(resolution, row["model"]) == tier["model"]), None)
        if moved is not None:
            tier = moved
            values["video_tier"] = moved["id"]
    if resolution not in tier["resolutions"]:
        raise AssistantError(400, "ASSISTANT_VIDEO_RESOLUTION_UNAVAILABLE", "The selected tier does not offer this resolution")
    model = tier.get("models_by_resolution", {}).get(resolution, tier["model"])
    if values.get("video_model") and values["video_model"] != model:
        raise AssistantError(409, "ASSISTANT_VIDEO_TIER_CHANGED", "The tier's configured model changed; explain and ask again")
    values.update(video_model=model, video_model_confirmed=True, video_resolution=resolution)


def light_video_tier(values: dict, inventory: dict, arranged: dict) -> None:
    """A Light job never shows a format or tier card. ``light_video`` takes the home entry's default tier
    (``low``) unless the user already confirmed one; the other Light jobs are not videos and carry no tier."""
    from light.work_types import LIGHT_WORK_TYPES, default_tier
    work_type = values.get("work_type")
    if work_type not in LIGHT_WORK_TYPES:
        return
    for key in ("model_question", "video_model_question", "video_kind_question"):
        values.pop(key, None)
    if values.get("video_model_confirmed") and values.get("video_model"):
        return
    tier_id = default_tier(work_type)
    if not tier_id:
        return
    tier = next((row for row in inventory.get("video_tiers") or [] if row["id"] == tier_id), None)
    choice = ({"video_tier": tier["id"], "video_tier_confirmed": True, "video_model": tier["model"],
               "video_model_confirmed": True, "video_resolution": tier["resolution"]}
              if tier else default_video_choice(inventory))
    if choice:
        values.update(choice)
        arranged["video_tier"] = choice.get("video_tier") or choice.get("video_model")


def default_video_choice(inventory: dict) -> dict:
    """The video tier to use when nobody chose one (VOICE_SEAM_PLAN §12.4): the preset of the configured default
    video model, else the first preset, else the default model alone; {} when no video model is configured."""
    tiers = inventory.get("video_tiers") or []
    default = inventory.get("default_video")
    resolution = inventory.get("default_video_resolution")
    tier = (next((row for row in tiers if row["model"] == default and row["resolution"] == resolution), None)
            or next((row for row in tiers if row["model"] == default), None)
            or (tiers[0] if tiers else None))
    if tier is not None:
        return {"video_tier": tier["id"], "video_tier_confirmed": True, "video_model": tier["model"],
                "video_model_confirmed": True, "video_resolution": tier["resolution"]}
    videos = {row["id"] for row in inventory.get("video") or []}
    if default in videos:
        return {"video_model": default, "video_model_confirmed": True}
    return {}


async def prepare(ctx, source, arguments, *, ask: bool = True):
    """Resolve successive choices against the same original request; create nothing.

    Repeat the original arguments after every answer. Changed work gets fresh
    questions rather than reusing an unrelated task's approval. ``ask=False``
    decides the open choices itself (default task AI, the default video tier,
    a plain video when the kind was left open) and records them in ``_arranged``.
    """
    original = dict(arguments)
    values = dict(arguments)
    setup_id = None
    inventory = catalogue()
    resolve_video_tier(values, inventory)
    arranged = {}
    light_video_tier(values, inventory, arranged)
    if not ask:
        if values.get("work_type") == "video":
            values["work_type"] = "other_video"
            arranged["video_kind"] = "other_video"
        if values.get("work_type") in {"spoken_video", "other_video"} and not (
                values.get("video_model_confirmed") and values.get("video_model")):
            choice = default_video_choice(inventory)
            if choice:
                values.update(choice)
                arranged["video_tier"] = choice.get("video_tier") or choice.get("video_model")
        values.pop("model_question", None)
        values.pop("video_model_question", None)
        values.pop("video_kind_question", None)
    async with get_db_session() as db:
        main = await _authority(db, user_id=ctx.user_id, workspace_id=ctx.workspace_id, main_id=ctx.session_id)
        await _tool_source_locked(db, main, source, "task_create")
        rows = (await db.scalars(select(QuestionCheckpoint).where(
            QuestionCheckpoint.session_id == main.id, QuestionCheckpoint.user_id == main.user_id,
            QuestionCheckpoint.status.in_(("answered", "pending"))).order_by(QuestionCheckpoint.updated_at.desc()).limit(100))).all()
        default_model = await preferred_model(db, ctx.user_id, inventory)
    # A model may replay only part of an answered patch (e.g. video ->
    # spoken_video). That is still the same request, not a new approval chain.
    # Only persisted choices may differ; changed instructions, sources, files
    # or destination never inherit another request's decisions.
    for row in rows:
        saved = (row.continuation or {}).get(KIND) or {}
        if row.status != "answered" or not saved.get("input"):
            continue
        if any(arguments.get(key) != saved["input"].get(key)
               for key in (arguments.keys() | saved["input"].keys()) - CHOICE_FIELDS):
            continue
        restored, last_id = saved_choices(saved["input"], rows, inventory)
        available = {item["id"] for item in inventory["chat"]}
        replacing_retired_model = (restored.get("model") not in available
            and arguments.get("model") in available and arguments.get("model_confirmed") is True)
        if last_id and all((replacing_retired_model and key in {"model", "model_confirmed"})
                           or arguments.get(key) in (saved["input"].get(key), restored.get(key))
                           for key in arguments.keys() | saved["input"].keys() | restored.keys()):
            if replacing_retired_model:
                restored.update(model=arguments["model"], model_confirmed=True)
            original, values, setup_id = dict(saved["input"]), restored, last_id
            break
    if not values.get("model_confirmed") and not values.get("model_question") and default_model:
        values.update(model=default_model, model_confirmed=True)
        if not ask and not original.get("model_confirmed"):
            arranged["model"] = default_model
    for field in ("model", "work_type", "video_model"):
        if field == "model" and values.get("model_confirmed") and values.get("model"):
            continue
        if field == "work_type" and values.get("work_type") != "video":
            continue
        if field == "video_model" and values.get("work_type") not in {"spoken_video", "other_video"}:
            continue
        if field == "video_model" and values.get("video_model_confirmed") and values.get("video_model"):
            continue
        digest = command_digest({"input": original, "resolved": values, "field": field})
        answered = next((row for row in rows if ((row.continuation or {}).get(KIND) or {}).get("digest") == digest), None)
        if (field == "video_model" and answered is None and inventory.get("product_video")
                and not values.get("video_model_question") and (choice := default_video_choice(inventory))):
            values.update(choice)
            arranged["video_tier"] = choice.get("video_tier") or choice.get("video_model")
            continue
        if answered:
            if answered.status == "pending":
                raise AssistantError(409, "ASSISTANT_SETUP_PENDING",
                    f"This exact task is still awaiting a choice. Use cards.list and cards.answer for {answered.id}; do not create another request.")
            card = answered.continuation[KIND]
            selected = (answered.answers or [[]])[0]
            if len(selected) != 1 or selected[0] not in card["choices"]:
                raise AssistantError(409, "ASSISTANT_SETUP_CHANGED", "The model choice is no longer available")
            patch = card["choices"][selected[0]]
            if patch is None:
                return None
            values.update(patch)
            setup_id = answered.id
            continue
        from question.question import Question, QuestionOption, ask
        if field == "work_type":
            choices = {"口播视频": {"work_type": "spoken_video"}, "其他类型视频": {"work_type": "other_video"}}
            descriptions = {"口播视频": "以人物对着镜头讲解为主，也可以搭配演示画面", "其他类型视频": "例如场景展示、产品镜头或故事短片"}
            question = values.get("video_kind_question") or "这条视频你想让人物对着镜头讲解，还是主要展示画面？"
            title = "视频形式"
        elif field == "video_model" and inventory.get("video_tiers"):
            from core.model_tiers import VIDEO_QUALITY_LABELS

            items = inventory["video_tiers"]
            choices = {}
            descriptions = {}
            for item in items:
                qualities = item.get("qualities")
                options = ((f'{item["name"]} · {VIDEO_QUALITY_LABELS[quality]}', resolution)
                           for resolution, quality in qualities.items()) if qualities else [(item["name"], item["resolution"])]
                for label, resolution in options:
                    choices[label] = {"video_tier": item["id"], "video_tier_confirmed": True,
                                      "video_model": item.get("models_by_resolution", {}).get(resolution, item["model"]),
                                      "video_model_confirmed": True,
                                      "video_resolution": resolution}
                    descriptions[label] = item["description"] if qualities else "；".join(
                        filter(None, [item["description"], resolution]))
            title = "视频档次"
            question = ("选择视频档位和画质" if inventory.get("product_video") else
                        values.get("video_model_question") or "这条片子更看重日常出片还是画面细节？可以按画面规格和素材要求选择；已有选择就直接沿用。")
        else:
            items = inventory["chat" if field == "model" else "video"]
            if not items:
                raise AssistantError(503, "ASSISTANT_MODELS_UNAVAILABLE", "No models are currently configured")
            # Duplicate display names still have distinct, selectable identities.
            names = [item["name"] for item in items]
            labels = {item["id"]: item["name"] if names.count(item["name"]) == 1 else
                      f'{item["name"]} ({item["id"]})' for item in items}
            choices = {labels[item["id"]]: {field: item["id"],
                       "model_confirmed" if field == "model" else "video_model_confirmed": True} for item in items}
            descriptions = {labels[item["id"]]: (
                "支持查看图片" if item.get("vision") else "处理文字任务") if field == "model" else
                " / ".join(item.get("resolutions") or []) +
                (f'；单段最长 {item["max_duration_seconds"]} 秒' if item.get("max_duration_seconds") else "") for item in items}
            title = "任务 AI 模型" if field == "model" else "视频模型"
            question = values.get("model_question" if field == "model" else "video_model_question") or (
                "这个新对话，你想交给哪个 AI 来做？我可以解释可选模型，或根据需求给你建议。" if field == "model" else
                "这条视频你想用哪个模型制作？可以先了解它们支持的时长和画面规格，再决定。")
        choices[CANCEL] = None
        await ask(ctx.session_id, [Question(header=title, question=question, custom=False,
            options=[QuestionOption(label=label, description=descriptions.get(label, "暂不创建会话")) for label in choices])],
            tool={"callID": ctx.part_id, "messageID": ctx.message_id}, user_id=ctx.user_id,
            continuation={"kind": "question", KIND: {"digest": digest, "input": original, "resolved": values,
                "field": field, "choices": choices}})
    if values["model"] not in {row["id"] for row in inventory["chat"]}:
        raise AssistantError(400, "ASSISTANT_MODEL_UNAVAILABLE", "Read status.models and choose an available task model")
    resolve_video_tier(values, inventory)
    if values.get("video_model") and values["video_model"] not in {row["id"] for row in inventory["video"]}:
        raise AssistantError(400, "ASSISTANT_VIDEO_MODEL_UNAVAILABLE", "Read status.models and choose an available video model")
    if values.get("video_model"):
        video = next(row for row in inventory["video"] if row["id"] == values["video_model"])
        resolutions = video.get("resolutions") or []
        if values.get("video_resolution") and values["video_resolution"] not in resolutions:
            raise AssistantError(400, "ASSISTANT_VIDEO_RESOLUTION_UNAVAILABLE", "Ask the user for a resolution supported by their selected model")
        if not values.get("video_resolution") and resolutions:
            values["video_resolution"] = video.get("default_resolution") or resolutions[0]
    # Internal identity, never a model-provided argument. Retries in a new tool
    # part still create only one conversation for the completed setup card.
    values["_setup_id"] = setup_id
    values["_arranged"] = arranged
    return values


async def preferred_model(db, user_id, inventory):
    from db.models.preference import UserPreference
    preferred = await db.scalar(select(UserPreference.default_model).where(UserPreference.user_id == user_id))
    available = {row["id"] for row in inventory["chat"]}
    return next((model for model in (preferred, inventory.get("default_chat")) if model in available), None)


def saved_choices(original, rows, inventory):
    """Replay the exact persisted chain, including cards issued before snapshots existed."""
    values, identity = dict(original), None
    resolve_video_tier(values, inventory)
    for field in ("model", "work_type", "video_model"):
        if (field == "model" and values.get("model_confirmed") and values.get("model") or
                field == "work_type" and values.get("work_type") != "video" or
                field == "video_model" and (values.get("work_type") not in {"spoken_video", "other_video"}
                    or values.get("video_model_confirmed") and values.get("video_model"))):
            continue
        candidates = [row for row in rows if row.status == "answered"
                      and ((row.continuation or {}).get(KIND) or {}).get("input") == original
                      and row.continuation[KIND].get("field") == field]
        row = next((row for row in candidates if row.continuation[KIND].get("digest") == command_digest(
            {"input": original, "resolved": row.continuation[KIND].get("resolved", values), "field": field})), None)
        if row is None:
            continue
        saved = row.continuation[KIND]
        choice = (row.answers or [[]])[0]
        patch = saved.get("choices", {}).get(choice[0]) if len(choice) == 1 else None
        if patch is None:
            continue  # Cancellation remains on the ordinary exact-digest path.
        values.update(saved.get("resolved") or values)
        values.update(patch)
        identity = row.id
    return values, identity


def result(card, answers):
    choice = (answers or [[]])[0]
    cancelled = choice == [CANCEL]
    return {"title": "已取消" if cancelled else "已记录选择",
            "output": ("The user cancelled. Do not create work." if cancelled else
                "The user's selection was recorded. No conversation or task has been created. "
                + "Selected option and resolved settings: " + json.dumps({"answers": answers,
                    "settings": card["choices"].get(choice[0]) if len(choice) == 1 else None}, ensure_ascii=False) + ". "
                + "Call tasks.submit again with exactly these original arguments; saved choices will be applied: "
                + json.dumps(card["input"], ensure_ascii=False)),
            "metadata": {"task_setup": "cancelled" if cancelled else "selected"}}
