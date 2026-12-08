"""Explicit Skill selection crosses the same turn, provider and permission boundaries as loading a tool."""
import json

import pytest

from models.message import MessageWithParts, TextPart
from skill.selection import SelectedSkillProjection
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_approvals(monkeypatch):
    # Each replay gets a new database and a fresh worker-side approval cache:
    # account-wide grants and the grants remembered per project.
    monkeypatch.setattr("permission.permission._approved", {})
    monkeypatch.setattr("permission.permission._project_approved", {})


def test_only_the_current_human_text_part_selects_a_workflow():
    selected = {"actor_user_id": "owner", "selected_skills": ["guide"]}
    human = TextPart(text="guide", origin="human", origin_ref=selected)
    user = MessageWithParts(id="user-1", session_id="session", role="user", parts=[human])
    plugin = SelectedSkillProjection()
    assert plugin.needs_refresh([user])
    assert not plugin.needs_refresh([user, user.model_copy(update={"parts": [TextPart(text="@skill:guide")]})])
    for update in ({"synthetic": True}, {"ignored": True}, {"origin": "task_result"}, {"origin": "unknown"}):
        assert not plugin.needs_refresh([user.model_copy(update={"parts": [human.model_copy(update=update)]})])
    assert not plugin.needs_refresh([user.model_copy(update={"role": "assistant"})])


@pytest.mark.parametrize("agent", ["build", "plan"])
@pytest.mark.parametrize("rule", ["allow", "deny", "ask"])
async def test_selected_workflow_in_the_first_provider_request_only_when_authorized(rule, agent, state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    case = {
        "skills": {"demo-guide": "---\nname: demo-guide\ndescription: Demo guide\n---\nSELECTION_BODY_CANARY"},
        "turns": [
            {"user": "Do the work", "agent": agent, "selected_skills": ["demo-guide", "demo-guide"],
             "replies": [{"text": "Done"}]},
            {"user": "A plain mention @skill:demo-guide", "replies": [{"text": "Hi"}]},
        ],
    }
    case["config"] = {"permission": {"skill": {"demo-guide": rule}}}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, next_turn = [str(request["body"]["messages"]) for request in observed["requests"]]
    assert first.count("SELECTION_BODY_CANARY") == int(rule == "allow")
    assert "SELECTION_BODY_CANARY" not in next_turn
    encoded = json.dumps(observed["messages"])
    assert "SELECTION_BODY_CANARY" not in encoded
    assert ("selected_skill_versions" in encoded) is (rule == "allow")
    assert not observed.get("permissions")
    if rule == "allow":
        from session.agent_event_log import load_canonical_model_surface
        surface = await load_canonical_model_surface(harness.SESSION, user_id=harness.USER)
        identity = surface.messages[0].parts[0].origin_ref["selected_skill_versions"]["demo-guide"]
        assert identity.startswith("v2:") and len(identity.removeprefix("v2:")) == 64
    if rule == "ask":
        assert ("request approval" if agent == "build" else "require approval") in first
    if agent == "plan":
        assert all(t["function"]["name"] != "skill" for t in observed["requests"][0]["body"]["tools"])


@pytest.mark.parametrize("approval", ["once", "always"])
@pytest.mark.parametrize("policy", ["", "disable-model-invocation: true\n"])
async def test_selected_workflow_keeps_its_approved_body_once_per_request(approval, policy, state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    case = {"config": {"permission": {"skill": {"guide": "ask"}}},
        "skills": {"guide": f"---\nname: guide\ndescription: A guide\n{policy}---\nAPPROVED_BODY"},
        "turns": [
            {"user": "Use the guide", "selected_skills": ["guide"], "approvals": [approval], "replies": [
                {"tool_calls": [{"id": "load_guide", "name": "skill", "arguments": {"skill": "guide"}}]},
                {"text": "Done"}]},
            {"user": "Use the guide again", "selected_skills": ["guide"], "replies": [{"text": "OK"}]},
        ]}
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, after_approval, next_turn = [request["body"]["messages"] for request in observed["requests"]]
    assert "request approval" in str(first) and "APPROVED_BODY" not in str(first)
    assert str(after_approval).count("APPROVED_BODY") == 1 and "request approval" not in str(after_approval)
    assert ("request approval" in str(next_turn[-1])) is (approval == "once")
    assert ("APPROVED_BODY" in str(next_turn[-1])) is (approval == "always")
    assert len(observed["permissions"]) == 1


async def test_final_projection_rechecks_the_actual_skill_and_authority(monkeypatch):
    from dataclasses import replace

    from agent.extensions import plugin_state
    from skill import selection as module
    from skill.provider import ScopeKey, SkillRegistry
    from tests.unit.test_skill_provider_lifecycle import MemoryProvider, candidate
    from tool.framework.tool import ToolContext, ToolResult

    registry = SkillRegistry(ttl_seconds=0)
    owner = MemoryProvider("remote", 1, [candidate("guide", ScopeKey())])
    registry.register(owner)
    monkeypatch.setattr(module, "skill_registry_for", lambda _: registry)
    original_load = owner.load
    content = "Original private instructions"

    async def load(*args, **kwargs):
        original = await original_load(*args, **kwargs)
        return replace(original, content=content)
    monkeypatch.setattr(owner, "load", load)

    part = TextPart(text="Apply", origin="human", origin_ref={"actor_user_id": "owner", "selected_skills": ["guide"]})
    message = MessageWithParts(id="input", role="user", session_id="session", parts=[part])
    async def pin(ctx, part, pins):
        part.origin_ref["selected_skill_versions"] = pins
    monkeypatch.setattr(module, "_pin", pin)
    permitted = True
    async def authorize(tool, args, *, ctx, check_only, input_reference):
        assert check_only and input_reference
        return None if permitted else ToolResult(title="Denied", output="Denied", metadata={"blocked": True})
    ctx = ToolContext(session_id="session", user_id="owner", available_tools=frozenset({"skill"}), _authorize_tool=authorize)
    projection = SelectedSkillProjection()

    async def body():
        result = await projection.project([message], ctx=ctx)
        return result[0].parts[-1].text

    assert content in await body()
    assert "guide" in plugin_state(ctx, "skill.selected")
    from skill.skill_tool import SkillArgs, render_skill
    snap = await registry.snapshot(ScopeKey(user_id="owner", workdir=ctx.workdir))
    definition = await registry.load(snap, "guide")
    assert (await render_skill(definition, SkillArgs(skill="guide"), ctx, snapshot=snap)).metadata["skill_unchanged"]

    # Two human steers claimed together can select the same workflow. Pin each input,
    # render the body only once, and keep the original unrestricted message unchanged.
    batch = [message.model_copy(update={"id": message_id, "parts": [part.model_copy(update={
        "origin_ref": {**part.origin_ref, "input_batch_id": "last", "inbox_id": message_id}
    })]}) for message_id in ("first", "last")]
    projected = await projection.project(batch, ctx=ctx)
    assert sum(item.text.count(content) for msg in projected for item in msg.parts) == 1

    # A mutable permission decision cannot be reused even within a single frozen step.
    permitted = False
    assert content not in await body()
    assert not plugin_state(ctx, "skill.selected")
    permitted = True
    assert content in await body()
    # Changing another entry refreshes discovery but leaves this selection active.
    owner.candidates.append(candidate("another", ScopeKey()))
    owner.generation += 1
    assert content in await body()
    previous_candidate = owner.candidates[0]
    owner.candidates[0] = replace(previous_candidate, stable_id="replacement")
    owner.generation += 1
    assert content not in await body()
    owner.candidates[0] = previous_candidate
    owner.generation += 1
    assert content in await body()

    # Historical, unversioned identities can upgrade only while the original
    # content, source and old scope-wide revision are still provable.
    from skill.selection import _version_digest
    legacy_pin = _version_digest([owner.id, previous_candidate.stable_id, "r1", content])
    part.origin_ref["selected_skill_versions"] = {"guide": legacy_pin}
    assert content not in await body()
    legacy_pin = _version_digest([owner.id, previous_candidate.stable_id, f"r{owner.generation}", content])
    part.origin_ref["selected_skill_versions"] = {"guide": legacy_pin}
    assert content in await body()
    assert part.origin_ref["selected_skill_versions"]["guide"].startswith("v2:")

    # At the same provider revision the body itself changed.
    content = "Different instructions"
    assert content not in await body()
    assert not plugin_state(ctx, "skill.selected")
    content = "Original private instructions"
    assert content in await body()
    # The model can lose the tool while the user retains permission to select instructions.
    ctx.available_tools = frozenset()
    assert content in await body()
    ctx.available_tools = frozenset({"skill"})
    assert content in await body()
    await projection.project([message.model_copy(update={"parts": [TextPart(text="retracted")]})], ctx=ctx)
    assert not plugin_state(ctx, "skill.selected")

    owner.available = False
    async def unavailable(*args, **kwargs):
        raise ConnectionError("offline")
    monkeypatch.setattr(owner, "load", unavailable)
    assert content not in await body()
    assert not plugin_state(ctx, "skill.selected")


async def test_compaction_without_a_selected_workflow_checkpoints_the_resumed_request_once(state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    observed = await harness.run_case(harness.load_case("compaction"), monkeypatch, tmp_path / "workdir")
    resumed = observed["messages"][-1]["id"]
    assert "Context was compacted" in str(observed["requests"][-1]["body"]["messages"])
    checkpoints = [e for e in observed["events"] if e["kind"] == "model.requested" and e["message"] == resumed]
    assert len(checkpoints) == 1


async def test_compaction_resumes_only_its_original_selected_workflow(state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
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
    first, summary, resumed, new_turn = [str(request["body"]["messages"]) for request in observed["requests"]]
    assert first.count("RESUMED_WORKFLOW_BODY") == resumed.count("RESUMED_WORKFLOW_BODY") == 1
    assert "Context was compacted" in resumed
    assert "Process the records in this workspace." not in resumed
    assert "RESUMED_WORKFLOW_BODY" not in summary and "RESUMED_WORKFLOW_BODY" not in new_turn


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
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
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
    # Allow a directory cache expiry on a slow worker. Repeating both revision
    # guards on every selected load breaches this budget (19 cold / 14 warm).
    assert 0 < scans[0]["fingerprints"] <= 14
    assert all(0 < step["fingerprints"] <= 11 for step in scans[1:])
    assert len(observed["requests"]) == 4
    assert all("UNIQUE_INSTRUCTIONS_0." in str(r["body"]["messages"]) for r in observed["requests"])
    assert [reads for reads, _ in samples] == [size, fallback_files, fallback_files, fallback_files]


async def test_pin_detects_changed_inline_reference_and_new_same_name_winner(monkeypatch, tmp_path):
    from skill import selection, skill_tool
    from skill.providers import host
    from skill.provider import HostFilesystemSkillProvider, SkillRegistry
    from tool.framework.tool import ToolContext, ToolResult

    root = tmp_path / ".openbox" / "skills"
    directory = root / "guide"
    reference = directory / "references" / "details.md"
    reference.parent.mkdir(parents=True)
    reference.write_text("Original reference")
    markdown = "---\nname: guide\ninline-references: [details.md]\n---\nAn honest guide."
    (directory / "SKILL.md").write_text(markdown)
    # Treat this fixture as a built-in so the real renderer reads its references.
    monkeypatch.setattr(skill_tool, "__file__", str(tmp_path / "skill" / "skill_tool.py"))
    installed = (directory / "SKILL.md").stat().st_ctime_ns
    monkeypatch.setattr(host.time, "time_ns", lambda: installed + 10_000_000_000)
    registry = SkillRegistry()
    registry.register(HostFilesystemSkillProvider("builtin", 20, roots=[root]))
    monkeypatch.setattr(selection, "skill_registry_for", lambda _: registry)
    async def save(ctx, part, pins):
        part.origin_ref["selected_skill_versions"] = pins
    monkeypatch.setattr(selection, "_pin", save)
    allowed = True
    async def allow(*args, **kwargs):
        if not allowed:
            return ToolResult(title="Denied", output="Denied", metadata={"blocked": True})
    ctx = ToolContext(session_id="session", run_id="run", run_generation=1, user_id="owner", available_tools=frozenset({"skill"}), _authorize_tool=allow)
    user = MessageWithParts(id="input", session_id="session", role="user", parts=[TextPart(
        text="Go", origin="human", origin_ref={"actor_user_id": "owner", "selected_skills": ["guide"]})])
    projection = SelectedSkillProjection()
    async def project():
        return (await projection.project([user], ctx=ctx))[0].parts[-1].text

    original = await project()
    assert "Original reference" in original
    output = directory / "run-output.txt"
    output.write_text("work file")
    assert await project() == original
    output.unlink()
    allowed = False
    denied = await project()
    assert "Original reference" not in denied and "An honest guide" not in denied
    allowed = True
    assert "Original reference" in await project()
    reference.write_text("Changed reference")
    assert "unavailable" in await project()
    reference.write_text("Original reference")
    assert "Original reference" in await project()
    registry.register(HostFilesystemSkillProvider("new-winner", 10, roots=[root]))
    assert "unavailable" in await project()


@pytest.mark.parametrize("agent", ["build", "plan"])
async def test_oversize_selected_bodies_end_turn_before_any_model_or_summary(agent, state, monkeypatch, tmp_path):
    from core.config import ModelConfig, PRODUCT_CHAT_MODEL
    from session.session import update_session

    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    original_config = harness.build_config

    def limited_config(case):
        config = original_config(case)
        config.models = [ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=40_000, max_tokens=2_000)]
        return config
    monkeypatch.setattr(harness, "build_config", limited_config)
    if agent == "plan":
        await update_session(harness.SESSION, user_id=harness.USER, agent=agent)
    names = ["counts", "locations", "suppliers"]
    skills = {name: f"---\nname: {name}\ndescription: Inventory\n---\n" + "盘点" * 5_500 for name in names}
    observed = await harness.run_case({"skills": skills, "turns": [
        {"user": "Apply these workflows", "agent": agent, "selected_skills": names},
        {"user": "Use just one", "agent": agent, "selected_skills": [names[0]], "replies": [{"text": "Done."}]},
    ]}, monkeypatch, tmp_path / "workdir")
    assert [request["turn"] for request in observed["requests"]] == [2]
    assert "盘点" in str(observed["requests"][0]["body"]["messages"])
    assert not any(part.get("type") == "compaction" for message in observed["messages"] for part in message["parts"])
    error = next(message["error"] for message in observed["messages"] if message.get("error"))
    assert error["code"] == "SELECTED_SKILLS_TOO_LARGE"
    assert all(name in error["message"] for name in names)
    assert "盘点" not in error["message"]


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


@pytest.mark.parametrize(("revoke", "compact"), [(False, False), (True, False), (False, True)])
async def test_steer_revalidates_selected_body_until_next_turn(revoke, compact, state, monkeypatch, tmp_path):
    from agent.inbox import accept_inbox_item

    original = harness.ScriptedModel.__call__
    steered = False

    async def steer(self, **kwargs):
        nonlocal steered
        if compact:
            from agent.context.compaction import CHUNK_SUMMARY_PROMPT
            if any(CHUNK_SUMMARY_PROMPT in str(m.get("content")) for m in kwargs.get("messages", ())):
                self.replies.insert(0, {"text": "Appendix chunk reviewed."})
        if kwargs.get("stream") and not steered:
            steered = True
            if revoke:
                from core.config import get_config
                get_config().permission = {"skill": {"guide": "deny"}}
            await accept_inbox_item(session_id=harness.SESSION, user_id=harness.USER, delivery="steer",
                                    prompt="Also review the appendix.", origin="human",
                                    origin_ref={"actor_user_id": harness.USER})
        return await original(self, **kwargs)

    monkeypatch.setattr(harness.ScriptedModel, "__call__", steer)
    report = {"file_path": "/workspace/report.txt"}
    turn = {"user": "Review the report.", "selected_skills": ["guide"],
            "replies": [{"tool_calls": [{"id": "report", "name": "read", "arguments": report}]}, {"text": "Done."}],
            "tools": [{"tool": "read", "args": report, "result": {"output": "Report ready."}}]}
    case = {"skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nSTEER_SELECTED_BODY"},
            "turns": [turn, {"user": "A new topic.", "replies": [{"text": "OK."}]}]}
    if compact:
        from core.config import ModelConfig, PRODUCT_CHAT_MODEL
        build_config = harness.build_config
        def small_window(case):
            config = build_config(case)
            config.models = [ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=22_000, max_tokens=2_000)]
            config.compaction.prune = False
            return config
        monkeypatch.setattr(harness, "build_config", small_window)
        appendix = {"file_path": "/workspace/appendix.txt"}
        turn["replies"][1:1] = [
            {"tool_calls": [{"id": "appendix", "name": "read", "arguments": appendix}]},
            {"text": "Report and appendix reviewed."},
        ]
        turn["tools"].append({"tool": "read", "args": appendix, "result": {"output": "Appendix data. " * 3_100}})
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    first, steered_request, *continuations, next_turn = [str(req["body"]["messages"]) for req in observed["requests"]]
    if compact:
        *summaries, resumed = continuations
        assert summaries and all("STEER_SELECTED_BODY" not in chunk for chunk in summaries)
        assert resumed.count("STEER_SELECTED_BODY") == 1 and "Context was compacted" in resumed
    else:
        assert not continuations
    assert "Also review the appendix" in steered_request
    assert first.count("STEER_SELECTED_BODY") == 1
    assert steered_request.count("STEER_SELECTED_BODY") == int(not revoke)
    assert "STEER_SELECTED_BODY" not in next_turn
    assert "STEER_SELECTED_BODY" not in json.dumps(observed["messages"])


@pytest.mark.parametrize("precedence", ["unified", "legacy"])
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("project", ["", "p"])
async def test_partial_catalog_selects_only_provable_host_winners(precedence, warm, project, monkeypatch):
    from skill import selection
    from skill.provider import ScopeKey, SkillRegistry
    from tests.unit.test_skill_provider_lifecycle import MemoryProvider, candidate
    from tool.framework.tool import ToolContext

    tenant = ScopeKey(user_id="owner")
    registry = SkillRegistry(ttl_seconds=0, fallback_provider_ids=("builtin", "global"))
    builtin = MemoryProvider("builtin", 200, [candidate("guide", ScopeKey(user_id="owner", project_id=project))])
    builtin.layer = "platform"
    operator = MemoryProvider("global", 600, [candidate("custom", ScopeKey())])
    operator.layer = "global"
    remote = MemoryProvider("personal", 100, [candidate("guide", tenant), candidate("custom", tenant)])
    remote.layer = "user"
    remote.max_scope_specificity = 1
    for source in (builtin, operator, remote):
        registry.register(source)

    ctx = ToolContext(session_id="main", user_id="owner", project_id=project)
    if warm:
        await registry.snapshot(ScopeKey(user_id="owner", project_id=project, workdir=ctx.workdir), precedence=precedence)
    remote.available = remote.complete = False
    remote.candidates.clear()
    remote.generation += 1
    monkeypatch.setattr(selection, "skill_registry_for", lambda _: registry)
    monkeypatch.setattr("skill.precedence.precedence_for", lambda _: precedence)
    async def pin(ctx, part, pins):
        part.origin_ref["selected_skill_versions"] = pins
    monkeypatch.setattr(selection, "_pin", pin)
    async def allowed(*args, **kwargs):
        return None
    ctx._authorize_tool = allowed
    part = TextPart(text="Read", origin="human", origin_ref={"actor_user_id": "owner", "selected_skills": ["guide", "custom"]})
    user = MessageWithParts(id="input", session_id="main", role="user", parts=[part])
    projected = await SelectedSkillProjection().project([user], ctx=ctx)
    text = projected[0].parts[-1].text
    # Unified reserves the platform name. In legacy a project-scoped copy wins,
    # but a user-scoped built-in could be shadowed by the missing personal source.
    assert ("body:builtin:guide" in text) is (precedence == "unified" or bool(project))
    assert "body:global:custom" not in text and "body:personal:" not in text
    assert "custom" in text and "unavailable" in text

    # Autonomous discovery, a guessed name and an explicit selection all use
    # the same confirmed winners when one source is offline.
    from skill.tool_catalog import attach_skill_listing
    from skill.skill_tool import skill_tool, skill_search_tool
    tools = await attach_skill_listing(
        {"skill": skill_tool, "skill_search": skill_search_tool}, None,
        scope_key=ScopeKey(user_id=ctx.user_id, project_id=project, workdir=ctx.workdir),
        skill_registry=registry, compact=True,
    )
    if precedence == "unified" or project:
        ctx = ToolContext(session_id="autonomous", user_id="owner", project_id=project)
        results = await tools["skill_search"].execute({"query": "guide"}, ctx)
        assert "guide" in results.output
        found = await tools["skill"].execute({"skill": "guide"}, ctx)
        assert "body:builtin:guide" in found.output
        hidden = await tools["skill_search"].execute({"query": "custom"}, ctx)
        assert hidden.metadata["count"] == 0
        denied = await tools["skill"].execute({"skill": "custom"}, ctx)
        assert "body:" not in denied.output
    else:
        assert tools == {}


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
