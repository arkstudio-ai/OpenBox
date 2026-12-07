"""The priced approval of a specific turn's video shots."""
from decimal import Decimal

from sqlalchemy import JSON, func, select, type_coerce

from billing import partner
from core.config import get_config
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from question.question import QuestionConflict
from video.providers.router import VideoRequestError
from video.tools.model_card import describe, session_choice


class VideoPriceChanged(QuestionConflict):
    code = "VIDEO_REVIEW_PRICE_CHANGED"


async def _turn(db, session, message_id):
    parent = await db.scalar(select(Message.parent_id).where(
        Message.id == message_id, Message.session_id == session.id, Message.user_id == session.user_id))
    return parent or message_id


async def _using_video_skill(db, session, message_id, *, single_clip=False):
    turn = await _turn(db, session, message_id)
    data = type_coerce(Part.data, JSON)
    videos = {"light-video"} if single_clip else {"light-video", "video-production"}
    called = await db.scalar(select(Part.id).join(Message, Message.id == Part.message_id).where(
        Part.session_id == session.id, Part.user_id == session.user_id, Part.type == "tool",
        Message.parent_id == turn, func.coalesce(Part.canonical_tool_id, data["tool"].as_string()) == "skill",
        data["status"].as_string() == "completed", func.coalesce(
            data["input"]["name"].as_string(), data["input"]["skill"].as_string()).in_(videos),
    ).limit(1))
    if called:
        return True
    selected = await db.scalars(select(Part.data).join(Message, Message.id == Part.message_id).where(
        Part.message_id == turn, Message.role == "user", Part.type == "text",
        Part.session_id == session.id, Part.user_id == session.user_id))
    return any(p.get("origin") == "human" and not p.get("synthetic") and not p.get("ignored")
               and videos.intersection((p.get("origin_ref") or {}).get("selected_skills") or []) for p in selected)

def _snapshot(config, session, tariff, seconds):
    choice = session_choice(config, session.video_model, session.video_resolution)
    amounts = {}
    for duration in set(seconds):
        price = partner.generation_quote(tariff, choice.model, choice.resolution, duration)
        if price.credits is None:
            raise ValueError("No verified price for this video generation review. Check the selected tier and duration.")
        amounts[str(duration)] = format(price.credits.normalize(), "f")
    total = sum(Decimal(amounts[str(duration)]) for duration in seconds)
    return {"model": choice.model, "resolution": choice.resolution, "seconds": sum(seconds),
            "tier_label": describe(config, choice)["tier_label"], "credits": format(total.normalize(), "f"),
            "shot_credits": amounts}


class VideoReviewQuote:
    name = "video.review_quote"

    async def bind_locked(self, db, session, execution, row):
        updated = list(row.questions)
        priced = False
        for index, question in enumerate(row.questions):
            detail = question.get("detail") or {}
            if detail.get("purpose") != "review":
                continue
            seconds, approve = detail.get("video_seconds"), detail.get("approve")
            if not seconds:
                confirm_step = (detail.get("light") or {}).get("step_id") == "confirm"
                if not (confirm_step or question.get("requires_confirmation")):
                    continue
                if confirm_step and session.light_entry == "video" and not session.light_production:
                    # Historic guided single-shot cards have a fixed recipe and a named start option.
                    if any(o.get("label") == "就这样，开始做" for o in question["options"]):
                        seconds, approve = [15], "就这样，开始做"
                if not seconds:
                    if await _using_video_skill(db, session, row.message_id, single_clip=not confirm_step):
                        raise ValueError("This video review needs video_seconds on the option that starts paid generation.")
                    continue
            if priced:
                raise ValueError("Ask one paid video review at a time")
            priced = True
            tariff = await partner.context_from_row(session, db=db)
            quote = _snapshot(get_config(), session, tariff, seconds)
            updated[index] = {**question, "requires_confirmation": True,
                              "options": [{**o, "estimated_credits": quote["credits"]} if o["label"] == approve else o
                                          for o in question["options"]],
                              "detail": {**detail, "video_quote": quote}}
            row.continuation = {**row.continuation, "video_review": {
                "turn": await _turn(db, session, row.message_id), "approve": approve, "index": index,
                "seconds": seconds, "approved": False, "admitted": {}}}
        if priced:
            row.questions = updated

    async def resolved_locked(self, db, row):
        if row.status != "answered" or not any((q.get("detail") or {}).get("video_quote") for q in row.questions):
            return
        session = await db.get(Session, row.session_id)
        scope = row.continuation["video_review"]
        index = scope["index"]
        if row.answers[index] != [scope["approve"]]:
            return
        snapshot = row.questions[index]["detail"]["video_quote"]
        tariff = await partner.context_from_row(session, db=db)
        try:
            current = _snapshot(get_config(), session, tariff, scope["seconds"])
        except ValueError as exc:
            raise VideoPriceChanged("视频价格暂不可用，请修改方案后重新报价。") from exc
        if any(current[k] != snapshot[k] for k in ("model", "resolution", "shot_credits")):
            raise VideoPriceChanged("视频档位或价格已变更，请选择修改方案后重新报价。")
        row.continuation = {**row.continuation, "video_review": {**scope, "approved": True}}


async def _released_slots(db, ctx, keys) -> set[str]:
    """Approved slots whose attempt ended without a charge, so a technical retry may use them again.

    The same rule as a direct ``:retry:N`` submission: the attempt failed or was
    cancelled and its submission is not in doubt. An attempt that may have
    reached the provider keeps its slot, so the approved price is never spent twice.
    """
    if not keys:
        return set()
    from db.models.video_job import VideoJob
    from video.jobs import submission_unknown

    jobs = (await db.scalars(select(VideoJob).where(
        VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
        VideoJob.idempotency_key.in_(keys)))).all()
    return {job.idempotency_key for job in jobs
            if job.status in {"failed", "cancelled"} and not submission_unknown(job)}


async def admit_shot(db, ctx, *, key, model, request):
    """Consume a quoted shot in the same transaction that creates the billable job."""
    if not ctx.session_id or not ctx.message_id:
        return
    # The turn index bounds this to one generation. A resumed question keeps
    # its generation; superseding inputs invalidate it. Lock the checkpoint
    # alone, so media admission never takes the session lock under a balance lock.
    caller_turn = select(func.coalesce(Message.parent_id, Message.id)).where(
        Message.id == ctx.message_id, Message.session_id == ctx.session_id,
        Message.user_id == ctx.user_id).scalar_subquery()
    checkpoint = await db.scalar(select(QuestionCheckpoint).join(
        SessionExecution, SessionExecution.session_id == QuestionCheckpoint.session_id
    ).where(QuestionCheckpoint.session_id == ctx.session_id, QuestionCheckpoint.user_id == ctx.user_id,
            QuestionCheckpoint.generation == SessionExecution.generation,
            type_coerce(QuestionCheckpoint.continuation, JSON)["video_review"]["turn"].as_string() == caller_turn
    ).order_by(QuestionCheckpoint.created_at.desc(), QuestionCheckpoint.id.desc()).limit(1)
       .with_for_update(of=QuestionCheckpoint))
    if checkpoint is None:
        return
    scope = checkpoint.continuation["video_review"]
    if request.get("final_clip") and len(scope["seconds"]) != 1:
        raise VideoRequestError("These shots belong to an approved sequence. Omit final_clip and assemble the reviewed shots.")
    quote = checkpoint.questions[scope["index"]]["detail"]["video_quote"]
    duration = request.get("duration")
    billed = (request.get("billing_quote") or {}).get("credits")
    expected = quote.get("shot_credits", {}).get(str(duration))
    if (not scope["approved"] or model != quote["model"] or request.get("resolution") != quote["resolution"]
            or billed is None or expected is None or Decimal(billed) != Decimal(expected)):
        raise VideoRequestError("The shot differs from the approved video quote. Review the updated scope and price first.")
    admitted = scope["admitted"]
    if key in admitted:
        return  # A concurrent retry of the same job resolves through the job's unique key.
    used = [slot for slot, seconds in admitted.items() if seconds == duration]
    if len(used) - len(await _released_slots(db, ctx, used)) >= scope["seconds"].count(duration):
        raise VideoRequestError("All approved shots of this duration were submitted. Review any additional shots first.")
    checkpoint.continuation = {**checkpoint.continuation, "video_review": {**scope, "admitted": {**admitted, key: duration}}}
