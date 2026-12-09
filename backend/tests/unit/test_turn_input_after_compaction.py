"""A compaction at the start of a turn leaves the turn's input in charge.

After an automatic compaction the newest user message is the synthetic "Context
was compacted" note. Every turn-level fact (tools, output format, device locale,
a product's guided action, the memory recall key) still comes from the input
the user sent. Each case drives the real loop over the same two turns twice, in
fresh sessions: once plainly, once with the second turn's first request under
context pressure, and compares the request that answers the second turn. The
compaction keeps the input in its verbatim tail, or summarises it away.
"""
import json

import pytest

from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)

FIRST = "第一轮：记住项目代号叫青鸟。"
# Long enough that the summary replaces more than it adds.
FIRST_REPLY = "记下了，项目代号是青鸟。" + "这一轮我们整理了项目背景、成员分工和里程碑。" * 40
SUMMARY = {"text": "## 摘要\n用户在第一轮告诉助手项目代号叫青鸟，助手已确认。"}
MEMORY = {"v2_write": True, "auto_extract": True, "index_sync": True, "retrieval_v2": True,
          "route_jev": True, "rerank": True, "wiki": True, "backfill": True, "semantic_recall": False}


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


def _press_second_turn(monkeypatch, *, keep_tail: bool) -> dict:
    """Size the second turn's first request at the pressure threshold, until it asks for a compaction.

    The loop's own pressure path then runs: the request is pruned, a compaction
    is requested inside the run and processed by the next step.
    """
    from dataclasses import replace
    from agent.context import pressure

    force = {"on": False}
    measure, request = pressure.ContextPressure._measure, pressure.create_compaction

    async def measured(self, model_id, messages, prefix):
        budget = await measure(self, model_id, messages, prefix)
        return replace(budget, input_tokens=max(budget.input_tokens, budget.threshold)) if force["on"] else budget

    async def create_compaction(session_id, **kwargs):
        force["on"] = False
        return await request(session_id, **(kwargs if keep_tail else {**kwargs, "messages": None}))

    monkeypatch.setattr(pressure.ContextPressure, "_measure", measured)
    monkeypatch.setattr(pressure, "create_compaction", create_compaction)
    return force


async def _answering_request(monkeypatch, tmp_path, turn: dict, *, compaction: str | None, config=None):
    """Run the two turns in a fresh session; return the observation and the second turn's last request."""
    from tests.unit.test_run_fencing_api import add_session

    session_id = f"s_{compaction or 'plain'}"
    await add_session(session_id)
    second = {**turn, "replies": ([SUMMARY] if compaction else []) + turn["replies"]}
    case = {"config": config or {}, "turns": [{"user": FIRST, "replies": [{"text": FIRST_REPLY}]}, second]}
    with pytest.MonkeyPatch.context() as scoped:
        scoped.setattr(harness, "SESSION", session_id)
        force = _press_second_turn(scoped, keep_tail=compaction == "tail")
        run_turn = harness._run_turn

        async def run(spec, permissions):
            force["on"] = bool(compaction) and spec is second
            await run_turn(spec, permissions)

        scoped.setattr(harness, "_run_turn", run)
        # A device time zone stamps the input with its real acceptance time; nothing is recorded here.
        scoped.setattr(harness, "_guard_wall_clock", lambda observed: None)
        observed = await harness.run_case(case, monkeypatch, tmp_path / session_id)
    second_turn = [request["body"] for request in observed["requests"] if request["turn"] == 2]
    assert len(second_turn) == len(second["replies"])
    if compaction:
        # The summary request ran first, and the answer read the summary.
        answer = json.dumps(second_turn[-1]["messages"], ensure_ascii=False)
        assert "## 摘要" in answer
        assert (turn["user"] in answer) is (compaction == "tail")
    return observed, second_turn[-1]


COMPACTIONS = pytest.mark.parametrize("compaction", ["tail", "summarized"])


def _tools(body: dict) -> list[str]:
    return sorted(tool["function"]["name"] for tool in body.get("tools") or [])


def _system(body: dict) -> str:
    return json.dumps([m for m in body["messages"] if m["role"] in ("system", "developer")], ensure_ascii=False)


@COMPACTIONS
async def test_compaction_keeps_the_tools_the_request_needs(state, monkeypatch, tmp_path, compaction):
    turn = {"user": "调研一下 https://example.com/app 能否读取动态加载的页面内容，给我结论。",
            "replies": [{"text": "可以读取。"}]}
    _, plain = await _answering_request(monkeypatch, tmp_path, turn, compaction=None)
    _, compacted = await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction)
    assert "web_fetch" in _tools(plain)
    assert _tools(compacted) == _tools(plain)


@COMPACTIONS
async def test_compaction_keeps_the_requested_output_format(state, monkeypatch, tmp_path, compaction):
    schema = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}
    turn = {"user": "项目代号是什么？", "format": {"type": "json_schema", "schema": schema},
            "replies": [{"tool_calls": [{"id": "call_out", "name": "StructuredOutput",
                                         "arguments": {"code": "青鸟"}}]}]}
    _, plain = await _answering_request(monkeypatch, tmp_path, turn, compaction=None)
    _, compacted = await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction)
    assert plain.get("tool_choice") == "required" and "StructuredOutput" in _tools(plain)
    assert compacted.get("tool_choice") == plain.get("tool_choice")
    assert _tools(compacted) == _tools(plain)
    # The output format is this step's instruction, which follows the (compacted) history.
    instruction = compacted["messages"][-1]
    assert instruction["role"] == "user" and instruction["content"].startswith("<system-reminder>")
    assert "You MUST use the StructuredOutput tool" in instruction["content"]


@COMPACTIONS
async def test_compaction_keeps_the_device_locale(state, monkeypatch, tmp_path, compaction):
    turn = {"user": "项目代号是什么？", "origin_ref": {"device_locale": {"language": "en-US", "timezone": "Asia/Tokyo"}},
            "replies": [{"text": "青鸟。"}]}
    _, plain = await _answering_request(monkeypatch, tmp_path, turn, compaction=None)
    _, compacted = await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction)
    assert "Asia/Tokyo" in _system(plain)
    assert _system(compacted) == _system(plain)


@COMPACTIONS
async def test_compaction_keeps_the_guided_action(state, monkeypatch, tmp_path, compaction):
    """Light reads its button action from the turn's input (light.production_form.turn_action)."""
    from light import production_form

    seen = []
    read = production_form.turn_action

    def spy(session, user_message):
        seen.append([getattr(part, "text", None) for part in getattr(user_message, "parts", None) or ()])
        return read(session, user_message)

    monkeypatch.setattr(production_form, "turn_action", spy)
    turn = {"user": "开始生成视频。", "origin_ref": {"entrypoint": "light_production", "action": "render"},
            "replies": [{"text": "好的。"}]}
    await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction)
    # Every step of the second turn, the answer after the compaction included.
    assert seen[-1] == ["开始生成视频。"]


@COMPACTIONS
async def test_compaction_keeps_the_memory_recall_key(state, monkeypatch, tmp_path, compaction):
    """Memory recalls once per turn input (memory.turn_context.MemoryRecallRun, keyed by the input's id)."""
    from memory.turn_context import MemoryRecallRun

    seen = []
    contribute = MemoryRecallRun.contribute

    async def spy(self, step):
        seen.append([getattr(part, "text", None) for part in step.turn.user_message.parts])
        return await contribute(self, step)

    monkeypatch.setattr(MemoryRecallRun, "contribute", spy)
    turn = {"user": "我平时喜欢喝什么？", "replies": [{"text": "还没有记录。"}]}
    observed, _ = await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction,
                                           config={"memory": MEMORY})
    assert seen[-1] == [turn["user"]]
    assert observed["memory_routed"][-1] == turn["user"]


@COMPACTIONS
async def test_a_turn_resumed_after_a_compaction_keeps_its_input(state, monkeypatch, tmp_path, compaction):
    """The answer to a question resumes the turn in a new run, which finds the input by the turn.

    The compaction ran in the run that asked. A summarising one leaves only
    its own note in the model's view, which a resumed run took for the input:
    the output format and the device locale were gone from the answer's request.
    """
    schema = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}
    ask = {"tool_calls": [{"id": "call_question", "name": "question", "arguments": {
        "questions": [{"question": "只要代号吗？", "header": "范围", "options": [{"label": "只要代号"}]}]}}]}
    answer = {"tool_calls": [{"id": "call_out", "name": "StructuredOutput", "arguments": {"code": "青鸟"}}]}
    turn = {"user": "项目代号是什么？", "format": {"type": "json_schema", "schema": schema},
            "origin_ref": {"device_locale": {"language": "en-US", "timezone": "Asia/Tokyo"}},
            "replies": [ask, answer], "answers": [[["只要代号"]]]}
    _, plain = await _answering_request(monkeypatch, tmp_path, turn, compaction=None)
    _, resumed = await _answering_request(monkeypatch, tmp_path, turn, compaction=compaction)
    assert "只要代号" in json.dumps(resumed["messages"], ensure_ascii=False)
    assert plain.get("tool_choice") == "required" and "StructuredOutput" in _tools(plain)
    assert resumed.get("tool_choice") == plain.get("tool_choice")
    assert _tools(resumed) == _tools(plain)
    assert "Asia/Tokyo" in _system(plain)
    assert _system(resumed) == _system(plain)
