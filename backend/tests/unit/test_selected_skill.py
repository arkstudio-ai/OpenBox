"""A person's /name Skill selection is one recorded ``skill`` call (skill/selection.py).

The step that first sees the selecting input records the loader's own result
for each name before the model's request: the same render, metadata, size
limit and supersede rule as a load, kept as ordinary tool history.
"""
import json

import pytest

from models.message import TextPart
from skill.selection import selected_names
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_approvals(monkeypatch):
    # Each replay gets a new database and a fresh worker-side approval cache.
    monkeypatch.setattr("permission.permission._approved", {})
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


def _skill_parts(observed) -> list[dict]:
    return [part for message in observed["messages"] for part in message["parts"]
            if part.get("type") == "tool" and part.get("tool") == "skill"]


def _selections(observed) -> list[dict]:
    return [part for part in _skill_parts(observed) if part["call_id"].startswith("input_")]


def _messages(request) -> str:
    return str(request["body"]["messages"])


def test_only_a_persons_own_text_part_selects_skills():
    ref = {"actor_user_id": "owner", "selected_skills": ["guide", "guide", "other"]}
    human = TextPart(text="guide", origin="human", origin_ref=ref)
    assert selected_names(human, "owner") == ("guide", "other")
    assert selected_names(human, "someone-else") == ()
    assert selected_names(TextPart(text="@skill:guide"), "owner") == ()
    for update in ({"synthetic": True}, {"ignored": True}, {"origin": "task_result"}, {"origin": "unknown"},
                   {"origin_ref": {**ref, "selected_skills": "guide"}},
                   {"origin_ref": {**ref, "selected_skills": ["guide", 1]}}):
        assert selected_names(human.model_copy(update=update), "owner") == ()


@pytest.mark.parametrize("agent", ["build", "plan"])
@pytest.mark.parametrize("rule", ["allow", "deny", "ask"])
async def test_a_selection_is_recorded_once_before_the_first_request(rule, agent, state, monkeypatch, tmp_path):
    report = {"file_path": "/workspace/report.txt"}
    case = {
        "config": {"permission": {"skill": {"demo-guide": rule}}},
        "skills": {"demo-guide": "---\nname: demo-guide\ndescription: Demo guide\n---\nSELECTION_BODY_CANARY"},
        "turns": [
            {"user": "Do the work", "agent": agent, "selected_skills": ["demo-guide", "demo-guide"],
             "replies": [{"tool_calls": [{"id": "report", "name": "read", "arguments": report}]}, {"text": "Done"}],
             "tools": [{"tool": "read", "args": report, "result": {"output": "Report ready."}}]},
            {"user": "A plain mention @skill:demo-guide", "replies": [{"text": "Hi"}]},
        ],
    }
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    requests = [_messages(request) for request in observed["requests"]]
    assert len(requests) == 3
    # One call, recorded by the first step; the second step and the next turn read it as history.
    [selection] = _selections(observed)
    assert selection["input"] == {"name": "demo-guide"} and selection["status"] == "completed"
    assert all(request.count("SELECTION_BODY_CANARY") == int(rule == "allow") for request in requests)
    if rule == "allow":
        assert selection["title"] == "Loaded skill: demo-guide" and selection["metadata"]["skill_sha256"]
    elif rule == "deny":
        assert selection["metadata"]["skill_selection"] == "closed" and "unavailable" in selection["output"]
    else:
        assert selection["metadata"]["skill_selection"] == "approval"
        assert ("request approval" if agent == "build" else "require approval") in requests[0]
    assert not observed.get("permissions")
    if agent == "plan":
        assert all(t["function"]["name"] != "skill" for t in observed["requests"][0]["body"]["tools"])


@pytest.mark.parametrize("approval", ["once", "always"])
@pytest.mark.parametrize("policy", ["", "disable-model-invocation: true\n"])
async def test_an_approval_selection_hands_the_model_one_load(approval, policy, state, monkeypatch, tmp_path):
    case = {"config": {"permission": {"skill": {"guide": "ask"}}},
        "skills": {"guide": f"---\nname: guide\ndescription: A guide\n{policy}---\nAPPROVED_BODY"},
        "turns": [
            {"user": "Use the guide", "selected_skills": ["guide"], "approvals": [approval], "replies": [
                {"tool_calls": [{"id": "load_guide", "name": "skill", "arguments": {"name": "guide"}}]},
                {"text": "Done"}]},
            {"user": "Use the guide again", "selected_skills": ["guide"], "replies": [{"text": "OK"}]},
        ]}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, after_approval, next_turn = [request["body"]["messages"] for request in observed["requests"]]
    assert "request approval" in str(first) and "APPROVED_BODY" not in str(first)
    # The model's approved call loads the body the person selected, even one the model may not open itself.
    assert str(after_approval).count("APPROVED_BODY") == 1
    assert len(observed["permissions"]) == 1
    # The next turn's selection is checked again: approved always, it records the body.
    assert ("request approval" in str(next_turn[-1])) is (approval == "once")
    assert ("APPROVED_BODY" in str(next_turn[-1])) is (approval == "always")


async def test_a_model_call_outside_the_selecting_turn_gets_no_user_surface(state, monkeypatch, tmp_path):
    case = {"config": {"permission": {"skill": {"guide": "ask"}}},
        "skills": {"guide": "---\nname: guide\ndescription: A guide\ndisable-model-invocation: true\n---\nAPPROVED_BODY"},
        "turns": [
            {"user": "Use the guide", "selected_skills": ["guide"], "replies": [{"text": "Shall I?"}]},
            {"user": "Yes, go ahead", "approvals": ["once"], "replies": [
                {"tool_calls": [{"id": "load_guide", "name": "skill", "arguments": {"name": "guide"}}]},
                {"text": "Done"}]},
        ]}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    assert "APPROVED_BODY" not in json.dumps(observed["requests"], ensure_ascii=False)


async def test_a_closed_reselection_clears_the_earlier_copy(state, monkeypatch, tmp_path):
    from core.config import get_config

    original = harness.ScriptedModel.__call__

    async def revoke_after_the_first_selection(self, **kwargs):
        # The first turn's selection is recorded before its request.
        if kwargs.get("stream"):
            get_config().permission = {"skill": {"guide": "deny"}}
        return await original(self, **kwargs)

    monkeypatch.setattr(harness.ScriptedModel, "__call__", revoke_after_the_first_selection)
    case = {"skills": {"guide": "---\nname: guide\ndescription: A guide\n---\nGUIDE_BODY"},
            "turns": [
                {"user": "Use the guide", "selected_skills": ["guide"], "replies": [{"text": "Done"}]},
                {"user": "Again with the guide", "selected_skills": ["guide"], "replies": [{"text": "OK"}]},
            ]}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, second = [_messages(request) for request in observed["requests"]]
    assert first.count("GUIDE_BODY") == 1
    assert "GUIDE_BODY" not in second and "[Old tool result content cleared]" in second
    assert "Do not follow an earlier copy" in second
    loaded, closed = _selections(observed)
    assert loaded["metadata"]["skill_sha256"] and closed["status"] == "completed"
    assert closed["metadata"]["skill_selection"] == "closed" and "skill_sha256" not in closed["metadata"]


async def test_an_oversize_selection_is_bounded_like_a_load(state, monkeypatch, tmp_path):
    body = "\n".join(f"Inventory rule {index}: count every shelf twice." for index in range(3_000))
    observed = await harness.run_case({
        "skills": {"counts": f"---\nname: counts\ndescription: Inventory\n---\n{body}"},
        "turns": [{"user": "Apply it", "selected_skills": ["counts"], "replies": [{"text": "Done."}]}],
    }, monkeypatch, tmp_path / "workdir")
    [selection] = _selections(observed)
    assert selection["metadata"]["truncated"] and selection["metadata"]["skill_sha256"]
    request = _messages(observed["requests"][0])
    # Head and tail, as for any long tool result.
    assert "Inventory rule 0:" in request and "Inventory rule 1500:" not in request


async def test_compaction_without_a_selected_workflow_checkpoints_the_resumed_request_once(state, monkeypatch, tmp_path):
    observed = await harness.run_case(harness.load_case("compaction"), monkeypatch, tmp_path / "workdir")
    resumed = observed["messages"][-1]["id"]
    assert "Context was compacted" in str(observed["requests"][-1]["body"]["messages"])
    checkpoints = [e for e in observed["events"] if e["kind"] == "model.requested" and e["message"] == resumed]
    assert len(checkpoints) == 1


async def test_compaction_summarises_a_selection_like_a_load(state, monkeypatch, tmp_path):
    case = {
        "config": {"models": [{"id": "openai/gpt-6.2-sol", "context_limit": 200_000}]},
        "skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nRESUMED_WORKFLOW_BODY"},
        "turns": [
            {"user": "Process the records in this workspace. " * 20, "selected_skills": ["guide"],
             "replies": [
                 {"tool_calls": [{"id": "read_tasks", "name": "todo_read", "arguments": {}}],
                  # Past the product chat model's ~840k compaction threshold.
                  "usage": {"prompt_tokens": 850000, "completion_tokens": 20}},
                 {"text": "Records checked."},
                 {"text": "Finished."},
             ]},
            {"user": "A different task", "replies": [{"text": "OK"}]},
        ],
    }
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, summary, resumed, new_turn = [_messages(request) for request in observed["requests"]]
    assert first.count("RESUMED_WORKFLOW_BODY") == 1
    # The summary is told the Skill was in use and must be loaded again; the selection is not recorded again.
    assert "RESUMED_WORKFLOW_BODY" not in summary and "The guide skill was loaded here" in summary
    assert "Context was compacted" in resumed
    assert len(_selections(observed)) == 1


@pytest.mark.parametrize("size", [100, 500])
async def test_multistep_preparation_reuses_unchanged_host_digests(size, state, monkeypatch, tmp_path, record_property):
    import asyncio
    import hashlib
    import os
    import time
    from pathlib import Path

    from agent import loop

    from skill.providers import host

    workdir = tmp_path / "workdir"
    root = workdir / ".openbox" / "skills"
    counts = {"fingerprints": 0}
    scans = []
    hashed = 0
    start = 0
    samples = []
    original_digest = hashlib.file_digest
    phase = loop.latency_phase
    send = harness.ScriptedModel.__call__

    def count(file, *args, **kwargs):
        nonlocal hashed
        if Path(file.name).is_relative_to(tmp_path):
            hashed += 1
        return original_digest(file, *args, **kwargs)

    fingerprint = host._host_fingerprint

    def count_fingerprint(roots, **kwargs):
        if start and root in roots:
            counts["fingerprints"] += 1
        return fingerprint(roots, **kwargs)

    # Keep Python syscall instrumentation out of normal latency measurements.
    if os.environ.get("KERNEL_SKILL_FS_COUNTS") == "1":
        counts.update(scandir=0, file_stat=0)
        scandir = os.scandir
        stat = Path.stat

        def count_scandir(path="."):
            if start and isinstance(path, (str, Path)) and Path(path).is_relative_to(root):
                counts["scandir"] += 1
            return scandir(path)

        def count_stat(path, *args, **kwargs):
            if start and path.name == "SKILL.md" and path.is_relative_to(root):
                counts["file_stat"] += 1
            return stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "scandir", count_scandir)
        monkeypatch.setattr(Path, "stat", count_stat)

    def time_phase(name):
        nonlocal start
        if name == "history":
            start = time.perf_counter()
        return phase(name)

    async def on_request(self, **kwargs):
        nonlocal hashed, start
        if kwargs.get("stream"):
            samples.append((hashed, round((time.perf_counter() - start) * 1000, 1)))
            scans.append(dict(counts))
            counts.update(dict.fromkeys(counts, 0))
            hashed = start = 0
        return await send(self, **kwargs)

    monkeypatch.setattr(host, "_host_fingerprint", count_fingerprint)
    monkeypatch.setattr(hashlib, "file_digest", count)
    monkeypatch.setattr(loop, "latency_phase", time_phase)
    monkeypatch.setattr(harness.ScriptedModel, "__call__", on_request)
    turn = {"user": "Check the three inventory files.", "selected_skills": ["guide-0"], "replies": [], "tools": []}
    for index in range(3):
        args = {"file_path": f"/workspace/stock-{index}.csv"}
        turn["replies"].append({"tool_calls": [{"id": f"read-{index}", "name": "read", "arguments": args}]})
        turn["tools"].append({"tool": "read", "args": args, "result": {"output": f"Stock {index}"}})
    turn["replies"].append({"text": "Done."})
    fallback_files = 0
    for i in range(size):
        skill = workdir / ".openbox" / "skills" / f"guide-{i}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: guide-{i}\ndescription: Short\n---\nUNIQUE_INSTRUCTIONS_{i}."
                         + " Inspection procedure." * 200)
        info = skill.stat()
        if os.name != "posix" or not info.st_dev or not info.st_ino or not info.st_ctime_ns % 1_000_000:
            fallback_files += 1
    # Measure a pre-installed catalog. Fresh writes are deliberately rehashed
    # through the filesystem's clock tick; fixture setup is outside the timer.
    await asyncio.sleep(1.05)
    observed = await harness.run_case({"turns": [turn]}, monkeypatch, workdir)
    record_property("hash_reads_and_prepare_ms", str(samples))
    record_property("host_catalogue_scans", str(scans))
    # Allow a directory cache expiry on a slow worker. Only the first step
    # loads the selection; later steps read it from history.
    assert 0 < scans[0]["fingerprints"] <= 14
    assert all(0 < step["fingerprints"] <= 11 for step in scans[1:])
    assert len(observed["requests"]) == 4
    assert all(str(r["body"]["messages"]).count("UNIQUE_INSTRUCTIONS_0.") == 1 for r in observed["requests"])
    assert [reads for reads, _ in samples] == [size, fallback_files, fallback_files, fallback_files]


@pytest.mark.parametrize("rule", ["allow", "deny", "ask"])
async def test_assistant_turn_reads_selected_skill_without_exposing_loader(rule, state, monkeypatch, tmp_path):
    from agent import loop
    from agent.driver import reserve_run
    from assistant.inputs import accept_turn
    from assistant.service import ensure_main_session

    model = harness.ScriptedModel([])
    network = []
    config = harness.install_environment(monkeypatch, {
        "skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nASSISTANT_SELECTED_BODY"},
        "config": {"permission": {"skill": {"guide": rule}}},
    }, tmp_path / "assistant-workdir", model, network)
    harness.install_registry(monkeypatch, harness.ScriptedTools([]))
    main = await ensure_main_session(user_id=harness.USER, workspace_id="w1", model=config.model)
    await accept_turn(user_id=harness.USER, workspace_id="w1", main_id=main.id, client_id="select",
                      text="Use the workflow", selected_skills=["guide"])
    lease = await reserve_run(main.id, harness.USER)
    model.replies = [{"text": "Done."}]
    try:
        await loop.run_loop(main.id, harness.USER, lease=lease)
    finally:
        await lease.release(session_status="idle")
    assert len(model.requests) == 1 and not network
    request = model.requests[0]["body"]
    assert str(request["messages"]).count("ASSISTANT_SELECTED_BODY") == int(rule == "allow")
    assert all(tool["function"]["name"] != "skill" for tool in request["tools"])
    if rule == "ask":
        assert "require approval" in str(request["messages"])


async def test_a_steer_does_not_record_the_selection_again(state, monkeypatch, tmp_path):
    from agent.inbox import accept_inbox_item

    original = harness.ScriptedModel.__call__
    steered = False

    async def steer(self, **kwargs):
        nonlocal steered
        if kwargs.get("stream") and not steered:
            steered = True
            await accept_inbox_item(session_id=harness.SESSION, user_id=harness.USER, delivery="steer",
                                    prompt="Also review the appendix.", origin="human",
                                    origin_ref={"actor_user_id": harness.USER, "selected_skills": ["guide"]})
        return await original(self, **kwargs)

    monkeypatch.setattr(harness.ScriptedModel, "__call__", steer)
    report = {"file_path": "/workspace/report.txt"}
    turn = {"user": "Review the report.", "selected_skills": ["guide"],
            "replies": [{"tool_calls": [{"id": "report", "name": "read", "arguments": report}]}, {"text": "Done."}],
            "tools": [{"tool": "read", "args": report, "result": {"output": "Report ready."}}]}
    case = {"skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nSTEER_SELECTED_BODY"},
            "turns": [turn, {"user": "A new topic.", "replies": [{"text": "OK."}]}]}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, steered_request, next_turn = [_messages(request) for request in observed["requests"]]
    assert "Also review the appendix" in steered_request
    # The steer selected it again, so its step records a second copy: the newest supersedes the first.
    assert first.count("STEER_SELECTED_BODY") == 1 and steered_request.count("STEER_SELECTED_BODY") == 2
    assert len(_selections(observed)) == 2
    assert next_turn.count("STEER_SELECTED_BODY") == 2


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("project", ["", "p"])
async def test_partial_catalog_selects_only_provable_host_winners(warm, project, monkeypatch):
    from skill import selection
    from skill.provider import ScopeKey, SkillRegistry
    from tests.unit.test_skill_provider_lifecycle import MemoryProvider, candidate
    from tool.framework.tool import ToolContext

    tenant = ScopeKey(user_id="owner")
    registry = SkillRegistry(ttl_seconds=0)
    builtin = MemoryProvider("builtin", 200, [candidate("guide", ScopeKey(user_id="owner", project_id=project),
                                                        trust="host")])
    builtin.layer = "platform"
    operator = MemoryProvider("global", 600, [candidate("custom", ScopeKey(), trust="host")])
    operator.layer = "global"
    remote = MemoryProvider("personal", 100, [candidate("guide", tenant), candidate("custom", tenant)])
    remote.layer = "user"
    remote.max_scope_specificity = 1
    for source in (builtin, operator, remote):
        registry.register(source)

    ctx = ToolContext(session_id="main", user_id="owner", project_id=project)
    if warm:
        await registry.snapshot(ScopeKey(user_id="owner", project_id=project, workdir=ctx.workdir))
    remote.available = remote.complete = False
    remote.candidates.clear()
    remote.generation += 1
    monkeypatch.setattr(selection, "skill_registry_for", lambda _: registry)
    cleared = []

    async def clear(session_id, *, user_id, run_fence, tool, key):
        cleared.append(key)
        return 0

    async def allowed(*args, **kwargs):
        return None
    monkeypatch.setattr("agent.context.compaction.clear_tool_copies", clear)
    ctx._authorize_tool = allowed
    part = TextPart(text="Read", origin="human", origin_ref={"actor_user_id": "owner", "selected_skills": ["guide", "custom"]})
    (_, guide), (_, custom) = await selection.selection_calls(part, ctx)
    # The platform name is reserved, so the missing personal source cannot shadow it.
    assert "body:builtin:guide" in guide.output
    assert "body:" not in custom.output and "unavailable" in custom.output
    assert cleared == ["custom"]

    # Autonomous discovery, a guessed name and an explicit selection all use
    # the same confirmed winners when one source is offline.
    from skill.tool_catalog import attach_skill_listing
    from skill.skill_tool import skill_tool, skill_search_tool
    tools = await attach_skill_listing(
        {"skill": skill_tool, "skill_search": skill_search_tool}, None,
        scope_key=ScopeKey(user_id=ctx.user_id, project_id=project, workdir=ctx.workdir),
        skill_registry=registry, compact=True,
    )
    ctx = ToolContext(session_id="autonomous", user_id="owner", project_id=project)
    results = await tools["skill_search"].execute({"query": "guide"}, ctx)
    assert "guide" in results.output
    found = await tools["skill"].execute({"skill": "guide"}, ctx)
    assert "body:builtin:guide" in found.output
    hidden = await tools["skill_search"].execute({"query": "custom"}, ctx)
    assert hidden.metadata["count"] == 0
    denied = await tools["skill"].execute({"skill": "custom"}, ctx)
    assert "body:" not in denied.output


async def test_explicit_selection_cannot_expand_delegated_tool_authority():
    from agent.hooks import ToolHooks
    from tool.framework.tool import ToolContext

    hooks = ToolHooks("session", inherited_tool_ids=frozenset({"read"}))
    denied = await hooks.authorize_tool("skill", {"skill": "guide"}, ctx=ToolContext(),
                                        check_only=True, input_reference=True)
    assert denied.metadata["blocked"]
    assert not hooks.call_history


@pytest.mark.parametrize(("model_enabled", "user_enabled"), [(True, True), (True, False), (False, True), (False, False)])
async def test_invocation_policy_on_real_model_and_selected_workflows(model_enabled, user_enabled, state, monkeypatch, tmp_path):
    case = {
        "skills": {"policy-guide": f"---\nname: policy-guide\ndescription: SPECIAL_DISCOVERY_HINT\n"
                   f"disable-model-invocation: {str(not model_enabled).lower()}\n"
                   f"user-invocable: {str(user_enabled).lower()}\n---\nPOLICY_BODY_CANARY"},
        "turns": [
            {"user": "A plain mention of policy-guide", "replies": [
                {"tool_calls": [{"id": "guess", "name": "skill", "arguments": {"skill": "policy-guide"}}]},
                {"text": "OK"}]},
            {"user": "Apply it", "selected_skills": ["policy-guide"], "replies": [{"text": "Done"}]},
        ],
    }
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, after_tool, after_pick = [request["body"] for request in observed["requests"]]
    assert ("SPECIAL_DISCOVERY_HINT" in str(first)) == model_enabled
    assert ("POLICY_BODY_CANARY" in str(after_tool["messages"])) == model_enabled
    assert ("POLICY_BODY_CANARY" in str(after_pick["messages"][-1])) == user_enabled
