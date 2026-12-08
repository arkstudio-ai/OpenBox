"""Summary and suggestion calls read the session's workspace, as its chat turns do.

``unified_model_channel_rules`` (agent_tuning, off everywhere) is read from the
call context's workspace (agent/model_responses.py). Compaction, its chunks,
next-step suggestions and the cron summary built their context without one,
so under a workspace list a session's chat followed the new channel rules and
its summaries the old ones.
"""
from agent.context import compaction
from agent.model.responses import unified_channel_rules_for
from core.config import OpenBoxConfig
from session.session import get_messages
from tests.unit.test_durable_questions import state  # noqa: F401  (s1 belongs to u1 in workspace w1)
from tests.unit.test_full_history import _seed
from tests.unit.test_suggestions import chat, completed  # noqa: F401


def _switch_on_for(workspace: str, monkeypatch):
    config = OpenBoxConfig()
    config.agent_tuning.unified_model_channel_rules = True
    config.agent_tuning.workspaces = [workspace]
    monkeypatch.setattr("core.config.get_config", lambda: config)


async def test_compaction_and_its_chunks_run_in_the_session_workspace(state, monkeypatch):
    await _seed("s1", "u1", turns=10, tool_output="Important source data " * 400)
    await compaction.create_compaction("s1", auto=False, user_id="u1", model_id="test/main")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 6000)
    contexts = []

    async def provider(**kwargs):
        contexts.append((kwargs["billing_kind"], kwargs["ctx"]))
        yield {"type": "text_delta", "text": "Earlier work summarized."}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    await compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "test/main", auto=False, user_id="u1",
    )
    kinds = [kind for kind, _ctx in contexts]
    assert "compaction_chunk" in kinds and kinds[-1] == "compaction"
    assert {ctx.workspace_id for _kind, ctx in contexts} == {"w1"}
    _switch_on_for("w1", monkeypatch)
    assert all(unified_channel_rules_for(ctx) for _kind, ctx in contexts)


async def test_suggestions_run_in_the_session_workspace(chat, monkeypatch):  # noqa: F811
    from agent import suggestions

    mid = await completed(chat)
    await suggestions.generate_suggestions(chat[2], mid, "openai/chat-picked")
    workspace = chat[1][1:]  # the fixture's session s<key> lives in workspace <key>
    [call] = chat[4]
    assert call["ctx"].workspace_id == workspace
    _switch_on_for(workspace, monkeypatch)
    assert unified_channel_rules_for(call["ctx"])


async def test_the_cron_summary_runs_in_the_session_workspace(state, monkeypatch):
    from cron import executor

    contexts = []

    async def provider(**kwargs):
        contexts.append(kwargs["ctx"])
        yield {"type": "text_delta", "text": "Summary."}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    summary = await executor._generate_summary([], {"session_id": "s1", "user_id": "u1", "model": "test/main"})
    assert summary == "Summary."
    [ctx] = contexts
    assert ctx.workspace_id == "w1"
    _switch_on_for("w1", monkeypatch)
    assert unified_channel_rules_for(ctx)
