"""Explicit Skill selection crosses the same turn, provider and permission boundaries as loading a tool."""
import json

import pytest

from models.message import MessageWithParts, TextPart
from skill.selection import SelectedSkillProjection
from tests.replay import harness
from tests.unit.test_durable_questions import state  # noqa: F401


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


@pytest.mark.parametrize("rule", ["allow", "deny", "ask"])
async def test_selected_workflow_in_the_first_provider_request_only_when_authorized(rule, state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    case = {
        "skills": {"demo-guide": "---\nname: demo-guide\ndescription: Demo guide\n---\nSELECTION_BODY_CANARY"},
        "turns": [
            {"user": "Do the work", "selected_skills": ["demo-guide", "demo-guide"],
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
        assert "request approval" in first


@pytest.mark.parametrize("approval", ["once", "always"])
async def test_selected_workflow_keeps_its_approved_body_once_per_request(approval, state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    case = {"config": {"permission": {"skill": {"guide": "ask"}}},
        "skills": {"guide": "---\nname: guide\ndescription: A guide\n---\nAPPROVED_BODY"},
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
    async def authorize(tool, args, *, ctx, check_only):
        assert check_only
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
    # Losing the capability and removing the selection both clear any previous evidence.
    ctx.available_tools = frozenset()
    assert content not in await body()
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


async def test_compaction_resumes_only_its_original_selected_workflow(state, monkeypatch, tmp_path):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    case = {
        "skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nRESUMED_WORKFLOW_BODY"},
        "turns": [
            {"user": "Process the records in this workspace. " * 20, "selected_skills": ["guide"],
             "replies": [
                 {"tool_calls": [{"id": "read_tasks", "name": "todo_read", "arguments": {}}],
                  "usage": {"prompt_tokens": 170000, "completion_tokens": 20}},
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

    def time_phase(name):
        nonlocal start
        if name == "history":
            start = time.perf_counter()
        return phase(name)

    async def on_request(self, **kwargs):
        nonlocal hashed
        if kwargs.get("stream"):
            samples.append((hashed, round((time.perf_counter() - start) * 1000, 1)))
            hashed = 0
        return await send(self, **kwargs)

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
    workdir = tmp_path / "workdir"
    fallback_files = 0
    for i in range(size):
        skill = workdir / ".openbox" / "skills" / f"guide-{i}" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: guide-{i}\ndescription: Short\n---\nUNIQUE_INSTRUCTIONS_{i}."
                         + " Inspection procedure." * 200)
        stat = skill.stat()
        if os.name != "posix" or not stat.st_dev or not stat.st_ino or not stat.st_ctime_ns % 1_000_000:
            fallback_files += 1
    # Measure a pre-installed catalog. Fresh writes are deliberately rehashed
    # through the filesystem's clock tick; fixture setup is outside the timer.
    await asyncio.sleep(1.05)
    observed = await harness.run_case({"turns": [turn]}, monkeypatch, workdir)
    record_property("hash_reads_and_prepare_ms", str(samples))
    assert len(observed["requests"]) == 4
    assert all("UNIQUE_INSTRUCTIONS_0." in str(r["body"]["messages"]) for r in observed["requests"])
    assert [reads for reads, _ in samples] == [size, fallback_files, fallback_files, fallback_files]


async def test_pin_detects_changed_inline_reference_and_new_same_name_winner(monkeypatch, tmp_path):
    from skill import provider, selection, skill_tool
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
    monkeypatch.setattr(provider.time, "time_ns", lambda: installed + 10_000_000_000)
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
    ctx = ToolContext(session_id="session", user_id="owner", available_tools=frozenset({"skill"}), _authorize_tool=allow)
    user = MessageWithParts(id="input", session_id="session", role="user", parts=[TextPart(
        text="Go", origin="human", origin_ref={"actor_user_id": "owner", "selected_skills": ["guide"]})])
    projection = SelectedSkillProjection()
    async def project():
        return (await projection.project([user], ctx=ctx))[0].parts[-1].text

    assert "Original reference" in await project()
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
    from core.config import ModelConfig
    from session.session import update_session

    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    original_config = harness.build_config

    def limited_config(case):
        config = original_config(case)
        config.models = [ModelConfig(id=harness.MODEL, context_limit=40_000, max_tokens=2_000)]
        return config
    monkeypatch.setattr(harness, "build_config", limited_config)
    if agent == "plan":
        await update_session(harness.SESSION, user_id=harness.USER, agent=agent)
    names = ["counts", "locations", "suppliers"]
    skills = {name: f"---\nname: {name}\ndescription: Inventory\n---\n" + "盘点" * 5_500 for name in names}
    observed = await harness.run_case({"skills": skills, "turns": [
        {"user": "Apply these workflows", "selected_skills": names},
        {"user": "Use just one", "selected_skills": [names[0]], "replies": [{"text": "Done."}]},
    ]}, monkeypatch, tmp_path / "workdir")
    assert [request["turn"] for request in observed["requests"]] == [2]
    assert "盘点" in str(observed["requests"][0]["body"]["messages"])
    assert not any(part.get("type") == "compaction" for message in observed["messages"] for part in message["parts"])
    error = next(message["error"] for message in observed["messages"] if message.get("error"))
    assert error["code"] == "SELECTED_SKILLS_TOO_LARGE"
    assert all(name in error["message"] for name in names)
    assert "盘点" not in error["message"]
