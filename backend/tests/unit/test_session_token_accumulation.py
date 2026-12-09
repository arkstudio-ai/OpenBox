"""会话级 token 累计：每步开头刷新上下文进度条不能把上一步累加的总量覆盖掉。

2026-09-02 上海 gw2 实测：10 步会话每条消息的 tokens 都对，但 sessions.token_usage
只等于最后一步。原因是 loop 每步开始把运行开始时加载的旧 token_usage 快照
（只改了 context/limit）整个写回，冲掉了 update_session_tokens 上一步累加的结果。
"""
import uuid
from datetime import datetime, timezone

from models.message import TokenUsage
from session.session import (
    get_session,
    update_session_context,
    update_session_tokens,
)
from tests.unit.test_durable_questions import state  # noqa: F401  (a file database: concurrent transactions)

USER = "tok-acc-user"


async def _insert_session(session_id: str, model: str = "anthropic/claude-sonnet-4"):
    from db.base import get_db_session
    from db.models.session import Session as SessionORM

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(SessionORM(
            id=session_id,
            user_id=USER,
            project_id="default",
            title="t",
            model=model,
            status="idle",
            token_usage={},
            created_at=now,
            updated_at=now,
        ))


async def _run_step(session_id: str, step: TokenUsage, ctx: int, limit: int):
    """模拟 loop 一步：开头刷新进度条（context/limit），结尾累加本步 tokens。"""
    await update_session_context(session_id, context=ctx, limit=limit, user_id=USER)
    await update_session_tokens(session_id, step, user_id=USER)


async def test_two_steps_accumulate_input_and_output():
    sid = "sess_" + uuid.uuid4().hex[:10]
    await _insert_session(sid)

    step1 = TokenUsage(input=10509, output=80, cache=100, total=10589, cost=0.01)
    step2 = TokenUsage(input=13249, output=119, cache=200, total=13368, cost=0.02)

    await _run_step(sid, step1, ctx=10000, limit=200_000)
    await _run_step(sid, step2, ctx=13000, limit=200_000)

    final = await get_session(sid, user_id=USER)
    assert final is not None and final.token_usage is not None
    tu = final.token_usage
    assert tu.input == step1.input + step2.input
    assert tu.output == step1.output + step2.output
    assert tu.cache == step1.cache + step2.cache
    assert tu.total == step1.total + step2.total
    assert abs(tu.cost - (step1.cost + step2.cost)) < 1e-9
    # context 是最后一步的窗口大小，不累加
    assert tu.context == step2.total
    assert tu.limit > 0


async def test_update_session_context_only_touches_context_and_limit():
    sid = "sess_" + uuid.uuid4().hex[:10]
    await _insert_session(sid)

    await update_session_tokens(sid, TokenUsage(input=500, output=50, total=550, cost=0.005), user_id=USER)
    before = (await get_session(sid, user_id=USER)).token_usage
    assert before is not None and before.input == 500

    returned = await update_session_context(sid, context=4321, limit=128_000, user_id=USER)
    assert returned is not None
    after = (await get_session(sid, user_id=USER)).token_usage

    assert after.context == 4321
    assert after.limit == 128_000
    assert after.input == before.input
    assert after.output == before.output
    assert after.cache == before.cache
    assert after.total == before.total
    assert after.cost == before.cost


async def test_update_session_context_missing_session_returns_none():
    assert await update_session_context("sess_does_not_exist", context=1, limit=2, user_id=USER) is None


async def test_update_session_tokens_writes_only_under_its_run_fence():
    """计数的读和写在同一个带围栏的事务里：持有租约时累加，租约释放后拒绝写入。"""
    import pytest

    from agent import driver
    from agent.run_fence import LeaseLostError
    from tests.unit.test_agent_driver import _seed

    user_id, session_id = await _seed()
    lease = await driver.reserve_run(session_id, user_id)
    fence = (session_id, lease.run_id, lease.generation)
    try:
        await update_session_tokens(session_id, TokenUsage(input=7, output=3, total=10), user_id=user_id,
                                    run_fence=fence)
    finally:
        await lease.release(session_status="idle")
    assert (await get_session(session_id, user_id=user_id)).token_usage.total == 10

    with pytest.raises(LeaseLostError):
        await update_session_tokens(session_id, TokenUsage(input=1, output=1, total=2), user_id=user_id,
                                    run_fence=fence)
    assert (await get_session(session_id, user_id=user_id)).token_usage.total == 10


async def test_a_step_finish_and_its_session_tokens_commit_together():
    """步末的消息结算和会话累计在同一个带围栏的事务里：一起提交，围栏失效时一起不写。"""
    import pytest

    from agent import driver
    from agent.run_fence import LeaseLostError
    from db.base import get_db_session
    from db.models.message import Message as MessageORM
    from session.session import create_assistant_message, create_user_message, update_message_info
    from tests.unit.test_agent_driver import _seed

    user_id, session_id = await _seed()
    await update_session_tokens(session_id, TokenUsage(input=1, output=1, total=2), user_id=user_id)
    prompt = await create_user_message(session_id, "hi", user_id=user_id)
    lease = await driver.reserve_run(session_id, user_id)
    fence = (session_id, lease.run_id, lease.generation)
    try:
        info = await create_assistant_message(session_id, prompt.id, user_id=user_id, run_fence=fence)
        info.finish, info.tokens = "stop", TokenUsage(input=7, output=3, total=10)
        await update_message_info(info, user_id=user_id, run_fence=fence, session_tokens=info.tokens)
    finally:
        await lease.release(session_status="idle")
    usage = (await get_session(session_id, user_id=user_id)).token_usage
    assert (usage.input, usage.output, usage.total, usage.context) == (8, 4, 12, 10)

    info.finish = "error"
    with pytest.raises(LeaseLostError):
        await update_message_info(info, user_id=user_id, run_fence=fence,
                                  session_tokens=TokenUsage(input=5, output=5, total=10))
    assert (await get_session(session_id, user_id=user_id)).token_usage.total == 12
    async with get_db_session() as db:
        assert (await db.get(MessageORM, info.id)).finish == "stop"


async def test_update_session_tokens_leaves_a_deleted_session_alone():
    from sqlalchemy import update

    from db.base import get_db_session
    from db.models.session import Session as SessionORM

    sid = "sess_" + uuid.uuid4().hex[:10]
    await _insert_session(sid)
    await update_session_tokens(sid, TokenUsage(input=5, output=5, total=10), user_id=USER)
    async with get_db_session() as db:
        await db.execute(update(SessionORM).where(SessionORM.id == sid).values(is_deleted=True))
    # A session that is gone is left alone; its stale fence is not even checked.
    await update_session_tokens(sid, TokenUsage(input=1, output=1, total=2), user_id=USER,
                                run_fence=(sid, "no-such-run", 1))
    async with get_db_session() as db:
        stored = await db.get(SessionORM, sid)
    assert stored.token_usage["total"] == 10


async def test_replayed_terminal_receipt_counts_once_and_keeps_later_metadata():
    from session.session import create_assistant_message, create_user_message, update_message_info
    from tests.unit.test_agent_driver import _seed

    uid, sid = await _seed()
    prompt = await create_user_message(sid, "hello", user_id=uid)
    assistant = await create_assistant_message(sid, prompt.id, user_id=uid)
    assistant.finish = "error"
    # A finish may be known before its first usage receipt arrives.
    await update_message_info(assistant, user_id=uid)
    receipt = TokenUsage(input=100, output=9, total=109, cache_read=80, credits="0.5")
    assistant.tokens = receipt
    await update_message_info(assistant, user_id=uid, session_tokens=receipt)
    # Reconnect after the commit acknowledgement was lost. A repeated receipt
    # must not add costs or prevent a legitimate update to the same message.
    assistant.structured = {"source": "recovery"}
    await update_message_info(assistant, user_id=uid, session_tokens=receipt)
    totals = (await get_session(sid, user_id=uid)).token_usage
    assert (totals.total, totals.cache_read, totals.credits, totals.context) == (109, 80, "0.5", 0)
    from db.base import get_db_session
    from db.models.message import Message
    async with get_db_session() as db:
        row = await db.get(Message, assistant.id)
        assert row.finish == "error" and row.structured == {"source": "recovery"}
        assert row.tokens["total"] == 109


async def test_explicit_zero_terminal_receipt_is_settled():
    from session.session import create_assistant_message, create_user_message, update_message_info
    from tests.unit.test_agent_driver import _seed

    uid, sid = await _seed()
    prompt = await create_user_message(sid, "hello", user_id=uid)
    assistant = await create_assistant_message(sid, prompt.id, user_id=uid)
    assistant.finish = "stop"
    assistant.tokens = TokenUsage(input=0, output=0, total=0, cache_read=0, credits="0")
    await update_message_info(assistant, user_id=uid, session_tokens=assistant.tokens)
    replay = TokenUsage(input=100, total=100, cache_read=20, credits="1")
    assistant.tokens = replay
    await update_message_info(assistant, user_id=uid, session_tokens=replay)
    totals = (await get_session(sid, user_id=uid)).token_usage
    assert (totals.total, totals.cache_read, totals.credits) == (0, 0, "0")
    assert assistant.tokens.total == 0 and assistant.tokens.cache_read == 0


async def test_replayed_retry_attempt_reuses_earliest_part_id_and_receipt():
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.part import Part
    from models.message import RetryPart
    from session.session import create_assistant_message, create_user_message, save_part
    from tests.unit.test_agent_driver import _seed

    uid, sid = await _seed()
    user = await create_user_message(sid, "hello", user_id=uid)
    assistant = await create_assistant_message(sid, user.id, user_id=uid)

    def retry(attempt):
        return RetryPart(attempt=attempt, reason="timeout", message_id=assistant.id, session_id=sid,
                         usage=TokenUsage(input=6, total=6, cache_read=0))

    original, replay, next_attempt = retry(1), retry(1), retry(2)
    assert original.id != replay.id
    for part in (original, replay, next_attempt, next_attempt):
        await save_part(part, is_new=True, user_id=uid)
    assert replay.id == original.id
    async with get_db_session() as db:
        ids = set(await db.scalars(select(Part.id).where(Part.message_id == assistant.id, Part.type == "retry")))
    assert ids == {original.id, next_attempt.id}
    usage = (await get_session(sid, user_id=uid)).token_usage
    assert (usage.total, usage.cache_read, usage.context) == (12, 0, 0)


async def test_fee_without_token_counts_preserves_last_context():
    from agent.context.token_accounting import step_token_usage

    sid = "sess_" + uuid.uuid4().hex[:10]
    await _insert_session(sid)
    await update_session_context(sid, 230, 1000, user_id=USER)
    await update_session_tokens(sid, step_token_usage({"cost": 0.25, "credits": "0.25"}), user_id=USER)
    usage = (await get_session(sid, user_id=USER)).token_usage
    assert (usage.context, usage.total, usage.credits) == (230, 0, "0.25")
    await update_session_tokens(sid, step_token_usage({"input": 0, "output": 0}), user_id=USER)
    assert (await get_session(sid, user_id=USER)).token_usage.context == 0



async def test_a_context_refresh_racing_a_step_keeps_the_step_tokens(state):
    """Refreshing the context bar and adding a step's tokens may run at the same time.

    Compaction refreshes the bar while another writer adds a step's tokens.
    The refresh read the counters and wrote them back in two transactions, so
    tokens added in between were overwritten. ``state`` is a file database
    (or PostgreSQL): the in-memory one shares a single connection.
    """
    import asyncio

    steps = 20
    await asyncio.gather(*(
        call
        for n in range(steps)
        for call in (
            update_session_context("s1", context=n, limit=200_000, user_id="u1"),
            update_session_tokens("s1", TokenUsage(input=10, output=1, total=11), user_id="u1"),
        )
    ))

    usage = (await get_session("s1", project_id="p1", user_id="u1")).token_usage
    assert (usage.input, usage.output, usage.total) == (10 * steps, steps, 11 * steps)
