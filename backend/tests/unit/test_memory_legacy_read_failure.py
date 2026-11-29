"""A failed memory read is disclosed on the legacy path too (semantic_recall off).

The design says a failed read is told to the user, never skipped. Only the
semantic path did that (its fail-closed packet); a legacy recall that raised
gave the model nothing at all, so it answered as if it had looked.
"""
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness, _text_provider, no_network  # noqa: F401

#: The notice exactly as the semantic packet has always carried it.
SEMANTIC_NOTICE = (
    " The memory lookup was unavailable for this reply. Briefly tell the user this before offering "
    "any general suggestion, in their current conversation language. Do not present that suggestion "
    "as personalized, claim the user has no saved information, ask them to repeat everything, or "
    "promise a background retry. Use only current input and the verified settings shown here.")


async def test_a_failed_legacy_read_is_disclosed_and_keeps_the_history(state, no_network, monkeypatch):
    from memory.orchestrator import CONTEXT_HEADER
    from session.session import create_user_message, update_session

    notice = SEMANTIC_NOTICE.strip().removesuffix(" Use only current input and the verified settings shown here.")

    harness = _harness(monkeypatch, "production")  # legacy recall, JEV routing on
    flags = []

    async def system(*args, include_user_memory=True, memory_packet=False, **kwargs):
        flags.append((include_user_memory, memory_packet))
        return ["Test conversation"]
    monkeypatch.setattr(harness.loop, "_build_system_prompt", system)
    requests = []
    provider = _text_provider()

    async def recording(*args, **kwargs):
        requests.append(kwargs["messages"])
        async for event in provider(*args, **kwargs):
            yield event
    monkeypatch.setattr(harness.processor, "stream_llm", recording)
    await update_session("s1", user_id="u1", title="memory", model="openai/gpt-4o")

    await create_user_message("s1", "第一轮：你好，我叫小王。", model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    assert "unavailable" not in str(requests[-1])

    async def router_down(state, memory_config, **kwargs):
        raise RuntimeError("router connection reset")
    monkeypatch.setattr("memory.routing.evaluate_context_needs", router_down)
    await create_user_message("s1", "帮我安排明天上午的会议。", model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop("s1", user_id="u1") is not None

    request = requests[-1]
    newest = request[-1]["content"]
    assert newest.startswith("<memory_context>\n" + CONTEXT_HEADER + "\n")
    assert notice in newest and '"read_status":"unavailable"' in newest
    assert newest.endswith("</memory_context>\n\n帮我安排明天上午的会议。"), "the block goes ahead of the newest message"
    # Only the disclosure is new: the history stays, the legacy user context and settings are as before.
    assert [message["content"] for message in request[:-1]] == [
        "第一轮：你好，我叫小王。", "好的，已收到。"]
    assert flags[-1] == (False, False)
    assert "Use only current input" not in newest


def test_the_semantic_packet_keeps_its_notice_byte_for_byte():
    from memory.orchestrator import render_memory_context
    from memory.packet import TurnContext

    turn = TurnContext(user_id="u1", workspace_id="w1", project_id="p1", include_all_projects=False,
                       session_id="s1", turn_id="m1", query="help")
    packet = {"_semantic_packet": True, "_turn": turn, "route": {"read_policy": "uncertain", "memory_forbidden": True},
              "status": "unavailable", "items": [], "stable_background": {"items": []}, "settings": {},
              "degraded_reasons": ["read_preparation_failed"], "budget": {}, "known_gaps": []}
    rendered = render_memory_context(packet)
    assert SEMANTIC_NOTICE.strip() in rendered
    assert ("a user's request to avoid an action is a constraint on your behavior, not evidence that a running "
            "task was changed." + SEMANTIC_NOTICE) in rendered
