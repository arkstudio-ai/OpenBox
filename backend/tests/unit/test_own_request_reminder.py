"""The queued-message reminder never wraps the run's own request.

On a step after the first, user messages after the last assistant message are
wrapped as queued input ("The user sent the following message: ... Please
address this message and continue with your tasks."). A compaction that keeps
the newest request after its summary put the run's own request there too, so
the model was told its own task arrived as a queued message (replay case
``compaction``). A message the user really queued is still wrapped.
"""
from types import SimpleNamespace

from agent import loop
from agent.agent import AgentDef
from models.message import MessageWithParts

WRAPPED = "<system-reminder>\nThe user sent the following message:\n"


def _message(message_id: str, role: str, *parts: dict, **fields) -> MessageWithParts:
    return MessageWithParts(id=message_id, session_id="s1", role=role, parts=list(parts), **fields)


def _text(text: str, **fields) -> dict:
    return {"type": "text", "text": text, "origin": "human", **fields}


def _run(monkeypatch, trigger: str):
    async def driver(_session_id):
        return SimpleNamespace(run_id="run-1", generation=3, trigger_message_id=trigger)
    monkeypatch.setattr("agent.driver.get_driver_state", driver)
    return SimpleNamespace(session_id="s1", lease=SimpleNamespace(run_id="run-1", generation=3))


async def _request(monkeypatch, surface: list[MessageWithParts], trigger: str) -> list[dict]:
    r = _run(monkeypatch, trigger)
    messages = loop._to_llm_messages(surface, user_id="u1")
    own = await loop._own_request_index(r, surface, messages, lambda part: loop._to_llm_messages(part, user_id="u1"))
    return await loop._insert_reminders(messages, AgentDef(name="build", description="test"),
                                        last_finished_id="m-summary", own_request_index=own)


def _after_compaction(*queued: MessageWithParts) -> list[MessageWithParts]:
    return [
        _message("m-anchor", "user", {"type": "compaction", "auto": True, "tail_start_id": "m-request"}),
        _message("m-summary", "assistant", _text("## 摘要\n项目代号叫青鸟。"), finish="stop", summary=True),
        _message("m-request", "user", _text("项目代号是什么？")),
        _message("m-continue", "user", _text("Context was compacted. Continue working on the current task.",
                                             synthetic=True, origin="system_recovery")),
        *queued,
        _message("m-step", "assistant", {"type": "step-start", "step": 2}),
    ]


async def test_the_runs_own_request_after_a_summary_is_not_wrapped(monkeypatch):
    request = await _request(monkeypatch, _after_compaction(), trigger="m-request")
    assert request[2] == {"role": "user", "content": "项目代号是什么？"}
    assert not any(WRAPPED in str(message.get("content")) for message in request)


async def test_a_message_queued_after_the_summary_is_still_wrapped(monkeypatch):
    queued = _message("m-queued", "user", _text("顺便把结论写进周报。"))
    request = await _request(monkeypatch, _after_compaction(queued), trigger="m-request")
    assert request[2]["content"] == "项目代号是什么？"
    assert request[-1]["content"].startswith(WRAPPED + "顺便把结论写进周报。")


async def test_after_its_own_tool_step_a_queued_message_is_wrapped_and_nothing_else(monkeypatch):
    surface = [
        _message("m-request", "user", _text("查一下构建状态。")),
        _message("m-step1", "assistant", {"type": "tool", "id": "p1", "tool": "echo", "call_id": "call_1",
                                          "status": "completed", "input": {}, "output": "ok"},
                 finish="tool_calls"),
        _message("m-queued", "user", _text("查完告诉我。")),
    ]
    request = await _request(monkeypatch, surface, trigger="m-request")
    assert request[0]["content"] == "查一下构建状态。"
    assert request[-1]["content"].startswith(WRAPPED + "查完告诉我。")


async def test_another_generations_trigger_is_not_trusted(monkeypatch):
    async def driver(_session_id):
        return SimpleNamespace(run_id="run-1", generation=4, trigger_message_id="m-request")
    monkeypatch.setattr("agent.driver.get_driver_state", driver)
    r = SimpleNamespace(session_id="s1", lease=SimpleNamespace(run_id="run-1", generation=3))
    assert await loop._run_trigger_id(r) is None
