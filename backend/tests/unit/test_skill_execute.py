"""Loading a skill — what the model gets back.

Skills come from two places with different reach: the container, whose files
the agent's tools can open, and the backend host, whose files they cannot.
Conflating the two sends the model down a path it cannot recover from. Which
copy wins is the registry's job (test_skill_precedence.py); this file covers
how the selected definition is rendered and how the loader is called.
"""
from pathlib import Path

import pytest

from skill.provider import ScopeKey, SkillDefinition
from skill.registry import SkillRegistry
from tests.unit.test_skill_provider_lifecycle import MemoryProvider, candidate
from skill.skill_tool import SkillArgs, build_skill_tools_with_listing, render_skill
from tool.framework.tool import ToolContext


@pytest.fixture
def host_skill(tmp_path: Path) -> Path:
    """A skill on the backend host, with bundled files beside it."""
    d = tmp_path / ".openbox" / "skills" / "demo"
    (d / "scripts").mkdir(parents=True)
    (d / "reference").mkdir()
    (d / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\nRun scripts/setup.sh")
    (d / "scripts" / "setup.sh").write_text("x")
    (d / "reference" / "api.md").write_text("x")
    return d


def host(d: Path, content: str | None = None) -> SkillDefinition:
    """As skill/providers/host.py loads it: the body, the bundled file names, host trust."""
    from skill.providers.host import bundled_files
    return SkillDefinition(name="demo", description="d", source="project",
                           content=content or (d / "SKILL.md").read_text(), path=str(d),
                           files=bundled_files(d), trust="host")


def container(name: str, content: str, base_dir: str, files=("a.py",)) -> SkillDefinition:
    return SkillDefinition(name=name, description="d", source="container", content=content,
                           base_dir=base_dir, files=tuple(files))


async def load(skill: SkillDefinition, args: str = ""):
    # A provider snapshot is present whenever the Agent loads a Skill.
    return await render_skill(skill, SkillArgs(name=skill.name, args=args), ToolContext(session_id="s"),
                              snapshot=type("Snapshot", (), {"revision": "r1"})())


async def test_a_host_skill_returns_its_content(host_skill):
    assert "Run scripts/setup.sh" in (await load(host(host_skill))).output


async def test_a_host_skills_bundled_files_are_named(host_skill):
    out = (await load(host(host_skill))).output
    assert "scripts/setup.sh" in out and "reference/api.md" in out


async def test_a_host_skill_does_not_hand_over_an_unreachable_path(host_skill):
    # The agent's tools run in the sandbox; the host path would only produce
    # failed reads.
    out = (await load(host(host_skill))).output
    assert str(host_skill) not in out
    assert "NOT readable from here" in out


async def test_a_container_skill_keeps_its_base_directory():
    out = (await load(container("pdf", "p", "/workspace/skills/pdf"))).output
    assert "/workspace/skills/pdf" in out
    assert "NOT readable from here" not in out, "container files are reachable"


async def test_container_skill_allowed_tools_have_no_runtime_effect():
    skill = container("imagegen", "---\nname: imagegen\ndescription: d\nallowed-tools: [image_gen]\n---\nbody",
                      "/data/skills/imagegen", files=())
    result = await load(skill)
    # Only the body digest and provenance; nothing that could read as a grant.
    assert set(result.metadata) == {"skill_sha256", "provider", "provider_revision", "catalog_revision"}
    assert "Activated tools" not in result.output


async def test_arguments_are_substituted(host_skill):
    out = (await load(host(host_skill, "---\nname: demo\ndescription: d\n---\nTarget is $ARGUMENTS"), "prod")).output
    assert "Target is prod" in out


async def test_a_host_skill_treats_declared_tools_as_documentation(host_skill):
    result = await load(host(host_skill, "---\nname: demo\ndescription: d\nallowed-tools:\n  - image_gen\n---\nUse it"))
    assert "Activated tools" not in result.output
    assert set(result.metadata) == {"skill_sha256", "provider", "provider_revision", "catalog_revision"}


async def test_the_workspace_symlink_is_only_claimed_for_user_skills():
    # /workspace/skills points at /data/skills, which holds user-installed
    # skills only. Telling the model a built-in skill is reachable there sent
    # it to an empty directory one line after giving it the right path.
    out = (await load(container("dev-browser", "b", "/opt/openbox/skills/dev-browser"))).output
    assert "/opt/openbox/skills/dev-browser" in out
    assert "/workspace/skills" not in out


async def test_a_user_skill_still_advertises_the_symlink():
    out = (await load(container("mine", "b", "/data/skills/mine"))).output
    assert "/workspace/skills" in out


def _bound_loader():
    scope = ScopeKey(user_id="u", project_id="p", workdir="/workspace/u/p")
    registry = SkillRegistry()
    registry.register(MemoryProvider("memory", 10, [candidate("demo", scope)]))
    return scope, registry


@pytest.mark.parametrize("arguments", [{"name": "demo"}, {"skill": "demo"}, {"name": "demo", "skill": "demo"}])
async def test_loader_schema_permissions_and_body_share_one_target(arguments):
    from agent.hooks import ToolHooks

    schema = SkillArgs.model_json_schema()
    assert schema["required"] == ["name"] and set(schema["properties"]) == {"name", "args"}
    assert await ToolHooks(session_id="s", user_id="u").permission_checks("skill", arguments) == [("skill", ["demo"])]
    scope, registry = _bound_loader()
    loader, _ = await build_skill_tools_with_listing(None, [], scope_key=scope, registry=registry)
    result = await loader.execute(arguments, ToolContext(user_id="u", project_id="p", workdir="/workspace/u/p"))
    assert result.title == "Loaded skill: demo" and "body:memory:" in result.output


async def test_conflicting_skill_targets_are_rejected_before_read():
    scope, registry = _bound_loader()
    loader, _ = await build_skill_tools_with_listing(None, [], scope_key=scope, registry=registry)
    result = await loader.execute({"name": "demo", "skill": "other"}, ToolContext(user_id="u"))
    assert result.metadata["error_code"] == "invalid_arguments" and "body:memory:" not in result.output


async def test_the_unbound_loader_loads_nothing():
    """Without the step's catalogue there is no trustworthy source to load from."""
    from skill.skill_tool import skill_tool

    result = await skill_tool.execute({"name": "demo"}, ToolContext(session_id="s"))
    assert result.title == "Skill not found: demo"
