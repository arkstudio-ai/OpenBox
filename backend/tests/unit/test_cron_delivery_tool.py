"""Webhook delivery SSRF hardening + chat-tool recursion guard."""
import uuid
from datetime import datetime, timezone

import pytest

from cron.delivery import dispatch_delivery
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_web_fetch import servers  # noqa: F401


async def test_dispatch_none_succeeds_quietly():
    result = await dispatch_delivery({}, job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1)
    assert result.success is True


async def test_dispatch_channel_still_unimplemented():
    result = await dispatch_delivery(
        {"mode": "channel", "channel": "slack"},
        job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1,
    )
    assert result.success is False


async def test_webhook_to_private_address_is_refused_at_send_time():
    """Even if a bad URL slipped past creation-time validation."""
    result = await dispatch_delivery(
        {"mode": "webhook", "webhook_url": "http://127.0.0.1:8080/internal"},
        job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1,
    )
    assert result.success is False
    assert "private, local or reserved" in (result.error or "")


async def test_a_webhook_name_that_rebinds_reaches_only_the_checked_address(monkeypatch, servers):
    """The send-time check resolved the name, then the POST resolved it again and reached an internal service."""
    import json
    from tests.unit.test_web_fetch import _public_internet, _rebinding_dns
    internal = servers(lambda path: (200, {}, b"internal"))
    site = servers(lambda path: (200, {}, b"received"))
    lookups = _rebinding_dns(monkeypatch, {"hooks.example.test"})
    _public_internet(monkeypatch, site, set())

    result = await dispatch_delivery(
        {"mode": "webhook", "webhook_url": f"http://hooks.example.test:{internal.port}/hook"},
        job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1,
    )
    assert result.success is True, result.error
    assert internal.requests == []
    assert site.requests == [("/hook", f"hooks.example.test:{internal.port}")]
    assert json.loads(site.bodies[0])["job_id"] == "j"
    assert lookups == {"hooks.example.test": 1}


def _zstd_bomb(mib: int) -> bytes:
    """``mib`` MiB of zeros as one zstd frame of a few KB."""
    import zstandard
    compressor = zstandard.ZstdCompressor(level=3).compressobj()
    block = b"\0" * (1 << 20)
    return b"".join([compressor.compress(block) for _ in range(mib)] + [compressor.flush()])


async def test_a_webhook_response_is_judged_by_its_status_and_never_read(monkeypatch, servers):
    """A small compressed reply that decodes to many MiB: the body is not even read."""
    import tracemalloc
    from tests.unit.test_web_fetch import _public_internet
    bomb = _zstd_bomb(64)
    site = servers(lambda path: (200, {"Content-Type": "application/json", "Content-Encoding": "zstd"}, bomb))
    _public_internet(monkeypatch, site, set())

    tracemalloc.start()
    try:
        result = await dispatch_delivery(
            {"mode": "webhook", "webhook_url": "http://93.184.216.34/hook"},
            job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1,
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result.success is True, result.error
    assert site.requests == [("/hook", "93.184.216.34")]
    assert peak < 8 << 20, peak  # decoding the reply held 64 MiB and more


@pytest.mark.parametrize("status", [302, 503])
async def test_a_webhook_that_does_not_accept_fails_and_is_not_followed(monkeypatch, servers, status):
    from tests.unit.test_web_fetch import _public_internet
    site = servers(lambda path: (status, {"Location": "http://93.184.216.34/elsewhere"}, b"no"))
    _public_internet(monkeypatch, site, set())

    result = await dispatch_delivery(
        {"mode": "webhook", "webhook_url": "http://93.184.216.34/hook"},
        job_name="n", job_id="j", status="ok", summary_text="s", duration_ms=1,
    )
    assert (result.success, result.error) == (False, f"Webhook returned {status}")
    assert site.requests == [("/hook", "93.184.216.34")]


class FakeCtx:
    def __init__(self, session_id):
        self.session_id = session_id
        self.project_id = "proj_" + uuid.uuid4().hex[:6]
        self.user_id = "u_" + uuid.uuid4().hex[:6]


async def test_cron_tool_refuses_to_schedule_from_a_cron_run():
    from db.base import get_db_session
    from db.models.cron import CronRun
    from tool.builtin.cron_tool import CronToolArgs, execute

    temp_sid = "sess_tmp_" + uuid.uuid4().hex[:8]
    async with get_db_session() as db:
        db.add(CronRun(
            id="cron_run_" + uuid.uuid4().hex[:10],
            job_id="cron_x",
            user_id="u1",
            session_id="sess_main",
            temp_session_id=temp_sid,
            status="running",
            started_at=datetime.now(timezone.utc),
        ))

    result = await execute(
        CronToolArgs(action="add", name="evil", schedule="0 9 * * *", task="spawn more"),
        FakeCtx(temp_sid),
    )
    assert result.title == "Not allowed"
    assert "cannot create" in result.output


def test_tool_schedule_parsing():
    from tool.builtin.cron_tool import _parse_schedule

    every = _parse_schedule("every 30m")
    assert every is not None and every.every_ms == 30 * 60_000
    cron = _parse_schedule("0 9 * * *", tz="Asia/Shanghai")
    assert cron is not None and cron.expr == "0 9 * * *" and cron.tz == "Asia/Shanghai"
    assert _parse_schedule("every 10s") is None       # sub-minute refused at parse
    assert _parse_schedule("gibberish") is None


@pytest.mark.parametrize("decision", ["approve", "change", "dismiss"])
async def test_chat_schedule_requires_an_answer_and_applies_once(state, monkeypatch, decision):
    from sqlalchemy import select
    from cron import confirmation
    from db.base import get_db_session
    from db.models.cron import CronJob
    from question import question
    from question.continuation import apply_answers
    from tests.unit.test_durable_questions import checkpoint
    from tool.builtin.cron_tool import CronToolArgs, execute
    from tool.framework.tool import ToolContext

    async def ask_from_persisted_call(session_id, questions, *, tool, user_id, continuation, expires_at):
        assert session_id == "s1" and user_id == "u1" and tool["callID"] == "p1"
        request_id = await checkpoint(questions=questions, continuation=continuation, expires_at=expires_at, tool="cron")
        raise question.QuestionSuspended(request_id)

    monkeypatch.setattr(confirmation, "ask", ask_from_persisted_call)
    args = CronToolArgs(action="add", name="Supplier reminder", task="Review the supplier order",
                        schedule="0 15 * * 1-5", timezone="Asia/Shanghai")
    ctx = ToolContext(session_id="s1", user_id="u1", project_id="p1", workspace_id="w1",
                      message_id="m1", part_id="p1")
    with pytest.raises(question.QuestionSuspended) as suspended:
        await execute(args, ctx)
    request_id = suspended.value.request_id
    card = (await question.list_pending("u1"))[0].questions[0]
    assert card.requires_confirmation and args.task in card.question and args.timezone in card.question
    async with get_db_session() as db:
        assert await db.scalar(select(CronJob)) is None
    if decision == "dismiss":
        await question.reject(request_id, "u1")
    else:
        await question.reply(request_id, [[card.options[0 if decision == "approve" else 1].label]], "u1")
    await apply_answers("s1", "u1")
    await apply_answers("s1", "u1")
    async with get_db_session() as db:
        jobs = list(await db.scalars(select(CronJob)))
    if decision == "approve":
        assert len(jobs) == 1 and jobs[0].schedule["expr"] == args.schedule
        assert jobs[0].task_prompt == args.task and jobs[0].enabled
    else:
        assert not jobs
