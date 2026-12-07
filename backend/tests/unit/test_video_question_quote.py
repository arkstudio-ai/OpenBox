"""The same durable review displays the server price in regular and guided chat."""
import pytest

from db.base import get_db_session
from db.models.session import Session
from question import question as q
from tests.unit.test_durable_questions import checkpoint, state  # noqa: F401
from tool.builtin.question_tool import QuestionArgs, to_questions


@pytest.mark.parametrize("guided", [False, True], ids=["chat", "light"])
async def test_price_is_scoped_to_review_and_frozen_across_retry(state, guided, monkeypatch):
    from billing import partner
    from billing.media import quote_generation

    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        session.video_model = "JusuanHub-MiniMax-H3"
        session.video_resolution = "768p"
        session.light_entry = "video" if guided else None

    calls = []
    def price(tariff, model, resolution, seconds):
        calls.append((tariff, model, resolution, seconds))
        return quote_generation(model, resolution, seconds)
    monkeypatch.setattr(partner, "generation_quote", price)

    review = {"purpose": "review", "requires_confirmation": True, "review_content": "A puppy playing ball",
              "question": "Make it?", "options": [{"label": "就这样，开始做" if guided else "Go"}, {"label": "Revise"}]}
    if guided:
        review["step_id"] = "confirm"
    else:
        review["options"][0]["video_seconds"] = [5, 10]
    qs = to_questions(QuestionArgs.model_validate({"questions": [review, {"question": "Anything else?"}]}))
    request_id = await checkpoint(questions=qs)
    request = await q.get_request(request_id, "u1")
    quote = request.questions[0].detail["video_quote"]
    assert quote["seconds"] == 15 and quote["credits"] == "3600"
    assert request.questions[0].requires_confirmation
    assert request.questions[1].detail is None
    expected = [15] if guided else [5, 10]
    assert sorted(calls) == [(None, "JusuanHub-MiniMax-H3", "768p", seconds) for seconds in expected]
    assert request.questions[0].options[0].estimated_credits == "3600"

    async with get_db_session() as db:
        (await db.get(Session, "s1")).video_resolution = "1080p"
    with pytest.raises(q.QuestionSuspended) as repeated:
        await q.ask("s1", qs, request.tool, "u1")
    assert repeated.value.request_id == request.id
    assert len(calls) == len(expected)
    with pytest.raises(q.QuestionConflict, match="重新报价"):
        await q.reply(request_id, [[request.questions[0].options[0].label], ["OK"]], "u1")
    assert (await q.get_request(request_id, "u1")).status == "pending"
    await q.reply(request_id, [["Revise"], ["OK"]], "u1")
    assert (await q.get_request(request_id, "u1")).status == "answered"
    assert (await q.get_request(request_id, "u1")).questions[0].detail["video_quote"] == quote


async def test_existing_question_rejects_changed_card(state):
    qs = [q.Question(question="First", options=[q.QuestionOption(label="OK")])]
    request_id = await checkpoint(questions=qs)
    request = await q.get_request(request_id, "u1")
    qs[0].question = "Different proposal"
    with pytest.raises(q.QuestionConflict):
        await q.ask("s1", qs, request.tool, "u1")


async def test_unpriced_review_is_not_presented_as_free(state, monkeypatch):
    from billing import partner
    from billing.media import MediaQuote
    def unavailable(*_):
        return MediaQuote("unknown", "?", 0, None, {})
    monkeypatch.setattr(partner, "generation_quote", unavailable)
    qs = to_questions(QuestionArgs.model_validate({"questions": [{"question": "Go?", "purpose": "review",
        "review_content": "One shot", "options": [{"label": "Go", "video_seconds": [5]}]}]}))
    with pytest.raises(ValueError, match="verified price"):
        await checkpoint(questions=qs)


@pytest.mark.parametrize("seconds", [[15], [5, 10]])
async def test_paid_job_consumes_only_the_reviewed_shots_in_its_turn(state, seconds):
    from db.models.message import Message
    from question import runtime
    from video.jobs import create_pending_job
    from video.providers.router import VideoRequestError
    from tool.framework.tool import ToolContext

    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        session.video_model, session.video_resolution = "JusuanHub-MiniMax-H3", "768p"
    qs = to_questions(QuestionArgs.model_validate({"questions": [{"question": "Make it?",
        "purpose": "review", "review_content": "One puppy shot", "options": [
            {"label": "Revise"}, {"label": "Go", "video_seconds": seconds}]}]}))
    request_id = await checkpoint(questions=qs)
    ctx = ToolContext(session_id="s1", user_id="u1", project_id="p1", workspace_id="w1", message_id="m-p1")
    async def submit(key, price="3600", duration=15, final_clip=False):
        return await create_pending_job(ctx=ctx, kind="segment", idempotency_key=key, model="JusuanHub-MiniMax-H3",
            prompt="puppy", request_data={"resolution": "768p", "duration": duration, "final_clip": final_clip,
                                         "billing_quote": {"credits": price}},
            filename=None, request_hash=key)
    with pytest.raises(VideoRequestError, match="approved video quote"):
        await submit("early")
    await q.reply(request_id, [["Go"]], "u1")
    if len(seconds) > 1:
        with pytest.raises(VideoRequestError, match="approved sequence"):
            await submit("not-a-finished-video", "1200", 5, final_clip=True)
        assert (await submit("source", "1200", 5))[2]
        return
    # A whole-production plan may be replaced before the resumed Agent submits.
    # It cannot overwrite the per-question spend scope or its used shot slots.
    from billing.plan_quote import PlanItem, register
    await register("s1", [PlanItem(kind="generation", seconds=15)])
    with pytest.raises(VideoRequestError, match="approved video quote"):
        await submit("rate-changed", "7200")
    with pytest.raises(VideoRequestError, match="approved video quote"):
        await submit("longer", "3600", 20)
    job, _, created = await submit("first", final_clip=True)
    assert created
    duplicate, _, created = await submit("first")
    assert not created and duplicate.id == job.id
    with pytest.raises(VideoRequestError, match="All approved shots"):
        await submit("second")
    # Later human instructions and their own assistant messages are a new scope.
    async with get_db_session() as db:
        db.add(Message(id="later-turn", role="user", session_id="s1", user_id="u1", created_at=runtime.now()))
        await db.flush()
        db.add(Message(id="later-answer", role="assistant", parent_id="later-turn", session_id="s1",
                       user_id="u1", created_at=runtime.now()))
    ctx.message_id = "later-answer"
    assert (await submit("later", "7200"))[2]


@pytest.mark.parametrize("argument", ["name", "skill"])
@pytest.mark.parametrize(("skill_name", "legacy_step", "requires_seconds"), [
    ("light-video", True, True), ("light-video", False, True),
    ("video-production", True, True), ("video-production", False, False),
])
async def test_generic_confirmation_requires_seconds_only_after_this_turn_loaded_a_video_skill(
    state, skill_name, legacy_step, requires_seconds, argument,
):
    from db.models.message import Message
    from db.models.part import Part
    from question import runtime

    async with get_db_session() as db:
        db.add(Message(id="skill-msg", session_id="s1", user_id="u1", role="assistant",
                       parent_id="m-p1", created_at=runtime.now()))
        await db.flush()
        db.add(Part(id="skill-part", message_id="skill-msg", session_id="s1", user_id="u1", type="tool",
                    data={"tool": "skill", "input": {argument: skill_name}, "status": "completed"},
                    created_at=runtime.now()))
    qs = to_questions(QuestionArgs.model_validate({"questions": [{"question": "Make it?", **({"step_id": "confirm"} if legacy_step else {}),
        "purpose": "review", "requires_confirmation": True, "review_content": "Proposal"}]}))
    if requires_seconds:
        with pytest.raises(ValueError, match="video_seconds"):
            await checkpoint(questions=qs)
    else:
        # A multi-step production can request content approval before it prices generation.
        rid = await checkpoint(questions=qs)
        assert "video_quote" not in (await q.get_request(rid, "u1")).questions[0].detail
        await q.reply(rid, [["OK"]], "u1")
    # Identical card text in an unrelated turn must not be treated as video spending.
    rid = await checkpoint(questions=qs, part_id="p2")
    assert "video_quote" not in (await q.get_request(rid, "u1")).questions[0].detail


async def test_parallel_jobs_cannot_buy_two_takes_on_one_approved_shot(state):
    import asyncio
    import os
    from tool.framework.tool import ToolContext
    from video.jobs import create_pending_job
    from video.providers.router import VideoRequestError
    if not os.environ.get("OBX_QUESTION_TEST_DATABASE_URL"):
        pytest.skip("Concurrent row locking needs PostgreSQL")
    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        session.video_model, session.video_resolution = "JusuanHub-MiniMax-H3", "768p"
    qs = to_questions(QuestionArgs.model_validate({"questions": [{"question": "Make it?",
        "purpose": "review", "review_content": "One shot", "options": [{"label": "Go", "video_seconds": [15]}]}]}))
    rid = await checkpoint(questions=qs)
    await q.reply(rid, [["Go"]], "u1")
    ctx = ToolContext(session_id="s1", user_id="u1", project_id="p1", workspace_id="w1", message_id="m-p1")
    results = await asyncio.gather(*(create_pending_job(
        ctx=ctx, kind="segment", idempotency_key=key, model="JusuanHub-MiniMax-H3", prompt="test",
        request_data={"duration": 15, "resolution": "768p", "billing_quote": {"credits": "3600"}},
        filename=None, request_hash=key) for key in ("a", "b")), return_exceptions=True)
    assert sum(isinstance(result, tuple) and result[2] for result in results) == 1
    assert sum(isinstance(result, VideoRequestError) for result in results) == 1


async def test_video_review_recognizes_a_selected_skill_without_a_tool_call(state):
    from db.models.message import Message
    from db.models.part import Part
    from question import runtime
    from video.review_quote import _using_video_skill

    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        db.add_all([Message(id="selected-input", role="user", session_id="s1", user_id="u1", created_at=runtime.now()),
                    Message(id="selected-answer", role="assistant", parent_id="selected-input",
                            session_id="s1", user_id="u1", created_at=runtime.now())])
        await db.flush()
        db.add(Part(id="selected-text", message_id="selected-input", session_id="s1", user_id="u1", type="text",
                    created_at=runtime.now(), data={"origin": "human", "origin_ref": {"selected_skills": ["video-production"]}}))
        await db.flush()
        assert await _using_video_skill(db, session, "selected-answer")
