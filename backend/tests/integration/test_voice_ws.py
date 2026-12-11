"""/ws/assistant/voice end to end with a scripted provider: handshake, refusals, a turn, hang-up."""
import asyncio
import json
import logging
import os
import secrets
import time
from contextlib import contextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from starlette.testclient import TestClient

from voice import phrases
from voice.models import AUDIO_MODEL, OMNI_MODEL
from tests.support.voice_fakes import ASK_MARKER, CHAT_MARKER, CUT_MARKER, DROP_MARKER, ScriptedProvider, wait_until

os.environ["JWT_SECRET"] = "test-voice-secret-32bytes-long!!"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["REDIS_URL"] = "redis://localhost:6379/0"

FRAME = b"\x00\x00" * 1600
_cache = None


@pytest.fixture(scope="module")
async def app(tmp_path_factory):
    global _cache
    from cache.memory_cache import MemoryCache
    from core.config import reload_config
    from db.base import Base, close_engine, init_engine
    _cache = MemoryCache()
    config = reload_config()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path_factory.mktemp('voice-db') / 'test.db'}")
    import db.models  # noqa: F401
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    from auth import setup_auth
    setup_auth(config, _cache)
    from main import create_app
    yield create_app()
    await close_engine()


@pytest.fixture
def providers(app, monkeypatch):
    """Voice switched on with a scripted provider; Inbox wakes are not dispatched."""
    from api import voice as voice_socket
    from core.config import VoiceConfig, get_config
    _cache._store.clear()
    # An old deployment must not override the product's Audio default for users.
    monkeypatch.setattr(get_config(), "voice", VoiceConfig(enabled=True, api_key="test-only", model=OMNI_MODEL, voice="Tina"))
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_: None)
    async def no_missed_handoff(*_):
        return False
    monkeypatch.setattr("voice.handoff.required", no_missed_handoff)
    made = []

    def factory(config, *, debug=False):
        made.append(ScriptedProvider(config, debug=debug, auto_reply=True, fail_open=getattr(factory, "fail", False)))
        return made[-1]
    monkeypatch.setattr(voice_socket, "provider_factory", factory)
    factory.made = made
    return factory


async def test_socket_checks_a_spoken_promise_without_a_handoff(http, providers, app, monkeypatch):
    from tests.support.voice_fakes import done, event, item, started, transcript
    checked = []
    async def missed(words, context):
        checked.append(words)
        return True
    monkeypatch.setattr("voice.handoff.required", missed)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        read_until(socket, lambda value: value["type"] == "phase" and value["value"] == "listening")
        heard_greeting()
        provider = providers.made[-1]
        provider.push(item("modify"), transcript("每种海鲜独立砂锅，结尾加全家福，现在提交修改", "modify"),
                      started("promise"), event("assistant_transcript", response_id="promise", text="我这就安排"), done("promise"))
        read_until(socket, lambda value: value["type"] == "turn" and value["state"] == "accepted")
        assert not any("尚未确认提交成功" in str(row) for row in provider.commands("create"))
        assert checked == ["每种海鲜独立砂锅，结尾加全家福，现在提交修改"]
        socket.send_json({"type": "stop"})
        assert "ended" in kinds(read_until(socket, lambda value: False))
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.voice import VoiceCall
    async with get_db_session() as db:
        call = await db.get(VoiceCall, ready["call_id"])
        items = list((await db.scalars(select(AgentInboxItem).where(
            AgentInboxItem.session_id == call.main_session_id))).all())
        assert len(items) == 1
        assert items[0].prompt == checked[0]
        assert items[0].origin_ref["voice_context"]["handover_source"] == "verified_missing_handoff"


@pytest.fixture
async def http(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def account(http, *, ensure=True):
    response = await http.post("/api/auth/register", json={"username": f"voice_{secrets.token_hex(4)}",
                                                           "password": "password123"})
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    if ensure:
        ensured = await http.post("/api/assistant/ensure", json={"model": "test/model"}, headers=headers)
        assert ensured.status_code == 200
    return headers


async def ticket(http, headers, audience="voice"):
    body = {"json": {"audience": audience}} if audience else {}
    response = await http.post("/api/auth/ticket", headers=headers, **body)
    assert response.status_code == 200, response.text
    return response.json()["ticket"]


def read_until(socket, predicate):
    """Messages up to and including the first JSON event matching ``predicate`` (or the close)."""
    seen = []
    while True:
        message = socket.receive()
        if message["type"] == "websocket.close":
            seen.append({"type": "<close>", "code": message["code"]})
            return seen
        seen.append(message["bytes"] if message.get("bytes") is not None else json.loads(message["text"]))
        if isinstance(seen[-1], dict) and predicate(seen[-1]):
            return seen


def heard_greeting():
    """The client has played the greeting (the scripted one is 0.1 s): the microphone counts again."""
    time.sleep(0.25)


def kinds(items):
    return [item["type"] if isinstance(item, dict) else "<audio>" for item in items]


@contextmanager
def logged(*names):
    """The log lines of these OpenBox loggers (they do not propagate to caplog)."""
    lines, handler = [], logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    loggers = [logging.getLogger(name) for name in names]
    disabled = [logger.disabled for logger in loggers]
    for logger in loggers:  # an Alembic migration test earlier in a run may have disabled them
        logger.addHandler(handler)
        logger.disabled = False
    try:
        yield lines
    finally:
        for logger, was in zip(loggers, disabled):
            logger.removeHandler(handler)
            logger.disabled = was


async def test_old_form_is_not_replayed_and_new_form_survives_a_watch_failure(
        http, providers, app, monkeypatch):
    from voice import cards
    from tests.unit.test_voice_cards import FORM
    scopes = []

    async def waiting(scope):
        scopes.append(scope)
        if len(scopes) == 1:
            raise TimeoutError("temporary database delay")
        return [], [FORM] if len(scopes) < 4 else [FORM, {**FORM, "id": "new-form", "version": "new-version"}]

    monkeypatch.setattr(cards, "waiting", waiting)
    monkeypatch.setattr("voice.updates.POLL_SECONDS", 0.05)
    monkeypatch.setattr("voice.updates.RETRY_SECONDS", 0.05)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        assert ready["type"] == "ready"
        seen = read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening"
                          and bool(providers.made[-1].commands("note")))
        notes = providers.made[-1].commands("note")
        assert len(notes) == 1 and FORM["questions"][0]["question"] in notes[0][1]
        assert "请填写片名" in notes[0][1] and "需要哪些字幕" in notes[0][1]
        assert "<audio>" in kinds(seen) and len(scopes) >= 2
        assert all(scope.call_id == ready["call_id"] and scope.user_id and scope.workspace_id
                   and scope.main_session_id for scope in scopes)
        socket.send_json({"type": "ping"})
        assert read_until(socket, lambda item: item["type"] == "heartbeat")[-1]["type"] == "heartbeat"
        socket.send_json({"type": "stop"})
        assert "ended" in kinds(read_until(socket, lambda item: False))


async def test_refusals_carry_the_contract_close_codes(http, providers, app, monkeypatch):
    client = TestClient(app)
    headers = await account(http)

    def close_code(url):
        with client.websocket_connect(url) as socket:
            return socket.receive()["code"]
    assert close_code(f"/ws/assistant/voice?ticket={await ticket(http, headers, audience=None)}") == 4001
    assert close_code("/ws/assistant/voice?ticket=never-issued") == 4001
    assert close_code(f"/ws/assistant/voice?ticket={await ticket(http, await account(http, ensure=False))}") == 4404
    from core.config import VoiceConfig, get_config
    monkeypatch.setattr(get_config(), "voice", VoiceConfig(enabled=False, api_key="test-only"))
    assert close_code(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") == 4503
    monkeypatch.setattr(get_config(), "voice", VoiceConfig(enabled=True, api_key=""))
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    assert close_code(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") == 4503
    assert not providers.made


async def test_slow_report_read_does_not_block_server_heartbeat(http, providers, app, monkeypatch):
    from api import voice as voice_socket
    from voice.reports import ReportWatcher
    from voice import updates
    async def slow_read(self):
        await asyncio.sleep(10)
        return []
    monkeypatch.setattr(ReportWatcher, "poll", slow_read)
    monkeypatch.setattr(voice_socket, "HEARTBEAT_SECONDS", .01)
    monkeypatch.setattr(updates, "READ_TIMEOUT_SECONDS", 2)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        assert socket.receive_json()["type"] == "ready"
        # No client ping: this is the independent server heartbeat. A blocked
        # polling/timer pump could not emit it until the slow read finished.
        seen = read_until(socket, lambda item: item["type"] == "heartbeat")
        assert seen[-1]["type"] == "heartbeat" and seen[-1]["elapsed_seconds"] < 2
        socket.send_json({"type": "stop"})
        assert "ended" in kinds(read_until(socket, lambda item: False))


async def test_a_call_greets_answers_ping_and_hangs_up_with_its_cost(http, providers, app):
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        assert ready["type"] == "ready" and ready["model"] == AUDIO_MODEL
        assert (ready["input_sample_rate"], ready["output_sample_rate"], ready["max_seconds"]) == (16000, 24000, None)
        assert ready["price_date"] == "2026-10-10"
        greeting = read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        assert kinds(greeting) == ["phase", "phrase", "<audio>", "cost", "phase"]
        assert greeting[0]["value"] == "greeting" and greeting[1] == {"type": "phrase", "key": "greeting"}
        from voice.phrases import greeting_instructions
        assert providers.made[0].response_purposes()[0][1] == greeting_instructions("zh", first_call=True)
        assert "你是用户的专属运营语音助理" in providers.made[0].instructions
        assert "现在是 " in providers.made[0].instructions
        socket.send_bytes(FRAME)
        socket.send_json({"type": "ping"})
        assert read_until(socket, lambda item: item["type"] == "heartbeat")[-1]["elapsed_seconds"] >= 0
        socket.send_json({"type": "stop"})
        ending = read_until(socket, lambda item: False)
    assert kinds(ending) == ["cost", "ended", "<close>"] and ending[-1]["code"] == 1000
    ended = ending[1]
    assert (ended["reason"], ended["pending_turns"]) == ("hangup", 0) and ended["cost"]["final"]
    assert providers.made[0].commands("audio") and providers.made[0].closed
    async with get_db_session() as db:
        row = await db.scalar(select(VoiceCall).where(VoiceCall.id == ready["call_id"]))
    assert (row.status, row.end_reason, row.client) == ("ended", "hangup", "web")
    assert row.usage["input_text"] == 1180 and row.estimated_yuan == ended["cost"]["total_yuan"]


async def test_a_turn_reaches_the_main_session_and_hang_up_reports_it_pending(http, providers, app):
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.voice import VoiceTurn
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        socket.send_bytes(ASK_MARKER + FRAME[len(ASK_MARKER):])
        accepted = read_until(socket, lambda item: item["type"] == "turn")[-1]
        assert accepted["state"] == "accepted" and accepted["inbox_id"]
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
    assert ended["pending_turns"] == 1
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, accepted["inbox_id"])
        turn = await db.scalar(select(VoiceTurn).where(VoiceTurn.id == accepted["turn_id"]))
    assert item.prompt == "帮我看看贪吃蛇进展" and item.origin_ref["entrypoint"] == "assistant_voice"
    assert (turn.outcome, turn.inbox_id) == ("late", item.id)
    assert turn.provider_call_id.startswith("call-")  # only the explicit native handover is persisted


async def test_native_chat_while_handover_waits_does_not_enqueue_a_second_main_turn(http, providers, app):
    from db.base import get_db_session
    from db.models.voice import VoiceTurn
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, await account(http))}") as socket:
        ready = socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        socket.send_bytes(ASK_MARKER + FRAME[4:])
        read_until(socket, lambda item: item["type"] == "turn" and item["state"] == "accepted")
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "working")
        socket.send_bytes(CHAT_MARKER + FRAME[4:])
        received = read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "speaking")
        assert "<audio>" in kinds(received) and "turn" not in kinds(received)
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")
    async with get_db_session() as db:
        turns = (await db.scalars(select(VoiceTurn).where(VoiceTurn.call_id == ready["call_id"]))).all()
    assert len(turns) == 1 and turns[0].transcript == "帮我看看贪吃蛇进展"


async def test_a_request_reaches_the_assistant_planned_with_the_users_words_and_the_call(http, providers, app,
                                                                                        monkeypatch):
    """The assistant never heard the call: the plan's brief arrives with what the user said around it."""
    from api import voice as voice_socket
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        socket.send_bytes(ASK_MARKER + FRAME[len(ASK_MARKER):])
        accepted = read_until(socket, lambda item: item["type"] == "turn")[-1]
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, accepted["inbox_id"])
    assert item.prompt == "帮我看看贪吃蛇进展"  # the user's own words; the planned brief is the request
    assert item.origin_ref["voice_context"]["heard"] == "帮我看看贪吃蛇进展"
    assert item.origin_ref["voice_context"]["call"][-1] == "用户：帮我看看贪吃蛇进展"


async def test_one_call_per_user_bad_frames_credits_and_provider_failure(http, providers, app, monkeypatch):
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as first:
        ready = first.receive_json()
        assert ready["type"] == "ready"
        with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as second:
            assert second.receive()["code"] == 4009
        first.send_bytes(b"\x00" * 3201)  # odd length
        ending = read_until(first, lambda item: False)
    assert [item for item in ending if isinstance(item, dict) and item["type"] == "error"] == [
        {"type": "error", "code": "bad_frame", "message": "音频数据不正确，通话已结束。"}]
    assert kinds(ending)[-3:] == ["cost", "ended", "<close>"] and ending[-1]["code"] == 4400
    providers.fail = True
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        failed = read_until(socket, lambda item: False)
    assert failed == [{"type": "error", "code": "provider_unavailable", "message": "没能接通，请稍后再试。"},
                      {"type": "<close>", "code": 1011}]
    async with get_db_session() as db:
        user_id = (await db.get(VoiceCall, ready["call_id"])).user_id
        statuses = (await db.scalars(select(VoiceCall.status).where(VoiceCall.user_id == user_id)
                                     .order_by(VoiceCall.started_at))).all()
        assert statuses == ["failed", "failed"]  # the bad frame, then the provider that never answered
    # Calls are paid in credits: none left (enforce billing) is refused before anything is dialled.
    monkeypatch.setenv("BILLING_MODE", "enforce")
    async with get_db_session() as db:
        workspace_id = (await db.get(VoiceCall, ready["call_id"])).workspace_id
    await set_balance(workspace_id, 0)
    made = len(providers.made)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        assert socket.receive()["code"] == 4029
    assert len(providers.made) == made


async def workspace_of(http, headers):
    return (await http.get("/api/auth/me", headers=headers)).json()["default_workspace_id"]


async def set_balance(workspace_id, credits):
    """The workspace's balance after this period's allowance, which admission would otherwise grant first."""
    from decimal import Decimal
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.base import get_db_session
    async with get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = Decimal(credits)


async def settle_turn(inbox_id, text):
    """The assistant's run takes the voice turn and answers it, as the agent loop would."""
    from agent import inbox
    from agent.driver import reserve_run
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from models.message import TextPart
    from session.session import create_assistant_message, save_part, update_message_info
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, inbox_id)
    lease = await reserve_run(item.session_id, item.user_id)
    try:
        batch = await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        fence = (item.session_id, lease.run_id, lease.generation)
        message = await create_assistant_message(item.session_id, batch.messages[0].id, model_id="test/model",
                                                 agent="assistant", user_id=item.user_id, run_fence=fence)
        await save_part(TextPart(session_id=item.session_id, message_id=message.id, text=text, channel="final"),
                        is_new=True, user_id=item.user_id, run_fence=fence)
        message.finish = "stop"
        await update_message_info(message, user_id=item.user_id, run_fence=fence)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=message.id, outcome="succeeded")
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("playback_ack", [False, True])
async def test_a_turn_is_acknowledged_at_once_and_its_result_told_once_from_a_note(http, providers, app,
                                                                               monkeypatch, playback_ack):
    from db.base import get_db_session
    from db.models.voice import VoiceTurn
    from voice import phrases
    saved = []
    monkeypatch.setattr("api.voice.summary.save_after_call", lambda *args: saved.append(args))
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        if playback_ack:
            socket.send_json({"type": "capabilities", "playback_ack": True})
        socket.send_bytes(ASK_MARKER + FRAME[len(ASK_MARKER):])
        accepted = read_until(socket, lambda item: item["type"] == "turn")[-1]
        provider = providers.made[0]
        assert accepted["state"] == "accepted"
        # Only the explicit native handover queues business work; ASR itself
        # stays in the realtime conversation.
        [(_, tool_id, output)] = provider.commands("output")
        assert tool_id == "call-2" and output["status"] == "accepted"
        assert output["operation_state"] == "received" and not output["execution_confirmed"]
        await settle_turn(accepted["inbox_id"], "[贪吃蛇](/app/s/x) 的收尾自检做完了，一切正常。")
        told = []
        for _ in range(5):
            seen = read_until(socket, lambda item: item["type"] == "playback.finished"
                or item["type"] == "turn" and item["state"] == "delivered")
            told.extend(seen)
            if seen[-1]["type"] != "playback.finished":
                break
            async with get_db_session() as db:
                turn = await db.get(VoiceTurn, accepted["turn_id"])
                assert turn.delivered_at is None  # generated PCM alone is not delivery
            socket.send_json({"type": "playback.completed", "response_id": seen[-1]["response_id"]})
        assert told[-1]["turn_id"] == accepted["turn_id"] and "<audio>" in kinds(told)
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
    assert ended["pending_turns"] == 0
    [(_, note)] = provider.commands("note")
    assert json.loads(note.removeprefix(phrases.NOTE_PREFIX["zh"]))["results"][0]["facts"] == "贪吃蛇的收尾自检做完了，一切正常。"
    deliveries = [text for _, text in provider.response_purposes() if text and text == phrases.delivery_instructions("", "zh")]
    assert deliveries == [phrases.delivery_instructions("贪吃蛇的收尾自检做完了，一切正常。", "zh")]
    assert len(provider.commands("output")) == 1  # one output per call; the result never reused it
    async with get_db_session() as db:
        turn = await db.get(VoiceTurn, accepted["turn_id"])
    assert (turn.outcome, turn.delivered_at is not None) == ("delivered", True)
    # After hang-up the call's own transcript is summarized for the next greeting (in the background).
    [(call_id, transcript, previous)] = saved
    assert call_id == turn.call_id and previous == ""
    assert "用户：帮我看看贪吃蛇进展" in transcript and "后台备注：（后台事件" in transcript


async def test_a_provider_session_dropped_mid_call_is_recovered_on_the_same_socket(http, providers, app):
    """2026-10-09: Audio closed sessions idle for 180 s and 13 of 62 calls ended as failed; the socket stays."""
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    client = TestClient(app)
    headers = await account(http)
    with logged("openbox.api.voice", "openbox.voice.bridge") as lines:
        with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
            ready = socket.receive_json()
            read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
            heard_greeting()
            socket.send_bytes(DROP_MARKER + FRAME[len(DROP_MARKER):])  # the provider closes the session (1007)
            assert wait_until(lambda: len(providers.made) == 2 and not providers.made[1].closed)
            socket.send_bytes(b"\x10\x00" * 1600)
            assert wait_until(lambda: any(command[2] == b"\x10\x00\x10\x00"
                                          for command in providers.made[1].commands("audio")))
            socket.send_json({"type": "ping"})
            seen = read_until(socket, lambda item: item["type"] == "heartbeat")
            assert not [item for item in seen if isinstance(item, dict) and item["type"] in ("phrase", "error")]
            socket.send_json({"type": "stop"})
            ending = read_until(socket, lambda item: False)
    assert kinds(ending) == ["cost", "ended", "<close>"] and ending[1]["reason"] == "hangup"
    assert ending[-1]["code"] == 1000 and providers.made[0].closed and providers.made[1].closed
    assert providers.made[1].instructions.startswith(providers.made[0].instructions[:40])  # same front desk
    assert any("provider stream ended code=1007" in line and "last_error=response_idle_timeout" in line
               for line in lines)
    assert any("provider session recovered attempts=1 recoveries=1 cut_off=False" in line for line in lines)
    assert any(f"voice call={ready['call_id']}" in line and "end=hangup" in line and "recoveries=1" in line
               for line in lines)
    async with get_db_session() as db:
        row = await db.get(VoiceCall, ready["call_id"])
    assert (row.status, row.end_reason) == ("ended", "hangup")


async def test_a_user_cut_off_by_a_dropped_session_is_asked_to_say_it_again(http, providers, app):
    from voice import phrases
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        socket.send_bytes(CUT_MARKER + FRAME[len(CUT_MARKER):])  # the session drops while the user speaks
        seen = read_until(socket, lambda item: item["type"] == "phrase")
        assert seen[-1] == {"type": "phrase", "key": "reconnected"}
        assert "<audio>" in kinds(read_until(socket, lambda item: item["type"] == "phase"
                                             and item["value"] == "listening"))
        assert providers.made[1].response_purposes() == [
            ("create", phrases.phrase_instructions("reconnected", "zh"))]
        socket.send_json({"type": "stop"})
        assert read_until(socket, lambda item: item["type"] == "ended")[-1]["reason"] == "hangup"


async def test_a_session_that_cannot_be_reopened_ends_the_call_as_before(http, providers, app, monkeypatch):
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    monkeypatch.setattr("voice.bridge.RECOVERY_PAUSE_SECONDS", 0.01)
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        providers.fail = True  # every fresh session fails to open
        socket.send_bytes(DROP_MARKER + FRAME[len(DROP_MARKER):])
        ending = read_until(socket, lambda item: False)
    assert [item for item in ending if isinstance(item, dict) and item["type"] == "error"] == [
        {"type": "error", "code": "provider_error", "message": "通话中断了，请稍后再试。"}]
    assert kinds(ending)[-3:] == ["cost", "ended", "<close>"] and ending[-2]["reason"] == "error"
    assert ending[-1]["code"] == 1011 and len(providers.made) == 3  # the call's session, then two attempts
    async with get_db_session() as db:
        row = await db.get(VoiceCall, ready["call_id"])
    assert (row.status, row.end_reason) == ("failed", "error")


async def test_a_user_picks_a_voice_and_the_next_call_speaks_with_it(http, providers, app):
    """Settings → 语音通话: only listed voices are accepted; a call uses the saved one."""
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    headers = await account(http)
    listed = (await http.get("/api/assistant/voice/voices", headers=headers)).json()
    ids = [voice["id"] for voice in listed["voices"]]
    assert listed["model"] == listed["default_model"] == AUDIO_MODEL
    assert listed["default"] == listed["selected"] == "longanqian_v3.1" and "longanhuan_v3.1" in ids
    assert all(voice["lang"] in ("zh", "en") and voice["gender"] in ("female", "male") for voice in listed["voices"])
    for refused in ("Cherry", "serena", "<script>"):
        assert (await http.put("/api/assistant/voice/voice", json={"voice": refused}, headers=headers)).status_code == 422
    chosen = await http.put("/api/assistant/voice/voice", json={"voice": "longanhuan_v3.1"}, headers=headers)
    assert chosen.json()["selected"] == "longanhuan_v3.1"
    assert (await http.get("/api/assistant/voice/voices", headers=headers)).json()["selected"] == "longanhuan_v3.1"
    prefs = (await http.get("/api/auth/me/preferences", headers=headers)).json()
    assert prefs["extra"]["assistant_voice"] == "longanhuan_v3.1"
    client = TestClient(app)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: False)
    assert providers.made[-1].config.voice == "longanhuan_v3.1"
    async with get_db_session() as db:
        assert (await db.get(VoiceCall, call_id)).voice == "longanhuan_v3.1"
    # Another account keeps the default.
    other = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, other)}") as socket:
        socket.receive_json()
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: False)
    assert providers.made[-1].config.voice == "longanqian_v3.1"


async def test_appearance_defaults_reach_the_next_call_and_manual_choices_win(http, providers, app):
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    headers = await account(http)
    appearance_endpoint, voice_endpoint = "/api/assistant/appearance", "/api/assistant/voice/voices"
    male = await http.put(appearance_endpoint, json={"preset": "ip-11"}, headers=headers)
    assert male.status_code == 200
    assert (await http.get(voice_endpoint, headers=headers)).json()["selected"] == "longanlufeng"
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        assert providers.made[-1].config.voice == "longanlufeng"
        assert providers.made[-1].config.model == AUDIO_MODEL
        assert (await http.put(appearance_endpoint, json={"preset": "ip-10"}, headers=headers)).status_code == 200
        assert (await http.get(voice_endpoint, headers=headers)).json()["selected"] == "longanqian_v3.1"
        assert providers.made[-1].config.voice == "longanlufeng"  # no mid-call voice change
        socket.send_json({"type": "stop"})
        read_until(socket, lambda _: False)
    async with get_db_session() as db:
        assert (await db.get(VoiceCall, ready["call_id"])).voice == "longanlufeng"
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        assert providers.made[-1].config.voice == "longanqian_v3.1"
        socket.send_json({"type": "stop"})
        read_until(socket, lambda _: False)
    chosen = await http.put("/api/assistant/voice/voice", json={"voice": "longanqian_v3.1"}, headers=headers)
    assert chosen.json()["voice_source"] == "user"
    assert (await http.put(appearance_endpoint, json={"preset": "ip-04"}, headers=headers)).status_code == 200
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        assert providers.made[-1].config.voice == "longanqian_v3.1"
        socket.send_json({"type": "stop"})
        read_until(socket, lambda _: False)


async def test_previews_are_served_for_listed_voices_only(http, providers):
    sample = await http.get("/api/assistant/voice/samples/Liora Mira")
    assert sample.status_code == 200 and sample.headers["content-type"] == "audio/mp4" and len(sample.content) > 5000
    assert (await http.get("/api/assistant/voice/samples/Cherry")).status_code == 404
    assert (await http.get("/api/assistant/voice/samples/..%2Fconfig.py")).status_code == 404


async def test_audio_model_switch_keeps_catalogue_preferences_and_call_in_sync(http, providers, app, monkeypatch):
    from core.config import get_config
    from voice.models import AUDIO_MODEL
    headers = await account(http)
    # Existing preferences, written before this rollout, start on Audio too.
    assert (await http.put("/api/auth/me/preferences", json={"extra": {
        "assistant_voice_model": OMNI_MODEL, "assistant_voice": "Tina"}}, headers=headers)).status_code == 200
    monkeypatch.setattr(get_config().voice, "model", AUDIO_MODEL)
    listed = (await http.get("/api/assistant/voice/voices", headers=headers)).json()
    assert listed["default"] == listed["selected"] == "longanqian_v3.1"
    assert len(listed["voices"]) == 13 and "Tina" not in {row["id"] for row in listed["voices"]}
    # Reading the new catalogue must not overwrite the previous choice.
    prefs = (await http.get("/api/auth/me/preferences", headers=headers)).json()
    assert prefs["extra"]["assistant_voice"] == "Tina"
    assert (await http.put("/api/assistant/voice/voice", json={"voice": "Tina"}, headers=headers)).status_code == 422
    assert (await http.put("/api/assistant/voice/voice", json={"voice": "longanhuan_v3.1"}, headers=headers)).status_code == 200
    sample = await http.get("/api/assistant/voice/samples/longanhuan_v3.1")
    assert sample.status_code == 200 and len(sample.content) > 3000
    assert (await http.get("/api/assistant/voice/samples/Tina", params={"model": AUDIO_MODEL})).status_code == 404
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        assert ready["model"] == AUDIO_MODEL
        socket.send_json({"type": "stop"})
        seen = read_until(socket, lambda item: False)
    assert providers.made[-1].config.voice == "longanhuan_v3.1"
    costs = [item for item in seen if isinstance(item, dict) and item.get("type") == "cost"]
    assert costs and costs[-1]["price_date"] == "2026-10-10"


async def test_configured_audio_clone_id_reaches_the_provider_and_call_record(http, providers, app, monkeypatch):
    from core.config import get_config
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    from voice.models import AUDIO_MODEL
    clone = AUDIO_MODEL + "-openbox-20261010-0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(get_config().voice, "model", AUDIO_MODEL)
    monkeypatch.setattr(get_config().voice, "voice", clone)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        async with get_db_session() as db:
            active = await db.get(VoiceCall, ready["call_id"])
            assert active.voice == clone and active.price_date == "2026-10-10"
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: False)
    assert providers.made[-1].config.voice == clone
    async with get_db_session() as db:
        assert (await db.get(VoiceCall, ready["call_id"])).voice == clone



async def test_opening_does_not_silence_the_users_first_audio(http, providers, app):
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        provider = providers.made[-1]
        # The opening streams after ready; its playback never gates microphone input.
        assert ready["type"] == "ready"
        greeting = read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        assert kinds(greeting) == ["phase", "phrase", "<audio>", "cost", "phase"]
        socket.send_bytes(b"\x10\x00" * 1600)
        socket.send_bytes(b"\x10\x00" * 1600)
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: False)
    first, second = [command for command in provider.commands("audio")][:2]
    assert first[2] == second[2] == b"\x10\x00\x10\x00"



async def test_a_call_past_the_old_duration_caps_keeps_its_socket_until_hangup(http, providers, app, monkeypatch):
    from types import SimpleNamespace
    from api import voice as voice_socket

    offset = 0.0
    monkeypatch.setattr(voice_socket, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset))
    # This test advances only the call clock, not the client's audio producer.
    monkeypatch.setattr(voice_socket, "CLIENT_SILENCE_SECONDS", 24 * 3600)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        assert socket.receive_json()["max_seconds"] is None
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        offset = 3 * 3600
        socket.send_bytes(FRAME)
        # Wait for the server timer, not a client ping: the old cap ran before this heartbeat.
        heard = read_until(socket, lambda item: item["type"] == "heartbeat")
        assert heard[-1]["type"] == "heartbeat" and heard[-1]["elapsed_seconds"] >= 3 * 3600
        assert "limit" not in kinds(heard) and "ended" not in kinds(heard)
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
        assert ended["reason"] == "hangup" and ended["duration_seconds"] >= 3 * 3600


async def test_a_call_ends_with_a_goodbye_when_its_credits_are_spent_and_is_billed(http, providers, app,
                                                                                 monkeypatch):
    """No time quota: the call may spend the balance down to what its last words cost, then says goodbye and ends
    as ``quota``, paid from the balance (review 8 V3: a call admitted on 0.0003 credits ended at -8.76)."""
    from decimal import Decimal
    from sqlalchemy import select
    from billing.denomination import video_ratio
    from db.base import get_db_session
    from db.models.billing import CreditBalance, UsageEvent
    from voice.meter import CallMeter, call_prices

    monkeypatch.setenv("BILLING_MODE", "enforce")
    client = TestClient(app)
    headers = await account(http)
    workspace_id = await workspace_of(http, headers)
    # Less than the greeting and the goodbye cost: refused before anything is dialled.
    await set_balance(workspace_id, "0.0003")
    made = len(providers.made)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        assert socket.receive()["code"] == 4029
    assert len(providers.made) == made
    # Just enough for them: after the greeting only the tail is left, so the call says goodbye at once.
    tail = CallMeter(call_prices(AUDIO_MODEL).rates).tail_yuan() * video_ratio()
    await set_balance(workspace_id, tail)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        heard = read_until(socket, lambda item: item["type"] == "ended")
    assert ready["model"] == AUDIO_MODEL
    limit = next(item for item in heard if isinstance(item, dict) and item["type"] == "limit")
    assert limit["reason"] == "credits"
    assert heard[-1]["reason"] == "quota"
    goodbye = providers.made[-1].response_purposes()[-1][1]
    assert "积分用完了" in goodbye
    async with get_db_session() as db:
        [event] = (await db.scalars(select(UsageEvent).where(
            UsageEvent.idempotency_key == f"voice:{ready['call_id']}"))).all()
        balance = (await db.get(CreditBalance, (workspace_id, "video"))).balance
    assert (event.kind, event.status, event.session_title) == ("voice_call", "charged", "语音通话")
    # Credits are stored in the event's own denomination (credits_per_cny per yuan).
    assert event.credits == Decimal(heard[-1]["cost"]["total_yuan"]) * event.credits_per_cny > 0
    assert balance == tail - event.credits >= 0  # the greeting and the goodbye fit in what was there


async def test_a_live_call_holds_its_credits_against_every_other_paid_admission(http, providers, app, monkeypatch):
    """Review 7 V1: a live call's spend was invisible to other admissions, so the balance went negative."""
    from decimal import Decimal
    from billing import media
    from billing.denomination import video_ratio
    from db.base import get_db_session
    from db.models.billing import CreditBalance, ImageChargeReservation, UsageEvent
    from db.models.voice import VoiceCall
    from voice.meter import CallMeter, call_prices

    monkeypatch.setenv("BILLING_MODE", "enforce")
    headers = await account(http)
    workspace_id = await workspace_of(http, headers)
    # Its greeting and goodbye, and a window of talk.
    window = (CallMeter(call_prices(AUDIO_MODEL).rates).tail_yuan() + media.VOICE_HOLD_YUAN) * video_ratio()
    await set_balance(workspace_id, window + 100)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        async with get_db_session() as db:
            main_id = (await db.get(VoiceCall, call_id)).main_session_id
            assert await media.workspace_in_flight(db, workspace_id) == window
        # Only what the call leaves is there for a video shot of the same workspace.
        with pytest.raises(media.InsufficientMediaCredits):
            async with media.hold_for_submit(main_id, credits=Decimal(101), step="视频生成"):
                pass
        async with media.hold_for_submit(main_id, credits=Decimal(99), step="视频生成"):
            pass
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
    async with get_db_session() as db:
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{call_id}"))
        assert event.status == "charged" and event.credits == Decimal(ended["cost"]["total_yuan"]) * video_ratio()
        assert await db.get(ImageChargeReservation, media.voice_hold_key(call_id)) is None
        assert await media.workspace_in_flight(db, workspace_id) == 0
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == window + 100 - event.credits


async def test_a_hang_up_whose_bill_fails_is_billed_once_by_the_stale_call_sweep(http, providers, app, monkeypatch):
    """Review 8 V4: hang-up ended the call, then billed it apart; a failed bill was only logged, never retried."""
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import update
    from billing import media
    from billing.denomination import video_ratio
    from db.base import get_db_session
    from db.models.billing import CreditBalance, ImageChargeReservation, UsageEvent
    from db.models.voice import VoiceCall
    from kernel_plugins import production_extensions
    from voice import calls

    monkeypatch.setenv("BILLING_MODE", "enforce")
    original, failed = media.settle_locked, []

    async def fails_once(*args, **kwargs):
        if not failed:
            failed.append(kwargs["key"])
            raise ConnectionError("the database went away")
        return await original(*args, **kwargs)
    monkeypatch.setattr(media, "settle_locked", fails_once)
    headers = await account(http)
    workspace_id = await workspace_of(http, headers)
    await set_balance(workspace_id, 100)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
    assert failed == [f"voice:{call_id}"] and Decimal(ended["cost"]["total_yuan"]) > 0
    # Nothing of the hang-up committed: the call is still active with its final usage and its reservation.
    async with get_db_session() as db:
        row = await db.get(VoiceCall, call_id)
        assert (row.status, row.estimated_yuan) == ("active", ended["cost"]["total_yuan"])
        assert await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{call_id}")) is None
        assert await db.get(ImageChargeReservation, media.voice_hold_key(call_id)) is not None
        await db.execute(update(VoiceCall).where(VoiceCall.id == call_id).values(
            started_at=datetime.now(timezone.utc) - timedelta(seconds=calls.STALE_SECONDS + row.duration_seconds + 5)))

    [sweep] = [hook for hook in production_extensions().recovery_hooks if hook.name == "billing.voice_calls"]
    assert await sweep.recover() == 1
    assert await sweep.recover() == 0
    async with get_db_session() as db:
        [event] = (await db.scalars(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{call_id}"))).all()
        assert event.status == "charged" and event.credits == Decimal(ended["cost"]["total_yuan"]) * video_ratio()
        assert (await db.get(VoiceCall, call_id)).status == "failed"
        assert await db.get(ImageChargeReservation, media.voice_hold_key(call_id)) is None
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == 100 - event.credits


async def test_a_call_that_fails_to_connect_never_keeps_its_reservation_once_ended(http, providers, app,
                                                                                   monkeypatch):
    """Review 9 V2: a failed setup ended the call, then dropped its reservation apart; when the drop failed, a failed
    call held about 356 credits for 24 h, and the stale-call sweep only reads active calls."""
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import update
    from billing import media
    from db.base import get_db_session
    from db.models.billing import CreditBalance, ImageChargeReservation, UsageEvent
    from db.models.voice import VoiceCall
    from kernel_plugins import production_extensions
    from voice import calls

    monkeypatch.setenv("BILLING_MODE", "enforce")
    original, failed = media._drop_hold, []

    async def fails_once(db, key):
        if not failed:
            failed.append(key)
            raise ConnectionError("the database went away")
        return await original(db, key)
    monkeypatch.setattr(media, "_drop_hold", fails_once)
    headers = await account(http)
    workspace_id = await workspace_of(http, headers)
    await set_balance(workspace_id, 100)
    providers.fail = True
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        told = read_until(socket, lambda item: False)
    assert told == [{"type": "error", "code": "provider_unavailable", "message": "没能接通，请稍后再试。"},
                    {"type": "<close>", "code": 1011}]
    [key] = failed
    call_id = key.removeprefix(media.voice_hold_key(""))
    # Nothing of the ending committed: the call is still active with its reservation, for the sweep.
    async with get_db_session() as db:
        row = await db.get(VoiceCall, call_id)
        assert row.status == "active" and await db.get(ImageChargeReservation, key) is not None
        await db.execute(update(VoiceCall).where(VoiceCall.id == call_id).values(
            started_at=datetime.now(timezone.utc) - timedelta(seconds=calls.STALE_SECONDS + 5)))
    [sweep] = [hook for hook in production_extensions().recovery_hooks if hook.name == "billing.voice_calls"]
    assert await sweep.recover() == 1
    async with get_db_session() as db:
        assert (await db.get(VoiceCall, call_id)).status == "failed"
        assert await db.get(ImageChargeReservation, key) is None
        assert await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{call_id}")) is None
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == Decimal(100)


async def test_a_hang_up_after_the_stale_call_sweep_keeps_the_sweeps_bill(http, providers, app, monkeypatch):
    """Review 9 V3: hang-up ended the call by id alone. After the sweep had closed it as failed and billed its last
    progress under ``voice:<call id>``, hang-up rewrote it as ended with its final usage, while the bill, finding
    that key, charged nothing more: the call's row and its charge disagreed."""
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from sqlalchemy import update
    from billing import media
    from billing.denomination import video_ratio
    from db.base import get_db_session
    from db.models.billing import CreditBalance, ImageChargeReservation, UsageEvent
    from db.models.voice import VoiceCall
    from kernel_plugins import production_extensions
    from voice import calls

    monkeypatch.setenv("BILLING_MODE", "enforce")
    headers = await account(http)
    workspace_id = await workspace_of(http, headers)
    await set_balance(workspace_id, 100)
    [sweep] = [hook for hook in production_extensions().recovery_hooks if hook.name == "billing.voice_calls"]
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        greeting = read_until(socket, lambda item: item["type"] == "cost")[-1]
        # The call's progress writes stalled after the greeting, long enough for the sweep to take it for dead.
        await calls.record_progress(call_id, duration_seconds=1, snapshot=greeting)
        async with get_db_session() as db:
            hold = await db.get(ImageChargeReservation, media.voice_hold_key(call_id))
            held = {column.name: getattr(hold, column.name) for column in ImageChargeReservation.__table__.columns}
            await db.execute(update(VoiceCall).where(VoiceCall.id == call_id).values(
                started_at=datetime.now(timezone.utc) - timedelta(seconds=calls.STALE_SECONDS + 6)))
        assert await sweep.recover() == 1
        async with get_db_session() as db:
            assert await db.get(ImageChargeReservation, media.voice_hold_key(call_id)) is None
            db.add(ImageChargeReservation(**held))  # the live call's next top-up writes its reservation again
        socket.send_json({"type": "stop"})
        ended = read_until(socket, lambda item: item["type"] == "ended")[-1]
    async with get_db_session() as db:
        row = await db.get(VoiceCall, call_id)
        [event] = (await db.scalars(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{call_id}"))).all()
        assert (row.status, row.end_reason, row.estimated_yuan) == ("failed", "error", greeting["total_yuan"])
        assert event.credits == Decimal(greeting["total_yuan"]) * video_ratio()
        assert await db.get(ImageChargeReservation, media.voice_hold_key(call_id)) is None
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == 100 - event.credits
    assert ended["reason"] == "hangup"


async def test_a_live_call_writes_what_it_has_used_for_the_stale_call_sweep(http, providers, app, monkeypatch):
    """Review 7 V2: a crashed worker's call is billed from the progress it wrote while it ran."""
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    from voice import calls

    monkeypatch.setattr(calls, "PROGRESS_SECONDS", 1)
    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        greeting = read_until(socket, lambda item: item["type"] == "cost")[-1]
        socket.send_bytes(FRAME)
        for _ in range(50):  # the call's timer writes it within PROGRESS_SECONDS
            if await _progress_written(call_id):
                break
            await asyncio.sleep(0.1)
        async with get_db_session() as db:
            row = await db.get(VoiceCall, call_id)
        assert row.status == "active" and row.ended_at is None
        assert row.estimated_yuan == greeting["total_yuan"] and row.usage["input_text"] == greeting["tokens"]["input_text"]
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")


async def _progress_written(call_id):
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    async with get_db_session() as db:
        return (await db.get(VoiceCall, call_id)).estimated_yuan != "0"


async def test_an_idle_call_does_not_poll_the_database_between_fallback_scans(http, providers, app):
    """Review 7 V3: every watcher scanned every 2 s, about 9.7 statements a second for a call nobody spoke on.

    Hints wake the reads a call needs; the fallback scan runs every
    ``updates.POLL_SECONDS`` (15 s, about 20 statements). Measured over 45 s
    idle: 1.5 statements a second, the socket's access re-check and the
    call's progress write included.
    """
    from sqlalchemy import event
    from db.base import get_engine

    statements = []

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(" ".join(statement.split()[:4]))

    headers = await account(http)
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        time.sleep(2)  # the first read of every watcher
        event.listen(get_engine().sync_engine, "before_cursor_execute", count)
        try:
            for _ in range(10):  # 5 s of silence from the microphone
                socket.send_bytes(FRAME)
                time.sleep(0.5)
        finally:
            event.remove(get_engine().sync_engine, "before_cursor_execute", count)
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")
    assert len(statements) <= 5, statements  # was about 48


async def test_a_task_report_finished_during_the_call_is_told_unasked(http, providers, app, monkeypatch):
    """Measured on QA: a handed-over task's result reached the conversation but never the call."""
    from agent import inbox
    from agent.driver import reserve_run
    from assistant.commands import accept_task_command
    from db.base import get_db_session
    from db.models.assistant import TaskResult
    from db.models.session import Session
    from db.models.voice import VoiceCall
    from models.message import TextPart
    from session.session import create_assistant_message, save_part, update_message_info
    client = TestClient(app)
    headers = await account(http)
    with client.websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        call_id = socket.receive_json()["call_id"]
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        async with get_db_session() as db:
            main = await db.get(Session, (await db.get(VoiceCall, call_id)).main_session_id)
        # A task handed over earlier finishes now; its result is reported in the main session.
        task = await accept_task_command(user_id=main.user_id, workspace_id=main.workspace_id, main_id=main.id,
                                         project_id=main.project_id, idempotency_key="publish-1",
                                         prompt="打开抖音创作者中心", title="制作iPhone 18口播视频")
        lease = await reserve_run(task["execution_session_id"], main.user_id)
        batch = await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        fence = (lease.session_id, lease.run_id, lease.generation)
        message = await create_assistant_message(lease.session_id, batch.messages[0].id, model_id="test/model",
                                                 agent="build", user_id=main.user_id, run_fence=fence)
        await save_part(TextPart(session_id=lease.session_id, message_id=message.id, text="云桌面自动化未就绪。"),
                        user_id=main.user_id, is_new=True, run_fence=fence)
        message.finish = "stop"
        await update_message_info(message, user_id=main.user_id, run_fence=fence)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=message.id, outcome="succeeded")
        await lease.release(session_status="idle")
        async with get_db_session() as db:
            result = (await db.scalars(select(TaskResult).where(TaskResult.task_id == task["task_id"]))).one()
        # The assistant's report turn (assistant/results.py) writes what the conversation shows.
        await settle_turn(result.assistant_inbox_id, "尝试打开抖音创作者中心受阻，因为云桌面自动化未就绪。")
        told = read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening"
                          and not item["working"])
        notes = [text for _, text in providers.made[-1].commands("note")]
        assert len(notes) == 1
        result = json.loads(notes[0].removeprefix(phrases.NOTE_PREFIX["zh"]))["results"][0]
        assert result["task"] == "制作iPhone 18口播视频"
        assert result["facts"] == "尝试打开抖音创作者中心受阻，因为云桌面自动化未就绪。"
        assert "<audio>" in kinds(told)  # said, unasked
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")


@pytest.mark.parametrize("entry", ["switch", "tool"])
async def test_a_room_reply_that_settles_right_after_entering_is_told(http, providers, app, entry):
    """Review 8 V2: the room's first look takes every settled reply as already there, and nothing made that look
    on entering; with the 15 s fallback scan, the first look came after a reply settling a moment later."""
    from tests.support.voice_fakes import done, started, tool_call
    reply = "第二镜已经换成夜景，成片两分钟后出。"
    headers = await account(http)
    # The helper is at work on it before the call; the call enters its room by the task card's switch or by voice.
    task, lease, batch = await _room_at_work(http, headers, f"room-{entry}")
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        provider = providers.made[-1]
        if entry == "switch":
            socket.send_json({"type": "room", "task_id": task["task_id"]})
        else:
            for attempt in range(3):
                # The first reply after the call read the task is superseded and asked again; the model calls again.
                call = f"enter-room-{attempt}"
                provider.push(started(call), tool_call(call, name="room_enter", response_id=call,
                                                       arguments=json.dumps({"task_id": task["task_id"]})), done(call))
                assert wait_until(lambda: any(output[1] == call for output in provider.commands("output")))
                if next(output[2] for output in provider.commands("output") if output[1] == call)["status"] == "ok":
                    break
                time.sleep(0.5)
        entered = read_until(socket, lambda item: item["type"] == "focus" and item["bound"])
        assert entered[-1]["type"] == "focus", provider.commands("output")
        time.sleep(0.5)
        await _room_reply_lands(lease, batch, reply)  # a moment later
        # Told as the room's own reply (a note, then a reply). The settled task also reaches the call's shared
        # context, but that only goes into the instructions and is not read out.
        told = wait_until(lambda: any(reply in text for _, text in provider.commands("note")), timeout=20)
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")
    assert told, provider.commands("note")


async def test_a_room_reply_still_in_progress_at_later_looks_is_told_once_it_settles(http, providers, app,
                                                                                       monkeypatch):
    """Review 9 V1: every look but the first took a reply still being worked on as heard, so one settling after the
    15 s fallback scan (or any hint) was never told. A real helper takes minutes, so it nearly always did."""
    import voice.updates as updates_module
    from voice.room import RoomWatcher
    monkeypatch.setattr(updates_module, "POLL_SECONDS", 0.2)  # the fallback scan, 15 s in production
    looks = []
    poll = RoomWatcher.poll

    async def counted(self):
        if self.room():
            looks.append(time.monotonic())
        return await poll(self)
    monkeypatch.setattr(RoomWatcher, "poll", counted)
    reply = "第二镜已经换成夜景，成片两分钟后出。"
    headers = await account(http)
    task, lease, batch = await _room_at_work(http, headers, "room-later-looks")
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        socket.receive_json()
        read_until(socket, lambda item: item["type"] == "phase" and item["value"] == "listening")
        heard_greeting()
        provider = providers.made[-1]
        socket.send_json({"type": "room", "task_id": task["task_id"]})
        read_until(socket, lambda item: item["type"] == "focus" and item["bound"])
        # The look made on entering and at least two fallback scans while the helper still works.
        assert wait_until(lambda: len(looks) >= 4)
        await _room_reply_lands(lease, batch, reply)
        told = wait_until(lambda: any(reply in text for _, text in provider.commands("note")), timeout=10)
        socket.send_json({"type": "stop"})
        read_until(socket, lambda item: item["type"] == "ended")
    assert told, provider.commands("note")


async def _room_at_work(http, headers, key):
    """A task whose helper has claimed its input and is at work on it: (task receipt, run lease, claimed batch)."""
    from agent import inbox
    from agent.driver import reserve_run
    from assistant.commands import accept_task_command
    from db.base import get_db_session
    from db.models.session import Session
    workspace_id = await workspace_of(http, headers)
    async with get_db_session() as db:
        main = await db.scalar(select(Session).where(Session.workspace_id == workspace_id,
                                                     Session.kind == "assistant"))
    task = await accept_task_command(user_id=main.user_id, workspace_id=main.workspace_id, main_id=main.id,
                                     project_id=main.project_id, idempotency_key=key,
                                     prompt="第二镜换成夜景", title="艾薇兰调研")
    lease = await reserve_run(task["execution_session_id"], main.user_id)
    return task, lease, await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)


async def _room_reply_lands(lease, batch, reply):
    """The helper's run ends with ``reply`` and settles the input it claimed."""
    from agent import inbox
    from models.message import TextPart
    from session.session import create_assistant_message, save_part, update_message_info
    fence = (lease.session_id, lease.run_id, lease.generation)
    message = await create_assistant_message(lease.session_id, batch.messages[0].id, model_id="test/model",
                                             agent="build", user_id=lease.user_id, run_fence=fence)
    await save_part(TextPart(session_id=lease.session_id, message_id=message.id, text=reply),
                    user_id=lease.user_id, is_new=True, run_fence=fence)
    message.finish = "stop"
    await update_message_info(message, user_id=lease.user_id, run_fence=fence)
    await inbox.settle_claimed_inbox_items(lease, result_message_id=message.id, outcome="succeeded")
    await lease.release(session_status="idle")


async def test_user_switches_models_restores_voices_and_keeps_a_live_call_unchanged(http, providers, app, monkeypatch):
    from core.config import VoiceConfig, get_config
    from db.base import get_db_session
    from db.models.voice import VoiceCall
    from voice.models import AUDIO_MODEL, OMNI_MODEL
    monkeypatch.setattr(get_config(), "voice", VoiceConfig(enabled=True, api_key="test-only"))
    headers = await account(http)
    other = await account(http)
    endpoint = "/api/assistant/voice/voice"
    # An existing Omni voice is recovered after upgrading the deployment default.
    await http.put("/api/auth/me/preferences", json={"extra": {
        "assistant_voice_model": OMNI_MODEL, "assistant_voice": "Serena", "locale": "zh-CN"}}, headers=headers)
    default = (await http.get("/api/assistant/voice/voices", headers=headers)).json()
    assert default["model"] == AUDIO_MODEL and default["selected"] == "longanqian_v3.1"
    audio = (await http.put(endpoint, json={"model": AUDIO_MODEL, "voice": "longanhuan_v3.1"}, headers=headers)).json()
    assert audio["model"] == AUDIO_MODEL and audio["selected"] == "longanhuan_v3.1"
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        ready = socket.receive_json()
        assert ready["model"] == AUDIO_MODEL
        standard = (await http.put(endpoint, json={"model": OMNI_MODEL}, headers=headers)).json()
        assert standard["selected"] == "Serena" and standard["model"] == OMNI_MODEL
        assert "longanhuan_v3.1" not in {v["id"] for v in standard["voices"]}
        assert providers.made[-1].config.model == AUDIO_MODEL  # this call stays on Audio
        socket.send_json({"type": "stop"})
        read_until(socket, lambda _: False)
    async with get_db_session() as db:
        call = await db.get(VoiceCall, ready["call_id"])
        assert (call.model, call.voice, call.price_date) == (AUDIO_MODEL, "longanhuan_v3.1", "2026-10-10")
    with TestClient(app).websocket_connect(f"/ws/assistant/voice?ticket={await ticket(http, headers)}") as socket:
        assert socket.receive_json()["model"] == OMNI_MODEL
        assert providers.made[-1].config.voice == "Serena"
        socket.send_json({"type": "stop"})
        read_until(socket, lambda _: False)
    restored = (await http.put(endpoint, json={"model": AUDIO_MODEL}, headers=headers)).json()
    assert restored["selected"] == "longanhuan_v3.1"
    prefs = (await http.get("/api/auth/me/preferences", headers=headers)).json()["extra"]
    assert prefs["locale"] == "zh-CN" and prefs["assistant_voice_omni"] == "Serena"
    other_state = (await http.get("/api/assistant/voice/voices", headers=other)).json()
    assert other_state["model"] == AUDIO_MODEL and other_state["selected"] == "longanqian_v3.1"
    # A rejected pair is atomic: it changes neither the model nor saved voices.
    for body in ({"model": OMNI_MODEL, "voice": "longanhuan_v3.1"}, {"model": "unknown"}, {}):
        assert (await http.put(endpoint, json=body, headers=headers)).status_code == 422
        assert (await http.get("/api/assistant/voice/voices", headers=headers)).json() == restored
    assert (await http.get("/api/assistant/voice/samples/Tina")).status_code == 200  # old clients
    assert (await http.get("/api/assistant/voice/samples/Tina", params={"model": OMNI_MODEL})).status_code == 200
    assert (await http.get("/api/assistant/voice/samples/Tina", params={"model": AUDIO_MODEL})).status_code == 404
    assert (await http.get("/api/assistant/voice/samples/Tina", params={"model": "unknown"})).status_code == 422
