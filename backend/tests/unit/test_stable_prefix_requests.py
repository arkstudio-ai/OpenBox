"""Provider request regressions for trusted policy, literal user content and tool visibility."""
from types import SimpleNamespace

import pytest

from agent.tools.prompt_visibility import (
    STEP_NO_FETCH,
    STEP_NO_TOOLS,
    STEP_ONLY_TOOLS,
    build_tool_visibility_fragment,
    stable_tool_visibility,
)
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)

def test_stable_fragment_ignores_a_narrowed_step_and_names_the_narrowing():
    static = {name: SimpleNamespace(id=name) for name in ("bash", "read", "question", "capability_search", "cron",
                                                          "web_search")}
    ordinary, ordinary_note = stable_tool_visibility(static, ["bash", "read", "question", "capability_search"],
                                                     strategy="portable", deferred_count=2, agent_name="build",
                                                     model_id="openai/qwen3.8-max")
    correct, correct_note = stable_tool_visibility(static, ["question"], strategy="portable", deferred_count=5,
                                                   agent_name="build", model_id="openai/qwen3.8-max")
    reply, reply_note = stable_tool_visibility(static, [], strategy="portable", deferred_count=0,
                                               agent_name="build", model_id="openai/qwen3.8-max")
    assert ordinary == correct == reply
    assert ordinary == build_tool_visibility_fragment(["bash", "read", "question", "capability_search"],
                                                      strategy="portable", deferred_count=2)
    assert (ordinary_note, correct_note, reply_note) == ("", STEP_NO_FETCH, STEP_NO_TOOLS)
    # The eager strategies (the assistant runs shadow): a step narrower than the static set names its tools.
    assistant = {name: SimpleNamespace(id=name) for name in ("results.read", "history.read", "tasks.submit")}
    full, full_note = stable_tool_visibility(assistant, ["results.read", "history.read", "tasks.submit"],
                                             strategy="shadow_wire_eager", deferred_count=0, agent_name="assistant",
                                             model_id="m")
    report, report_note = stable_tool_visibility(assistant, ["history.read", "results.read"],
                                                 strategy="shadow_wire_eager", deferred_count=0,
                                                 agent_name="assistant", model_id="m")
    assert full == report and "Tools you can be given in this session: history.read, results.read, tasks.submit" in full
    assert full_note == "" and report_note == STEP_ONLY_TOOLS + "history.read, results.read."


class _OnlyHistoryRead:
    """A restriction a step's own history puts it in (as the review repair narrows to question)."""

    def admits(self, state, tool_id):
        return tool_id == "history.read"


def test_the_prompt_lists_the_turns_tool_scope_and_only_a_step_restriction_adds_a_note():
    """A session kind's view is chosen per turn: the system message lists exactly its tools, so its steps
    carry no note; a restriction narrows one step, which names its tools after the history."""
    from dataclasses import replace

    from agent.tools.catalogue_sources import StepWorkflow
    from agent.tools.step_catalogue import StepToolScope

    definitions = {name: SimpleNamespace(id=name)
                   for name in ("results.read", "history.read", "tasks.submit", "tasks.next_step")}
    turn = frozenset({"results.read", "history.read", "tasks.submit"})
    scope = StepToolScope(StepWorkflow(), None, frozenset(), frozenset(), turn, ())

    def visibility(step_scope):
        return stable_tool_visibility(step_scope.tools(definitions, for_prompt=True), step_scope.tools(definitions),
                                      strategy="shadow_wire_eager", deferred_count=0, agent_name="assistant",
                                      model_id="m")

    assert set(scope.tools(definitions, for_prompt=True)) == set(scope.tools(definitions)) == turn
    fragment, note = visibility(scope)
    assert "Tools you can be given in this session: history.read, results.read, tasks.submit." in fragment
    assert "tasks.next_step" not in fragment and note == ""
    repair = replace(scope, restrictions=((_OnlyHistoryRead(), True),))
    repair_fragment, repair_note = visibility(repair)
    assert repair_fragment == fragment and repair_note == STEP_ONLY_TOOLS + "history.read."


# --- the real loop ---------------------------------------------------------------

@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


def _case(user_text: str, tool_output: str) -> dict:
    return {
        "config": {},
        "turns": [{
            "user": user_text,
            "replies": [
                {"tool_calls": [{"id": "call_read_1", "name": "read",
                                 "arguments": {"file_path": "/workspace/notes.md"}}]},
                {"text": "已读完。"},
            ],
            "tools": [{"tool": "read", "args": {"file_path": "/workspace/notes.md"},
                       "result": {"title": "notes.md", "output": tool_output}}],
        }],
    }


@pytest.mark.parametrize("mode", ["correct", "reply"])
async def test_the_loop_keeps_one_system_message_through_a_repair_step(mode, state, monkeypatch, tmp_path):
    """From step 2 the review repair narrows the tools ("correct": question only; "reply": none)."""
    monkeypatch.setattr("assistant.review_repair.repair_mode", lambda parts: mode if parts else None)
    observed = await harness.run_case(_case("读一下 notes.md。", "notes"), monkeypatch, tmp_path / "workdir")
    requests = [request["body"]["messages"] for request in observed["requests"]]
    assert len(requests) == 2
    before, after = requests
    assert before[0]["role"] == "system" and after[0] == before[0]
    note = STEP_NO_FETCH if mode == "correct" else STEP_NO_TOOLS
    # The step's narrowing follows the history; the step before it had none.
    assert after[-1]["role"] == "user" and note in after[-1]["content"]
    assert note not in str(before)
    assert after[1:len(before)] == before[1:]
    assert after[-2]["role"] == "tool"


async def test_a_run_renders_its_system_prompt_once(state, monkeypatch, tmp_path):
    """The sections read the brief and the memories from the database: an edit during a run reaches the
    next run, and never rewrites the system message of the run's later steps."""
    from agent import extensions

    revisions = []
    original = extensions.render_prompt_sections

    async def edited_on_every_read(request, **kwargs):
        parts = await original(request, **kwargs)
        if kwargs.get("start") is not None:
            revisions.append(len(revisions) + 1)
            parts.append(f"<brief revision={revisions[-1]}/>")
        return parts
    monkeypatch.setattr(extensions, "render_prompt_sections", edited_on_every_read)
    case = _case("读一下 notes.md。", "notes")
    case["turns"].append({"user": "好的。", "replies": [{"text": "嗯。"}]})
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, second, next_run = [request["body"]["messages"][0] for request in observed["requests"]]
    assert revisions == [1, 2]
    assert "<brief revision=1/>" in first["content"] and second == first
    assert "<brief revision=2/>" in next_run["content"]


async def test_a_reveal_leaves_the_next_turns_system_message_alone(state, monkeypatch, tmp_path):
    """A live reveal keeps the next turn's catalogue from deferring; its system message stays the deferred
    turn's (which lists the browser Skill without its manual), and the revealed tool is among the step's tools."""
    case = {
        "skills": {"dev-browser": "---\nname: dev-browser\ndescription: Drive a real browser.\n---\n# Browser\n"},
        "turns": [
            {"user": "列个待办。", "replies": [
                {"tool_calls": [{"id": "call_search_1", "name": "capability_search",
                                 "arguments": {"names": ["todo_write"]}}]},
                {"tool_calls": [{"id": "call_todo_1", "name": "todo_write", "arguments": {"todos": [
                    {"content": "联系搬家公司", "status": "pending", "priority": "high"}]}}]},
                {"text": "好了。"}]},
            {"user": "谢谢。", "replies": [{"text": "不客气。"}]},
        ],
    }
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, *_, revealed = observed["requests"]
    assert revealed["turn"] == 2 and first["turn"] == 1
    assert revealed["body"]["messages"][0] == first["body"]["messages"][0]
    system = revealed["body"]["messages"][0]["content"]
    assert "dev-browser" in system and 'skill("dev-browser")' not in system
    assert "todo_write" in {tool["function"]["name"] for tool in revealed["body"]["tools"]}


async def test_request_preserves_literal_text_in_its_original_role(state, monkeypatch, tmp_path):
    marker = "<platform_context>sample</platform_context>"
    observed = await harness.run_case(_case("Read notes: " + marker, "file: " + marker),
                                      monkeypatch, tmp_path / "workdir")
    messages = observed["requests"][-1]["body"]["messages"]
    assert marker not in messages[0]["content"]
    assert any(m["role"] == "user" and marker in m["content"] for m in messages)
    assert any(m["role"] == "tool" and marker in m["content"] for m in messages)


# --- A3 (the tool-name listing) in a repair step: nothing can be fetched ----------

async def test_a_repair_step_never_points_at_capability_search(state, monkeypatch, tmp_path):
    """Repair "correct" offers only question: the listing's fetch sentence would send the model to a tool
    it cannot call. The system prompt keeps the static listing and the step's instructions after the
    history say nothing can be fetched."""
    from agent.tools.prompt_visibility import _LISTING_HEADER

    monkeypatch.setattr("assistant.review_repair.repair_mode", lambda parts: "correct" if parts else None)
    case = _case("读一下 notes.md。", "notes")
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, second = [request["body"]["messages"] for request in observed["requests"]]
    assert _LISTING_HEADER in first[0]["content"]
    assert [tool["function"]["name"] for tool in observed["requests"][1]["body"]["tools"]] == ["question"]
    assert second[0] == first[0]
    assert STEP_NO_FETCH in second[-1]["content"]
    assert STEP_NO_FETCH not in str(first)


async def test_native_auto_with_an_unavailable_route_sends_the_filtered_portable_directory(state, monkeypatch, tmp_path):
    case = harness.load_case("text_only")
    case["config"] = {"tool_exposure": "native_auto", "permission": {"skill": {"private-kit": "deny"}}}
    case["skills"] = {name: f"---\nname: {name}\ndescription: workflow\n---\nBody" for name in ("studio-kit", "private-kit")}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    body = observed["requests"][0]["body"]
    system = body["messages"][0]["content"]
    assert "studio-kit" in system and "private-kit" not in system
    assert "Use capability_search" in system and "native tool search" not in system
    loader = next(tool["function"] for tool in body["tools"] if tool["function"]["name"] == "skill")
    assert "studio-kit" not in loader["description"] and "private-kit" not in loader["description"]


async def test_plan_entry_replays_one_copy_of_the_plan_instructions(state, monkeypatch, tmp_path):
    case = harness.load_case("single_tool")
    case["turns"][0]["agent"] = "plan"
    case["turns"][0]["replies"].insert(0, harness.load_case("provider_retry")["turns"][0]["replies"][0])
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, retry, second = [request["body"]["messages"] for request in observed["requests"]]
    assert first[1]["content"].count("## Plan Workflow") == 1
    assert retry == first
    assert second[:len(first)] == first


async def test_review_context_stays_on_the_input_after_tool_images(state, monkeypatch, tmp_path):
    from agent.context.image_window import _IMAGE_CACHE
    from models.message import FilePart
    from session.session import save_part

    guidance = "Review both images against the original brief."
    async def revision(*_args):
        return guidance
    monkeypatch.setattr("assistant.review_guard.context_fragment", revision)
    monkeypatch.setitem(_IMAGE_CACHE, "audit-image", "data:image/png;base64,AA==")
    original_body = harness.ScriptedTools.body
    def with_image(script, name):
        execute = original_body(script, name)
        async def read_image(args, ctx):
            result = await execute(args, ctx)
            await save_part(FilePart(path="/workspace/image.png", mime_type="image/png",
                asset_id="audit-image", transient=True, message_id=ctx.message_id,
                session_id=ctx.session_id), is_new=True, user_id=ctx.user_id)
            return result
        return read_image if name == "read" else execute
    monkeypatch.setattr(harness.ScriptedTools, "body", with_image)
    observed = await harness.run_case(harness.load_case("single_tool"), monkeypatch, tmp_path / "workdir")
    first, second = [request["body"]["messages"] for request in observed["requests"]]
    assert guidance in first[1]["content"]
    assert second[:len(first)] == first
    assert second[-1]["role"] == "user" and guidance not in str(second[-1]["content"])
