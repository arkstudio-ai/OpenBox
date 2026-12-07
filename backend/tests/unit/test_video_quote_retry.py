"""A shot of an approved video quote that the provider refused can be retried within the same approval.

The approval admits a fixed number of shots per duration. A refused attempt
charges nothing, so it must not use up a slot: otherwise the explicitly allowed
``:retry:N`` submission was refused and the person had to approve a new card.
An attempt whose submission may have reached the provider keeps its slot.
"""
import pytest

from db.base import get_db_session
from db.models.session import Session
from db.models.video_job import VideoJob
from question import question as q
from tests.unit.test_durable_questions import checkpoint, state  # noqa: F401
from tool.builtin.question_tool import QuestionArgs, to_questions


async def test_a_refused_approved_shot_can_be_retried_without_a_new_review(state):
    from tool.framework.tool import ToolContext
    from video.jobs import create_pending_job
    from video.providers.router import VideoRequestError

    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        session.video_model, session.video_resolution = "JusuanHub-MiniMax-H3", "768p"
    qs = to_questions(QuestionArgs.model_validate({"questions": [{"question": "Make it?",
        "purpose": "review", "review_content": "Two puppy shots", "options": [
            {"label": "Revise"}, {"label": "Go", "video_seconds": [5, 5]}]}]}))
    request_id = await checkpoint(questions=qs)
    price = (await q.get_request(request_id, "u1")).questions[0].detail["video_quote"]["shot_credits"]["5"]
    await q.reply(request_id, [["Go"]], "u1")
    ctx = ToolContext(session_id="s1", user_id="u1", project_id="p1", workspace_id="w1", message_id="m-p1")

    async def submit(key):
        return await create_pending_job(ctx=ctx, kind="segment", idempotency_key=key, model="JusuanHub-MiniMax-H3",
            prompt="puppy", request_data={"resolution": "768p", "duration": 5, "billing_quote": {"credits": price}},
            filename=None, request_hash=key)

    async def end(job, status, error):
        async with get_db_session() as db:
            row = await db.get(VideoJob, job.id)
            row.status, row.error = status, error

    first, _, created = await submit("shot1")
    second, _, _ = await submit("shot2")
    assert created
    with pytest.raises(VideoRequestError, match="All approved shots"):
        await submit("shot3")

    # The provider refused the first shot before accepting it: nothing was charged.
    await end(first, "failed", "Provider refused the request: content review")
    retry, _, created = await submit("shot1:retry:1")
    assert created and retry.id != first.id
    with pytest.raises(VideoRequestError, match="All approved shots"):
        await submit("shot1:retry:2")

    # An attempt that may have reached the provider keeps its slot.
    await end(second, "failed", "Submission outcome may be ambiguous; reconcile before retrying")
    with pytest.raises(VideoRequestError, match="All approved shots"):
        await submit("shot2:retry:1")
