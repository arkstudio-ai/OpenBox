"""What the model saw is recorded: every checkpointed request rebuilds from storage (重构 6).

The replay cases drive the real loop. Each frozen request the loop dispatches
is captured as it leaves ``_prepare_checkpointed_provider_attempt``, then
rebuilt from the Event log and ``model_request_contents`` alone
(``reconstruct_model_request``) and compared byte for byte.
"""
import json

import pytest
from sqlalchemy import select

from agent.context.request_messages import reconstruct_model_request
from agent.extensions import TransientText
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.model_request_content import ModelRequestContent
from session.request_checkpoint import (
    ModelRequestRecord, RequestAddition, RequestMessages, checkpoint_model_request, content_digest,
    load_canonical_model_surface, model_tool_definitions,
)
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


def _capture_dispatched(monkeypatch) -> list[dict]:
    """Every request the loop checkpointed, exactly as it was frozen for the provider."""
    from agent import loop

    prepare = loop._prepare_checkpointed_provider_attempt
    frozen = []

    async def capturing(**kwargs):
        attempt = await prepare(**kwargs)
        frozen.append({"system": list(attempt.system), "messages": json.dumps(attempt.llm_messages, ensure_ascii=False),
                       "tools": attempt.tool_definitions, "digest": attempt.prompt_shape_digest})
        return attempt

    monkeypatch.setattr(loop, "_prepare_checkpointed_provider_attempt", capturing)
    return frozen


async def _checkpoints() -> list[dict]:
    async with get_db_session() as db:
        rows = await db.scalars(select(AgentEvent).where(
            AgentEvent.session_id == harness.SESSION, AgentEvent.kind == "model.requested").order_by(AgentEvent.sequence))
        return [row.payload for row in rows]


async def _stored_bodies() -> list[str]:
    async with get_db_session() as db:
        return list(await db.scalars(select(ModelRequestContent.body).where(ModelRequestContent.user_id == harness.USER)))


#: What each case must exercise, so a rebuild that passes is not a trivial one.
EXERCISES = {
    "structured_output": {"step_instructions"},
    "capability_search": {"todo_pacing"},
    "multi_step_tools": {"reminders"},
    "multi_turn": {"time_zone"},
}


@pytest.mark.parametrize("name", harness.case_names())
async def test_every_checkpointed_request_rebuilds_byte_for_byte_from_storage(name, state, monkeypatch, tmp_path):
    case = harness.load_case(name)
    if name == "multi_turn":
        # A device zone puts each input's accepted time (today) in front of it;
        # the rebuild must render it in the zone the request recorded.
        case["turns"][-1]["origin_ref"] = {"device_locale": {"timezone": "Asia/Shanghai"}}
        monkeypatch.setattr(harness, "_guard_wall_clock", lambda observed: None)
    dispatched = _capture_dispatched(monkeypatch)
    await harness.run_case(case, monkeypatch, tmp_path / "workdir")

    checkpoints = await _checkpoints()
    assert len(checkpoints) == len(dispatched) > 0
    exercised = set()
    for payload, sent in zip(checkpoints, dispatched):
        assert payload["prompt_shape_digest"] == sent["digest"]
        rebuilt = await reconstruct_model_request(harness.SESSION, payload["request_id"], user_id=harness.USER)
        assert rebuilt.missing == ()
        assert rebuilt.system == sent["system"]
        assert rebuilt.tool_definitions == sent["tools"]
        assert json.dumps(rebuilt.messages, ensure_ascii=False) == sent["messages"]
        assert rebuilt.exact
        exercised |= {entry["name"] for entry in payload["additions"]}
        exercised |= {"reminders"} if payload["rendering"]["reminders"] else set()
        exercised |= {"time_zone"} if payload["rendering"]["time_zone"] else set()
    assert EXERCISES.get(name, set()) <= exercised
    # One row per distinct body: the system and tool set are shared by every request of the case.
    cited = {entry["digest"] for payload in checkpoints for entry in (*payload["system"], *payload["additions"])}
    cited |= {payload["tool_schema_digest"] for payload in checkpoints}
    assert sorted(content_digest(json.loads(body)) for body in await _stored_bodies()) == sorted(cited)


RECALL = "<memory_context>\n回忆标记：用户喜欢乌龙茶\n</memory_context>"


async def test_recalled_memory_is_cited_by_digest_and_sources_and_never_stored(state, monkeypatch, tmp_path):
    from memory import turn_context

    monkeypatch.setattr(turn_context, "_recall_block",
                        lambda bundle: turn_context.recalled(RECALL, [{"kind": "memory", "id": "m1", "revision": 3}]))
    monkeypatch.setattr("memory.orchestrator.render_memory_context", lambda bundle: RECALL)
    dispatched = _capture_dispatched(monkeypatch)
    await harness.run_case(harness.load_case("memory_recall"), monkeypatch, tmp_path / "workdir")

    checkpoints = await _checkpoints()
    assert len(checkpoints) == len(dispatched) == 2
    for payload, sent in zip(checkpoints, dispatched):
        assert json.dumps(RECALL, ensure_ascii=False)[1:-1] in sent["messages"]
        [recall] = [entry for entry in payload["additions"] if entry["name"] == "memory.recall"]
        assert recall == {"name": "memory.recall", "at": "prepend", "anchor": recall["anchor"],
                          "digest": content_digest(RECALL), "transient": True, "sources": ["memory:m1@3"]}
        assert "回忆标记" not in json.dumps(payload, ensure_ascii=False)

        hidden = await reconstruct_model_request(harness.SESSION, payload["request_id"], user_id=harness.USER)
        assert hidden.missing == (content_digest(RECALL),) and not hidden.exact
        supplied = await reconstruct_model_request(harness.SESSION, payload["request_id"], user_id=harness.USER,
                                                   transient=[RECALL])
        assert supplied.exact and json.dumps(supplied.messages, ensure_ascii=False) == sent["messages"]
    assert all("回忆标记" not in json.loads(body) for body in await _stored_bodies())


LEARNED = "Prefers answers that start with LEARNED-STYLE-7f3a"


async def test_the_learned_style_card_is_cited_by_its_memories_and_never_stored(state, monkeypatch, tmp_path):
    """The account settings of a build chat carry the learned style lines, read from memory (assistant/style.py).

    Like recall, the request records the section's digest and those memories, never its text, so the
    text does not outlive the memory in ``model_request_contents``.
    """
    from types import SimpleNamespace

    from assistant import style

    async def learned_rows(user_id, workspace_id):
        return [SimpleNamespace(id="m9", revision=2, fact_key="personal.style.format", value={"summary": LEARNED})]

    monkeypatch.setattr(style, "_learned_rows", learned_rows)
    dispatched = _capture_dispatched(monkeypatch)
    await harness.run_case(harness.load_case("text_only"), monkeypatch, tmp_path / "workdir")

    checkpoints = await _checkpoints()
    assert len(checkpoints) == len(dispatched) > 0
    for payload, sent in zip(checkpoints, dispatched):
        [index] = [index for index, part in enumerate(sent["system"]) if LEARNED in part]
        assert payload["system"][index] == {"digest": content_digest(sent["system"][index]), "transient": True,
                                            "sources": ["memory:m9@2"]}
        assert "LEARNED-STYLE" not in json.dumps(payload)
        rebuilt = await reconstruct_model_request(harness.SESSION, payload["request_id"], user_id=harness.USER,
                                                  transient=[sent["system"][index]])
        assert rebuilt.exact and rebuilt.system == sent["system"]
    assert not [body for body in await _stored_bodies() if "LEARNED-STYLE" in body]


GUIDE = "---\nname: guide\ndescription: A guide.\n---\n# Guide\n\nSELECTED_GUIDE_BODY\n"


async def test_a_selected_skill_is_recorded_history_not_a_request_addition(state, monkeypatch, tmp_path):
    dispatched = _capture_dispatched(monkeypatch)
    await harness.run_case({"skills": {"guide": GUIDE}, "turns": [{
        "user": "Use the guide", "selected_skills": ["guide"],
        "replies": [{"tool_calls": [{"id": "call_1", "name": "skill", "arguments": {"skill": "guide"}}]},
                    {"text": "Done."}]}]}, monkeypatch, tmp_path / "workdir")

    checkpoints = await _checkpoints()
    assert len(checkpoints) == len(dispatched) == 2
    for payload, sent in zip(checkpoints, dispatched):
        # The selection is a completed skill call in the stored history; the
        # model's own load of the same body is the unchanged pointer.
        assert sent["messages"].count("SELECTED_GUIDE_BODY") == 1
        assert not [entry for entry in payload["additions"] if entry["at"] == "project"]
        rebuilt = await reconstruct_model_request(harness.SESSION, payload["request_id"], user_id=harness.USER)
        assert rebuilt.exact and json.dumps(rebuilt.messages, ensure_ascii=False) == sent["messages"]
    assert all("SELECTED_GUIDE_BODY" not in body for body in await _stored_bodies())


async def test_the_operator_script_prints_what_the_model_saw_for_a_request_id(state, monkeypatch, tmp_path):
    from scripts import show_model_request

    dispatched = _capture_dispatched(monkeypatch)
    await harness.run_case(harness.load_case("multi_step_tools"), monkeypatch, tmp_path / "workdir")
    checkpoints = await _checkpoints()
    assert len(checkpoints) == len(dispatched) > 1
    for payload, sent in zip(checkpoints, dispatched):
        # Only the session and request ids: the owner is read from the session.
        shown = await show_model_request.show(harness.SESSION, payload["request_id"])
        printed = json.loads(json.dumps(shown, ensure_ascii=False))
        assert (printed["exact"], printed["missing"]) == (True, [])
        assert printed["system"] == sent["system"] and printed["tools"] == sent["tools"]
        assert json.dumps(printed["messages"], ensure_ascii=False) == sent["messages"]
    with pytest.raises(SystemExit, match="no model request"):
        await show_model_request.show(harness.SESSION, "request-unknown")
    with pytest.raises(SystemExit, match="session not found"):
        await show_model_request.show("session-unknown", checkpoints[0]["request_id"])


def test_a_projection_that_replaced_a_transient_read_keeps_only_its_digest_and_part_ids(monkeypatch):
    from agent.context.request_messages import RequestAdditions
    from models.message import MessageWithParts, TextPart, ToolPartData, ToolStateCompleted

    monkeypatch.setattr("agent.extensions.transient_operation",
                        lambda tool, part: "memory_search" if tool == "memory_search" else None)
    read = ToolPartData(id="part_read", call_id="call_1", tool="memory_search", wire_tool_name="memory_search",
                        state=ToolStateCompleted(output="a citation"))
    stored = MessageWithParts(id="m1", session_id="s1", role="assistant", parts=[TextPart(id="part_text", text="hi"), read])
    reread = stored.model_copy(update={"parts": [stored.parts[0], read.model_copy(update={
        "state": read.state.model_copy(update={"output": "re-read memory text"})})]})
    annotated = reread.model_copy(update={"parts": [*reread.parts, TextPart(text="note")]})

    additions = RequestAdditions()
    additions.history("memory.tool_projection", stored, reread)
    additions.history("other.projection", reread, annotated)
    first, second = additions.entries
    assert (first.at, first.anchor, first.transient, first.sources) == ("project", "m1", True, ("part:part_read",))
    kept, replaced = json.loads(first.text)["parts"]
    assert kept == {"kept": "part_text"}
    # Fields API dumps leave out still shape the request.
    assert replaced["id"] == "part_read" and replaced["wire_tool_name"] == "memory_search"
    # A later projection of the same message carries the re-read text, so it is transient too.
    assert second.transient and second.sources == ("part:part_read",)
    # It cites what it kept, re-read part included, and records what it added whole.
    *cited, added = json.loads(second.text)["parts"]
    assert cited == [{"kept": "part_text"}, {"kept": "part_read"}]
    assert added["text"] == "note" and added["id"] == annotated.parts[-1].id


async def test_transient_system_text_is_cited_and_a_wrong_tool_set_is_refused(state):
    from agent.driver import reserve_run
    from session.session import create_assistant_message, create_user_message

    lease = await reserve_run(harness.SESSION, harness.USER, run_id="run-record")
    fence = (harness.SESSION, lease.run_id, lease.generation)
    user = await create_user_message(harness.SESSION, "hello", user_id=harness.USER, run_fence=fence)
    await lease.bind_trigger_message(user.id)
    assistant = await create_assistant_message(harness.SESSION, user.id, model_id="openai/test",
                                               user_id=harness.USER, run_fence=fence)
    surface = await load_canonical_model_surface(harness.SESSION, user_id=harness.USER, run_fence=fence)
    memory = TransientText("<user_memory>\n旧记忆标记\n</user_memory>", sources=["memory:m7@1"])
    tools = model_tool_definitions([{"type": "function", "function": {"name": "read", "parameters": {}}}])
    record = ModelRequestRecord(
        system=["base prompt", memory], tool_definitions=tools, tool_choice=None, variant=None, prompt_cache_key="",
        messages=RequestMessages(first_message_id=user.id, additions=(
            RequestAddition("step_instructions", "append", "<system-reminder>\nstep\n</system-reminder>", user.id),)))
    arguments = dict(user_id=harness.USER, run_fence=fence, model_id="openai/test",
                     provider_binding_digest="a" * 64, prompt_shape_digest="c" * 64,
                     expected_event_sequence=surface.event_sequence, expected_event_digest=surface.event_digest,
                     turn_id=user.id, message_id=assistant.id, record=record)

    with pytest.raises(ValueError, match="tool_definitions"):
        await checkpoint_model_request(harness.SESSION, request_id="wrong-tools", tool_schema_digest="b" * 64, **arguments)
    await checkpoint_model_request(harness.SESSION, request_id="request-1", tool_schema_digest=content_digest(tools),
                                   **arguments)

    [payload] = await _checkpoints()
    assert payload["system"] == [{"digest": content_digest("base prompt")},
                                 {"digest": content_digest(str(memory)), "transient": True, "sources": ["memory:m7@1"]}]
    bodies = [json.loads(body) for body in await _stored_bodies()]
    assert sorted(map(content_digest, bodies)) == sorted([
        content_digest("base prompt"), content_digest(tools), content_digest("<system-reminder>\nstep\n</system-reminder>")])
    assert all("旧记忆标记" not in json.dumps(body, ensure_ascii=False) for body in bodies)
    await lease.release(session_status="idle")


async def test_bodies_no_request_cited_for_the_retention_period_are_pruned(state, monkeypatch):
    """The daily maintenance task deletes what no request cited for ``model_request_retention_days``.

    A body a newer request cites again is refreshed, so a request rebuilds for as long as any of
    its bodies is in use; an older request keeps its digests and lists the pruned bodies as missing.
    """
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from agent.driver import reserve_run
    from cron import internal_tasks
    from session.session import create_assistant_message, create_user_message

    lease = await reserve_run(harness.SESSION, harness.USER, run_id="run-retention")
    fence = (harness.SESSION, lease.run_id, lease.generation)
    user = await create_user_message(harness.SESSION, "hello", user_id=harness.USER, run_fence=fence)
    await lease.bind_trigger_message(user.id)
    tools = model_tool_definitions([{"type": "function", "function": {"name": "read", "parameters": {}}}])

    async def checkpoint(request_id, system):
        assistant = await create_assistant_message(harness.SESSION, user.id, model_id="openai/test",
                                                   user_id=harness.USER, run_fence=fence)
        surface = await load_canonical_model_surface(harness.SESSION, user_id=harness.USER, run_fence=fence)
        await checkpoint_model_request(
            harness.SESSION, request_id=request_id, user_id=harness.USER, run_fence=fence, model_id="openai/test",
            provider_binding_digest="a" * 64, tool_schema_digest=content_digest(tools), prompt_shape_digest="c" * 64,
            expected_event_sequence=surface.event_sequence, expected_event_digest=surface.event_digest,
            turn_id=user.id, message_id=assistant.id, record=ModelRequestRecord(
                system=system, tool_definitions=tools, tool_choice=None, variant=None, prompt_cache_key="",
                messages=RequestMessages(first_message_id=user.id)))

    async def stored() -> set[str]:
        return {json.dumps(json.loads(body), sort_keys=True) for body in await _stored_bodies()}

    await checkpoint("request-old", ["base prompt", "retired part"])
    async with get_db_session() as db:
        await db.execute(update(ModelRequestContent).values(created_at=datetime.now(timezone.utc) - timedelta(days=40)))
    # The newer request cites the base prompt and the tool set again: both are refreshed.
    await checkpoint("request-new", ["base prompt"])
    assert await stored() == {'"base prompt"', '"retired part"', json.dumps(tools, sort_keys=True)}

    monkeypatch.setattr(internal_tasks, "_tasks", {})
    internal_tasks.register_builtin_tasks()
    task = internal_tasks._tasks["model_request_contents_prune"]
    assert task.interval_sec == 24 * 60 * 60
    await task.fn()

    assert await stored() == {'"base prompt"', json.dumps(tools, sort_keys=True)}
    old = await reconstruct_model_request(harness.SESSION, "request-old", user_id=harness.USER)
    assert old.missing == (content_digest("retired part"),) and not old.exact
    new = await reconstruct_model_request(harness.SESSION, "request-new", user_id=harness.USER)
    assert new.missing == () and new.system == ["base prompt"] and new.tool_definitions == tools

    # Once nothing cites them for the retention period, the tool set goes too and is listed as missing.
    async with get_db_session() as db:
        await db.execute(update(ModelRequestContent).values(created_at=datetime.now(timezone.utc) - timedelta(days=32)))
    await task.fn()
    assert await stored() == set()
    new = await reconstruct_model_request(harness.SESSION, "request-new", user_id=harness.USER)
    assert set(new.missing) == {content_digest("base prompt"), content_digest(tools)} and new.tool_definitions is None
    await lease.release(session_status="idle")


async def test_a_body_a_request_cited_within_the_retention_period_is_kept(state, monkeypatch):
    """A checkpoint refreshes a body at most once a day; the prune allows for that day.

    The second request cites the body less than a day after it was stored, so its time is not
    refreshed. The prune keeps it until that request, not the first, is past the retention period.
    """
    from datetime import datetime, timedelta, timezone

    from agent.driver import reserve_run
    from cron import internal_tasks
    from session import request_checkpoint
    from session.session import create_assistant_message, create_user_message

    start = datetime.now(timezone.utc) - timedelta(days=40)
    clock = {"now": start}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(request_checkpoint, "datetime", Clock)
    lease = await reserve_run(harness.SESSION, harness.USER, run_id="run-retention-window")
    fence = (harness.SESSION, lease.run_id, lease.generation)
    user = await create_user_message(harness.SESSION, "hello", user_id=harness.USER, run_fence=fence)
    await lease.bind_trigger_message(user.id)
    tools = model_tool_definitions([{"type": "function", "function": {"name": "read", "parameters": {}}}])

    async def checkpoint(request_id):
        assistant = await create_assistant_message(harness.SESSION, user.id, model_id="openai/test",
                                                   user_id=harness.USER, run_fence=fence)
        surface = await load_canonical_model_surface(harness.SESSION, user_id=harness.USER, run_fence=fence)
        await checkpoint_model_request(
            harness.SESSION, request_id=request_id, user_id=harness.USER, run_fence=fence, model_id="openai/test",
            provider_binding_digest="a" * 64, tool_schema_digest=content_digest(tools), prompt_shape_digest="c" * 64,
            expected_event_sequence=surface.event_sequence, expected_event_digest=surface.event_digest,
            turn_id=user.id, message_id=assistant.id, record=ModelRequestRecord(
                system=["base prompt"], tool_definitions=tools, tool_choice=None, variant=None,
                prompt_cache_key="", messages=RequestMessages(first_message_id=user.id)))

    await checkpoint("request-first")
    clock["now"] = start + timedelta(hours=22)
    await checkpoint("request-second")

    monkeypatch.setattr(internal_tasks, "_tasks", {})
    internal_tasks.register_builtin_tasks()
    prune = internal_tasks._tasks["model_request_contents_prune"].fn
    # 30.5 days after the first request, 29.6 after the second: the second still rebuilds.
    clock["now"] = start + timedelta(days=30, hours=12)
    await prune()
    second = await reconstruct_model_request(harness.SESSION, "request-second", user_id=harness.USER)
    assert second.missing == () and second.system == ["base prompt"] and second.tool_definitions == tools

    # Once the second request is past the retention period too, its bodies go.
    clock["now"] = start + timedelta(days=31, hours=1)
    await prune()
    second = await reconstruct_model_request(harness.SESSION, "request-second", user_id=harness.USER)
    assert set(second.missing) == {content_digest("base prompt"), content_digest(tools)}
    await lease.release(session_status="idle")


def test_migration_creates_the_content_table_on_the_permission_head_and_drops_it(tmp_path):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect, text

    migration = importlib.import_module("db.migrations.versions.mr6d2b9e4a17_model_request_contents")
    assert migration.down_revision == "pg5e2c8a1f93"
    engine = create_engine(f"sqlite:///{tmp_path / 'model-request-contents.db'}")
    with engine.begin() as db, Operations.context(MigrationContext.configure(db)):
        db.exec_driver_sql("CREATE TABLE users (id VARCHAR(64) PRIMARY KEY)")
        migration.upgrade()
        assert {column["name"] for column in inspect(db).get_columns("model_request_contents")} == {
            "user_id", "digest", "kind", "body", "created_at"}
        assert inspect(db).get_pk_constraint("model_request_contents")["constrained_columns"] == ["user_id", "digest"]
        db.exec_driver_sql("INSERT INTO users VALUES ('u1')")
        db.exec_driver_sql("INSERT INTO model_request_contents VALUES ('u1', 'd', 'system', '\"x\"', '2026-12-08')")
        with pytest.raises(Exception, match="CHECK constraint"):
            db.exec_driver_sql("INSERT INTO model_request_contents VALUES ('u1', 'e', 'memory', '\"x\"', '2026-12-08')")
        assert db.scalar(text("SELECT count(*) FROM model_request_contents")) == 1

        migration.downgrade()
        assert "model_request_contents" not in inspect(db).get_table_names()
    engine.dispose()
