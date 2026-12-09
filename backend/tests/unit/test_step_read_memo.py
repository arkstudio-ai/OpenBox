"""A step reads its todo list once while preparing the request; tool bodies read afresh."""
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import (  # noqa: F401
    EchoArgs, _harness, _tool_provider, no_network)


async def test_request_preparation_shares_reads_and_tools_do_not(state, no_network, monkeypatch):
    from db import read_memo
    from session import todo
    from session.session import create_user_message, update_session
    from tool.framework.tool import ToolResult, define_tool

    harness = _harness(monkeypatch, "baseline")
    await update_session("s1", user_id="u1", title="memo", model="openai/gpt-4o")
    reads = []
    read = todo.storage.read

    async def counted(key):
        if key[0] == "todo":
            reads.append("tool" if seen_in_tool else "prepare")
        return await read(key)
    monkeypatch.setattr(todo.storage, "read", counted)
    seen_in_tool = False
    open_in_tool = []

    async def echo(args, ctx):
        nonlocal seen_in_tool
        memo = read_memo._current.get()
        open_in_tool.append(memo is not None and memo.open)
        seen_in_tool = True
        await todo.get_todo("s1")
        await todo.get_todo("s1")
        seen_in_tool = False
        return ToolResult(title="echo", output="ok")
    harness.tools["echo"] = define_tool("echo", description="Echo text.", parameters=EchoArgs,
                                        execute=echo, sandbox_required=False)
    monkeypatch.setattr(harness.processor, "stream_llm", _tool_provider())
    await create_user_message("s1", "请调用工具。", model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    assert open_in_tool == [False]
    # Two steps prepare one read each (tool exposure and the frozen request share it);
    # the tool body reads twice, both from the database; the run's end settles once.
    assert reads.count("tool") == 2
    assert reads.count("prepare") == 3


async def test_a_request_never_says_an_item_was_dropped_and_asks_to_start_it(state, no_network, monkeypatch):
    """The user cancels a task on the card after the step first read the list (choosing its tools)."""
    from agent.tools import exposure_signals
    from db.read_memo import reading
    from models.message import TodoItem, TodoList
    from session import todo
    from session.session import create_user_message, update_session

    harness = _harness(monkeypatch, "baseline")
    await update_session("s1", user_id="u1", title="memo", model="openai/gpt-4o")
    await todo.save_todo("s1", TodoList(items=[TodoItem(subject="Write the report"), TodoItem(subject="Send it")]))
    dropped = (await todo.get_todo("s1")).items[0]
    probe = exposure_signals._has_open_todos

    async def cancelled_on_the_card_meanwhile(session_id):
        open_todos = await probe(session_id)
        with reading(None):  # the card's request is another task, outside the step's memo
            await todo.remove_todo_item("s1", dropped.id, user_id="u1")
            await todo.add_notice("s1", f"- dropped: {dropped.subject}")
        return open_todos
    monkeypatch.setattr(exposure_signals, "_has_open_todos", cancelled_on_the_card_meanwhile)
    requests = []

    async def provider(*args, **kwargs):
        requests.append(kwargs["messages"])
        yield {"type": "text_delta", "text": "好的。"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(harness.processor, "stream_llm", provider)
    await create_user_message("s1", "继续。", model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop("s1", user_id="u1") is not None

    request = "\n".join(str(message.get("content")) for message in requests[0])
    assert "- dropped: Write the report" in request
    assert 'marking "Write the report" as in_progress' not in request
    assert 'marking "Send it" as in_progress' in request
