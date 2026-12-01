"""Old installed browser docs cannot suppress current routing or grant tools."""
from types import SimpleNamespace

import pytest

from skill.provider import SkillDefinition
from tool.bash import bash_tool
from tool.browser_action import browser_action_tool
from tool.skill_tool import SkillArgs, _execute_skill
from tool.tool import ToolContext
from tool.view_image import view_image_tool


@pytest.fixture(params=["legacy", "snapshot"])
def load_browser(request, monkeypatch):
    content = (
        "---\nname: dev-browser\ndescription: Browser\n"
        "allowed-tools: [browser_action, bash, view_image]\n---\n"
        "OLD WORKFLOW: run a shell script, then call view_image in another step."
    )

    async def no_host(_name):
        return None

    async def unexpected_start(*args):
        pytest.fail("Skill loading touched the browser runtime")

    class Sandbox:
        async def get_skill(self, _name):
            return {"content": content, "base_dir": "/opt/openbox/skills/dev-browser", "files": []}

    skill = SkillDefinition(name="dev-browser", description="Browser", source="container", content=content,
                           base_dir="/opt/openbox/skills/dev-browser", provider_id="fixture",
                           provider_revision="old-runtime")
    snapshot = SimpleNamespace(revision="fixture-snapshot", selection=lambda name: (
        SimpleNamespace(candidate=skill) if name == skill.name else None
    ))

    async def load(_snapshot, name, *, scope):
        assert name == skill.name and scope.user_id == "fixture-user"
        return skill

    monkeypatch.setattr("skill.skill.get_skill", no_host)
    monkeypatch.setattr("sandbox.browser.ensure_browser", unexpected_start)
    monkeypatch.setattr("session.browser_pref.get_browser_mode", unexpected_start)
    lookup = {"browser_action": browser_action_tool, "bash": bash_tool, "view_image": view_image_tool}
    ctx = ToolContext(user_id="fixture-user", session_id="s", sandbox=Sandbox(),
        available_tools=frozenset(lookup), _tool_execution_lookup=lookup)

    async def call():
        kwargs = {} if request.param == "legacy" else {
            "registry": SimpleNamespace(load=load), "snapshot": snapshot}
        return await _execute_skill(SkillArgs(skill="dev-browser"), ctx, **kwargs)

    return ctx, call


async def test_both_loaders_append_current_platform_guidance_after_old_skill_body(load_browser):
    ctx, call = load_browser
    original_tools, original_lookup = ctx.available_tools, dict(ctx._tool_execution_lookup)
    result = await call()
    assert "OLD WORKFLOW" in result.output
    assert result.output.index("</skill_content>") < result.output.index("<browser_workflow>")
    assert result.output.index("</browser_setup>") < result.output.index("<browser_workflow>")
    assert "prefer browser_action" in result.output
    assert "page, client and pageName" in result.output
    assert "All existing tool permissions still apply" in result.output
    assert ctx.available_tools == original_tools and ctx._tool_execution_lookup == original_lookup
    assert not ctx._capability_revealed_ids


@pytest.mark.parametrize("missing", ["browser_action", "bash", "view_image"])
async def test_skill_declarations_cannot_add_deferred_tools_or_emit_routing_guidance(load_browser, missing):
    ctx, call = load_browser
    ctx.available_tools -= {missing}  # It remains in the broader catalogue lookup.
    before = ctx.available_tools
    result = await call()
    assert "allowed-tools" in result.output and "OLD WORKFLOW" in result.output
    assert "<browser_workflow>" not in result.output
    assert ctx.available_tools == before and missing not in ctx.available_tools
    assert not ctx._capability_revealed_ids
    assert not any(key in result.metadata for key in ("activated_tools", "revealed_tools", "allowed_tools"))


@pytest.mark.parametrize("invalid", ["no_frontier", "no_lookup", "missing_definition", "mismatched_definition"])
async def test_guidance_requires_matching_frozen_step_definitions(load_browser, invalid):
    ctx, call = load_browser
    if invalid == "no_frontier":
        ctx.available_tools = None
    elif invalid == "no_lookup":
        ctx._tool_execution_lookup = None
    elif invalid == "missing_definition":
        ctx._tool_execution_lookup.pop("browser_action")
    else:
        ctx._tool_execution_lookup["browser_action"] = bash_tool
    result = await call()
    assert "<browser_workflow>" not in result.output
    assert not ctx._capability_revealed_ids


@pytest.mark.parametrize("invocation", ["shell", "browser_action", "headless", "status", "ordinary", "quoted", "local_runner"])
async def test_browser_prepares_only_for_the_documented_client_invocation(invocation, monkeypatch):
    from unittest.mock import AsyncMock

    from sandbox.client import CommandExit
    from tool.bash import BashArgs, execute
    from tool.browser_action import BrowserActionArgs, _script_command

    calls = []

    class Shell:
        desktop_lease = None if invocation == "local_runner" else AsyncMock()

        async def execute_stream(self, **kwargs):
            calls.append("command")
            yield CommandExit(0, output_complete=True)

    async def prepare(client, session, mode):
        assert client is ctx.sandbox and session == "session" and mode == "extension"
        calls.append("prepare")
        if invocation == "headless":
            return {"mode": "local", "chrome": {"Browser": "HeadlessChrome/100"}}
        return {"mode": "extension"}

    ctx = ToolContext(sandbox=Shell(), session_id="session", user_id="owner")
    monkeypatch.setattr("session.browser_pref.get_browser_mode", AsyncMock(return_value="remote"))
    monkeypatch.setattr("sandbox.browser.ensure_browser", prepare)
    command = {
        "shell": "cd /opt/openbox/skills/dev-browser && npx tsx tmp/work.ts",
        "headless": "cd /opt/openbox/skills/dev-browser && npx tsx tmp/work.ts",
        "browser_action": _script_command(BrowserActionArgs(page="bench", script="return;"), ctx)[0],
        "status": "curl -s http://localhost:9222/ | head -c 300",
        "ordinary": "cd /opt/openbox/skills/dev-browser && cat SKILL.md",
        "local_runner": "cd /opt/openbox/skills/dev-browser && npx tsx tmp/work.ts",
        "quoted": "cat <<'DOC'\ncd /opt/openbox/skills/dev-browser && npx tsx tmp/work.ts\nDOC",
    }[invocation]
    result = await execute(BashArgs(command=command), ctx)
    assert not result.metadata.get("error"), result
    if invocation in {"ordinary", "quoted", "status", "local_runner"}:
        assert calls == ["command"]
    elif invocation == "headless":
        assert calls == ["prepare", "command"] and "isolated profile" in result.output
    else:
        assert calls == ["prepare", "command"] and "user's own Chrome" in result.output


async def test_readiness_failure_leaves_requested_script_unsent(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from tool.bash import BashArgs, execute
    shell = SimpleNamespace(desktop_lease=Mock(),
                            execute_stream=Mock(side_effect=AssertionError("script must not be sent")))
    ctx = ToolContext(sandbox=shell, session_id="s")
    monkeypatch.setattr("session.browser_pref.get_browser_mode", AsyncMock(return_value="local"))
    monkeypatch.setattr("sandbox.browser.ensure_browser", AsyncMock(side_effect=RuntimeError("desktop not ready")))
    result = await execute(BashArgs(command="cd /opt/openbox/skills/dev-browser && npx tsx job.ts"), ctx)
    assert result.metadata["failure_code"] == "browser_not_ready"
    assert "desktop not ready" in result.output and not result.metadata.get("outcome_unknown")
    shell.execute_stream.assert_not_called()


@pytest.mark.parametrize("copy", ["eager desktop", "manual desktop", "current desktop"])
async def test_managed_desktop_workflow_has_one_current_body_for_model_and_selection(copy):
    from sandbox.browser_runtime import DEV_BROWSER_SOURCES
    from skill.skill_tool import prepare_skill_content, render_skill

    current = (DEV_BROWSER_SOURCES / "SKILL.md").read_text()
    versions = {
        "eager desktop": "## Setup — there isn't any\nLoading this skill started both. Run npm run start-relay.",
        "manual desktop": "## Setup\nStart the relay: npm run start-relay",
        "current desktop": current,
    }
    skill = SkillDefinition(name="dev-browser", description="Browser", source="container",
        base_dir="/opt/openbox/skills/dev-browser", content=versions[copy])
    args = SkillArgs(name="dev-browser")
    lookup = {"browser_action": browser_action_tool, "bash": bash_tool, "view_image": view_image_tool}
    ctx = ToolContext(session_id="s", available_tools=frozenset(lookup), _tool_execution_lookup=lookup)
    prepared = prepare_skill_content(skill, args, scoped=True)
    assert prepared.source == ("sandbox" if copy == "current desktop" else "managed_browser_bundle")
    before = prepared.digest
    selected = await render_skill(skill, args, ctx, prepared=prepared)
    result = await render_skill(skill, args, ctx)
    for loaded in [selected, result]:
        assert loaded.output.count("## Starting the managed browser") == 1
        assert loaded.output.count("## One action and observation per call") == 1
        assert "<browser_setup>" not in loaded.output and "<browser_workflow>" not in loaded.output
        assert "Loading this skill started both" not in loaded.output and "npm run start-relay" not in loaded.output
        assert loaded.metadata["skill_sha256"] == before == prepared.digest


async def test_user_installed_browser_workflow_keeps_its_own_body():
    from skill.skill_tool import prepare_skill_content, render_skill

    content = "## Setup\nUse npm run start-relay for our own service."
    skill = SkillDefinition(name="dev-browser", description="Browser", source="container",
        base_dir="/data/skills/u-12345678901234567890/dev-browser", content=content)
    prepared = prepare_skill_content(skill, SkillArgs(name="dev-browser"), scoped=True)
    assert prepared.text == content
    result = await render_skill(skill, SkillArgs(name="dev-browser"), ToolContext(), prepared=prepared)
    assert "<browser_setup>" not in result.output and "<browser_workflow>" not in result.output
