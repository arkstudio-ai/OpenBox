"""Replay every recorded session through the real agent loop and compare. Part of `make check-kernel`.

See tests/replay/harness.py for the case format, the seams and the
normalisation. To re-record after an intended change, then review it:

    cd backend && OPENBOX_REPLAY_UPDATE=1 uv run --extra test pytest tests/replay -q
    git add -N tests/replay/recordings && git diff -M tests/replay/recordings

Long texts (system prompt, tool list) live in recordings/_shared under a
content hash, so a prompt edit shows up as a rename with a line diff (-M).
To see what an agent_tuning switch would change, record with
OPENBOX_REPLAY_TUNING=<switch>[,<switch>] and discard the result afterwards:
the ordinary recordings keep switches off. The internal profile is recorded separately.
"""
import json

import pytest

from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    """Recordings are made on SQLite; a PostgreSQL run would persist the same events in another order."""
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


@pytest.mark.parametrize("profile", ["", "internal"], ids=["default", "internal"])
@pytest.mark.parametrize("name", harness.case_names())
async def test_replay(name, profile, state, monkeypatch, tmp_path):
    if profile and harness.TUNING_FROM_ENV:
        pytest.skip("custom switch experiment")
    case = harness.load_case(name)
    if profile == "internal":
        case["config"] = {**case.get("config", {}), "agent_tuning": dict.fromkeys(harness.INTERNAL_TUNING, True)}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    if not profile and not harness.TUNING_FROM_ENV and not case.get("config", {}).get("agent_tuning"):
        _assert_stable_system_message(observed["requests"])
    if harness.UPDATE:
        harness.write_recording(name, observed, profile=profile)
        return
    recorded = harness.read_recording(name, profile=profile)
    assert recorded is not None, (
        f"no recording for {name}; record it with OPENBOX_REPLAY_UPDATE=1 (see tests/replay/test_replay.py)")
    diff = harness.differences(recorded, observed)
    assert not diff, (
        f"replay of {name} differs from tests/replay/recordings/{name}. If the change is intended, "
        f"re-record with OPENBOX_REPLAY_UPDATE=1 and review the diff.\n{diff}")


def _assert_stable_system_message(requests: list[dict]) -> None:
    """With the default switches the system message heads every request's cached prefix:
    it is byte-identical across the steps of a run and across turns sent the same tools."""
    def system(request):
        return [message for message in request["body"]["messages"] if message["role"] in {"system", "developer"}]

    by_turn, by_tools = {}, {}
    for request in requests:
        tools = json.dumps(request["body"].get("tools"), sort_keys=True, ensure_ascii=False)
        for key, seen in ((request["turn"], by_turn), (tools, by_tools)):
            first = seen.setdefault(key, system(request))
            assert system(request) == first, (
                f"turn {request['turn']}: the system message changed between requests of "
                f"{'one run' if seen is by_turn else 'turns sent the same tools'}")


@pytest.mark.parametrize("switch", ["unified_base_prompt"])
async def test_a_deliberate_prompt_change_shows_up_as_a_diff(switch, state, monkeypatch, tmp_path):
    """The baseline is recorded with every agent_tuning switch off. Turning one on must
    change what the model is sent, and only that: the system prompt differs, the
    history, tools and persisted events do not."""
    if harness.UPDATE or harness.TUNING_FROM_ENV:
        pytest.skip("compares against the switches-off baseline")
    base = "multi_turn"
    case = harness.load_case(base)
    case["config"] = {**case.get("config", {}), "agent_tuning": {switch: True}}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    recorded = harness.read_recording(base)
    assert harness.differences(recorded, observed), f"turning on {switch} changed nothing the model is sent"
    assert len(observed["requests"]) == len(recorded["requests"])
    for old, new in zip(recorded["requests"], observed["requests"]):
        old_system, *old_rest = old["body"]["messages"]
        new_system, *new_rest = new["body"]["messages"]
        assert old_system["content"] != new_system["content"]
        assert old_rest == new_rest
        assert {k: v for k, v in old["body"].items() if k != "messages"} == \
            {k: v for k, v in new["body"].items() if k != "messages"}
    assert observed["events"] == recorded["events"]
    assert observed["messages"] == recorded["messages"]


@pytest.mark.parametrize("mode", ["portable", "legacy_eager"])
async def test_two_tool_kernel_calls_and_replays_without_product_catalogs(mode, state, monkeypatch, tmp_path):
    from agent.extensions import KernelExtensions, use
    from tool.builtin.read import read_tool
    from tool.builtin.write import write_tool
    from tool.framework.registry import list_tools

    class Files:
        name = "test.files"

        def tools(self):
            return [read_tool, write_tool]

    registry = KernelExtensions()
    registry.add_tool_catalog(Files())
    case = harness.load_case("single_tool")
    case["config"] = {"tool_exposure": mode}
    with use(registry):
        observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
        assert [tool.id for tool in list_tools()] == ["read", "write"]
    first, followup = (step["body"] for step in observed["requests"])
    assert {tool["function"]["name"] for tool in first["tools"]} == {"read", "write"}
    result, = [message for message in followup["messages"] if message["role"] == "tool"]
    assert "记得带幻灯片" in result["content"]
    call, = next(message["tool_calls"] for message in followup["messages"] if message.get("tool_calls"))
    assert call["function"]["name"] == "read"
    assert result["tool_call_id"] == call["id"]


async def test_each_step_builds_its_bound_tool_schemas_once(state, monkeypatch, tmp_path):
    from agent import loop
    from agent.model import tool_payload

    bind = loop.provider_tool_binding
    parameters_schema = tool_payload._parameters_schema
    send = harness.ScriptedModel.__call__
    building = None
    steps = []

    def bind_step(*args, **kwargs):
        nonlocal building
        # Catalogue eligibility has already been computed. Count the work
        # between selecting the actual dialect and the SDK receiving its body.
        building = []
        return bind(*args, **kwargs)

    def schema(tool):
        if building is not None:
            building.append(tool.id)
        return parameters_schema(tool)

    async def dispatch(self, **body):
        nonlocal building
        if building is not None:
            steps.append((building, [tool["function"]["name"] for tool in body["tools"]]))
            building = None
        return await send(self, **body)

    monkeypatch.setattr(loop, "provider_tool_binding", bind_step)
    monkeypatch.setattr(tool_payload, "_parameters_schema", schema)
    monkeypatch.setattr(harness.ScriptedModel, "__call__", dispatch)
    await harness.run_case(harness.load_case("single_tool"), monkeypatch, tmp_path / "workdir")
    assert len(steps) == 2
    for built, sent in steps:
        assert built == sent


REPAIR_TEXT = "Replay test: the review repair mode is active from the second step on."


async def test_review_policy_stays_in_the_system_role(state, monkeypatch, tmp_path):
    """Repair instructions change at step two while the history remains a stable prefix."""
    monkeypatch.setattr("assistant.review_repair.repair_mode", lambda parts: "replay" if parts else None)
    monkeypatch.setattr("assistant.review_repair.permits_tool", lambda mode, tool_id: True)
    monkeypatch.setattr("assistant.review_repair.instruction", lambda mode: REPAIR_TEXT)
    case = harness.load_case("multi_step_tools")
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    requests = [request["body"]["messages"] for request in observed["requests"]]
    assert len(requests) == 4
    systems = [messages[0] for messages in requests]
    assert all(system["role"] == "system" for system in systems)
    assert REPAIR_TEXT not in systems[0]["content"]
    assert all(REPAIR_TEXT in system["content"] for system in systems[1:])
    for before, after in zip(requests, requests[1:]):
        assert after[1:len(before)] == before[1:]
        assert all(REPAIR_TEXT not in str(message.get("content")) for message in after[1:])


async def test_the_loop_scopes_resident_tool_promotion_to_the_sessions_workspace(state, monkeypatch, tmp_path):
    """The step carries its session's workspace into the resident-tool promotion check."""
    if harness.UPDATE or harness.TUNING_FROM_ENV:
        pytest.skip("not a recording")
    from agent import loop
    from agent.tools.exposure import _promotion_enabled
    from core.config import get_config
    seen = []
    collect = loop.collect_exposure_signals

    async def spy(*args, **kwargs):
        signals = await collect(*args, **kwargs)
        seen.append(signals)
        return signals

    monkeypatch.setattr(loop, "collect_exposure_signals", spy)
    case = harness.load_case("single_tool")
    case["config"] = {**case.get("config", {}), "agent_tuning": {
        "resident_tool_promotion": True, "workspaces": ["w1"]}}
    await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    assert seen and {signals.workspace_id for signals in seen} == {"w1"}
    assert all(_promotion_enabled(signals) for signals in seen)
    get_config().agent_tuning.workspaces = ["w_other"]
    assert not any(_promotion_enabled(signals) for signals in seen)


async def test_a_call_that_leaves_the_script_fails_the_case(state, monkeypatch, tmp_path):
    """When the loop's tool call no longer matches the script, the case fails with that call named."""
    if harness.UPDATE:
        pytest.skip("not a recording")
    case = harness.load_case("single_tool")
    case["turns"][0]["tools"][0]["args"] = {"file_path": "/workspace/other.txt"}
    with pytest.raises(harness.ScriptMismatch, match=r"read\(\{\"file_path\": \"/workspace/notes.txt\"\}\)"):
        await harness.run_case(case, monkeypatch, tmp_path / "workdir")


@pytest.mark.parametrize("estimator", ["request-v1/o200k_base-v1", "request-v1/utf8-proxy-v1"])
def test_only_persisted_message_usage_normalises_local_estimates(tmp_path, estimator):
    normalise = harness.Normaliser(tmp_path)
    # These same field names are valid application data in a tool schema, result or reply.
    anchor = {"message_count": 2, "estimated_tokens": 1357, "estimator": estimator}
    tokens = {"input": 1800, "input_anchor": anchor}
    message = {"tokens": tokens, "structured": {"tokens": tokens}}
    row = normalise.event({"kind": "message.updated", "payload": {"message": message}})
    persisted = row["payload"]["message"]
    assert persisted["tokens"] == {"input": 1800, "input_anchor": {
        "message_count": 2, "estimated_tokens": "<estimate>", "estimator": "<estimator>",
    }}
    assert persisted["structured"]["tokens"] == tokens
    tool_event = {"kind": "part.updated", "payload": {"part": {"data": {"tokens": tokens}}}}
    assert normalise.event(tool_event) == tool_event

    body = {"messages": [{"role": "tool", "content": {"tokens": tokens}}],
            "tools": [{"type": "function", "function": {"name": "inspect", "parameters": {
                "type": "object", "properties": {"input_anchor": {"type": "object", "default": anchor}},
            }}}]}
    assert normalise.request(body) == body


def test_prune_shared_after_update():
    """Runs last in the module: drop shared texts that no recording refers to."""
    if harness.UPDATE:
        harness.prune_shared()
