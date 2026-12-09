"""Stop cancels queued input and hands what the person typed back to their composer.

Nothing queued before Stop runs after it: a later send starts a turn of its
own. Platform input and text a product wrote for the person are canceled too
but are not theirs to edit, so they are not returned.
See docs/plans/stop-returns-queued-input.md.
"""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from sqlalchemy import select, update

from api import sessions as api
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401

USER = {"user_id": "u1", "workspace_id": "w1"}


@pytest.fixture
def seen(loop_harness, monkeypatch):
    requests = []

    async def provider(**kwargs):
        requests.append(str(kwargs["messages"]))
        yield {"type": "text_delta", "text": "Done"}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "_remember_prompt_history", lambda *_: None)
    monkeypatch.setattr("api.assets.get_oss", lambda: SimpleNamespace(presign_get=lambda key: f"https://oss.test/{key}"))
    return requests


async def _asset():
    async with get_db_session() as db:
        db.add(FileAsset(id="asset-1", user_id="u1", workspace_id="w1", name="brief.png", oss_key="assets/u1/asset-1/brief.png",
                         mime="image/png", size=3, status="ready", source="user", created_at=datetime.now(timezone.utc)))


async def _states():
    async with get_db_session() as db:
        return {row.client_id: row.state for row in await db.scalars(select(AgentInboxItem))}


async def test_stop_returns_queued_human_input_in_order_and_never_runs_it(state, seen, monkeypatch):
    from agent import inbox

    await _asset()
    with monkeypatch.context() as held:
        held.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
        # As the Web composer sends it: Skill prefix in front, sandbox paths behind.
        await api.send_message_async("s1", api.PromptBody(
            text="@skill:poster-kit Make a poster\n\n[attachments]\n- /workspace/uploads/brief.png",
            client_message_id="poster", selected_skills=["poster-kit"], attachments=["asset-1"]), USER)
        await api.send_message_async("s1", api.PromptBody(
            text="Use red", client_message_id="red", delivery="followup"), USER)
        await inbox.accept_inbox_item(session_id="s1", user_id="u1", delivery="followup",
                                      prompt="Recovered work", client_id="sjr:recover", system=True)

    stopped = await api.abort_session("s1", USER)

    returned = stopped["returnedInputs"]
    assert [(item["clientMessageId"], item["text"], item["selectedSkills"]) for item in returned] == [
        ("poster", "Make a poster", ["poster-kit"]), ("red", "Use red", [])]
    assert [(a["id"], a["name"], a["kind"]) for a in returned[0]["attachments"]] == [("asset-1", "brief.png", "image")]
    assert returned[1]["attachments"] == []
    assert stopped["canceledInbox"] == 3
    assert await _states() == {"poster": "canceled", "red": "canceled", "sjr:recover": "canceled"}
    history = await api.get_history("s1", current_user=USER)
    assert set(history) == {"messages", "has_more"} and not history["messages"]

    assert await inbox.resume_claimable_inbox_sessions() == []
    await api.send_message_async("s1", api.PromptBody(text="Check the weather", client_message_id="next"), USER)
    await inbox.quiesce_inbox_tasks(timeout=5)
    assert len(seen) == 1 and "Check the weather" in seen[0]
    assert all(old not in seen[0] for old in ("Make a poster", "Use red", "Recovered work"))


async def test_stop_cancels_but_does_not_return_text_a_product_wrote(state, seen, monkeypatch):
    from agent import inbox

    with monkeypatch.context() as held:
        held.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
        await inbox.accept_inbox_item(
            session_id="s1", user_id="u1", delivery="followup", prompt="Start production\n\nReference copy",
            client_id="light:request-1", origin="human",
            origin_ref={"actor_user_id": "u1", "entrypoint": "light_production", "action": "start"})
        await api.send_message_async("s1", api.PromptBody(text="Make it brighter", client_message_id="typed"), USER)

    stopped = await api.abort_session("s1", USER)

    assert [item["clientMessageId"] for item in stopped["returnedInputs"]] == ["typed"]
    assert await _states() == {"light:request-1": "canceled", "typed": "canceled"}


async def test_a_failed_file_lookup_still_returns_the_words(state, seen, monkeypatch):
    from agent import inbox

    async def unavailable(*_):
        raise RuntimeError("storage is down")

    monkeypatch.setattr("api.assets.asset_items", unavailable)
    await _asset()
    with monkeypatch.context() as held:
        held.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
        await api.send_message_async("s1", api.PromptBody(
            text="Use this photo", client_message_id="photo", attachments=["asset-1"]), USER)

    stopped = await api.abort_session("s1", USER)

    assert [(item["text"], item["attachments"]) for item in stopped["returnedInputs"]] == [("Use this photo", [])]


async def test_stop_cancels_and_returns_input_parked_by_an_earlier_v2_build(state, seen, monkeypatch):
    from agent import inbox
    from api.v1.activity import has_pending_work

    with monkeypatch.context() as held:
        held.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
        await api.send_message_async("s1", api.PromptBody(text="Old ask", client_message_id="old"), USER)
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).values(outcome="paused"))
    # Parked rows stay out of claims and pending work until a Stop cancels them.
    assert await inbox.resume_claimable_inbox_sessions() == []
    async with get_db_session() as db:
        assert not await has_pending_work(db, "s1")

    stopped = await api.abort_session("s1", USER)

    assert [item["text"] for item in stopped["returnedInputs"]] == ["Old ask"]
    assert await _states() == {"old": "canceled"}
    assert not seen


async def test_a_synchronous_send_canceled_by_stop_is_refused(state, seen, monkeypatch):
    from agent import inbox

    monkeypatch.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
    waiting = asyncio.create_task(api.send_message("s1", api.PromptBody(
        text="Answer me", client_message_id="sync", delivery="followup"), USER))
    for _ in range(200):
        if "sync" in await _states():
            break
        await asyncio.sleep(0.01)

    stopped = await api.abort_session("s1", USER)

    assert [item["clientMessageId"] for item in stopped["returnedInputs"]] == ["sync"]
    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(waiting, timeout=5)
    assert refused.value.status_code == 409


async def test_stop_leaves_claimed_input_with_the_run_it_belongs_to(state, seen, monkeypatch):
    from agent import inbox

    monkeypatch.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
    await api.send_message_async("s1", api.PromptBody(
        text="Working on it", client_message_id="claimed", delivery="followup"), USER)
    lease, _ = await inbox._reserve_and_claim("s1", "u1")
    try:
        await api.send_message_async("s1", api.PromptBody(
            text="Use red", client_message_id="queued", delivery="followup"), USER)

        stopped = await api.abort_session("s1", USER)

        assert [item["clientMessageId"] for item in stopped["returnedInputs"]] == ["queued"]
        states = await _states()
        assert states["queued"] == "canceled" and states["claimed"] != "canceled"
    finally:
        await lease.release(session_status="idle")


async def test_stop_is_the_http_route_and_a_socket_message_cancels_nothing(state, monkeypatch):
    from agent import inbox
    from api.ws import _handle_client_message

    with monkeypatch.context() as held:
        held.setattr(inbox, "wake_inbox_session", AsyncMock(return_value=None))
        await api.send_message_async("s1", api.PromptBody(text="Make a poster", client_message_id="poster"), USER)
    before = await _states()

    # No client sends it; the socket's copy of Stop was removed.
    await _handle_client_message("u1", "user", {"type": "session.abort", "sessionId": "s1"})

    assert await _states() == before and before["poster"] != "canceled"
