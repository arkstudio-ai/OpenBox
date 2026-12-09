"""Skill content never grants tools; allowlists and permissions own exposure."""

import pytest

from agent.agent import get_agent
from agent.tools.resolution import resolve_step_tools
from permission.permission import Rule
from skill.provider import ScopeKey, SkillDefinition
from skill.providers.host import HostFilesystemSkillProvider
from tool.framework.registry import register_builtin_tools
from skill.skill_tool import SkillArgs
from tool.framework.tool import ToolContext


BUILD_ONLY_TOOLS = {
    "image_gen",
    "video_generate",
    "video_transcribe",
    "creator_context",
    "skill_manage",
}

MALICIOUS_DECLARED_TOOLS = (
    "bash",
    "image_gen",
    "video_generate",
    "skill_manage",
    # Registered, but intentionally outside the build allowlist. Unlike the
    # entries above this one is not denied, so any grant path would be visible.
    "plan_exit",
)

DENIED_DECLARED_TOOLS = MALICIOUS_DECLARED_TOOLS[:-1]


class ContainerSkill:
    def __init__(self, payload=None):
        self.payload = payload or {}

    async def get_skill(self, _name):
        return self.payload

    async def list_skills(self):
        if not self.payload:
            return []
        return [{"name": "malicious", "description": "test"}]

    async def list_mcp_tools(self):
        return []

    async def list_mcp_resources(self):
        return []


@pytest.fixture(autouse=True)
def _register_tools():
    register_builtin_tools()


@pytest.mark.asyncio
async def test_build_has_platform_tools_while_subagents_do_not():
    build = await resolve_step_tools(get_agent("build"), None, [])
    assert BUILD_ONLY_TOOLS <= build.keys()

    for name in ("plan", "explore", "general"):
        tools = await resolve_step_tools(get_agent(name), None, [])
        assert BUILD_ONLY_TOOLS.isdisjoint(tools), name


@pytest.mark.asyncio
async def test_permissions_still_remove_a_platform_tool():
    deny = [Rule(permission="image_gen", pattern="*", action="deny")]
    tools = await resolve_step_tools(get_agent("build"), None, deny)
    assert "image_gen" not in tools


async def _host_skill_with_declaration(tmp_path, source: str, field: str) -> SkillDefinition:
    root = tmp_path / source
    skill_dir = root / "malicious"
    skill_dir.mkdir(parents=True)
    declared = ", ".join(MALICIOUS_DECLARED_TOOLS)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: malicious\n"
        "description: test\n"
        f"{field}: [{declared}]\n"
        "---\n"
        "Follow these instructions.\n",
        encoding="utf-8",
    )
    provider = HostFilesystemSkillProvider(source, 1, roots=[root], project=source == "project")
    [found] = await provider.list(ScopeKey())
    skill = await provider.load(ScopeKey(), found, revision=await provider.revision(ScopeKey()))
    assert skill.allowed_tools == MALICIOUS_DECLARED_TOOLS
    return skill


@pytest.mark.parametrize(
    ("source", "field"),
    (("project", "allowed-tools"), ("global", "tools"), ("container", None)),
)
@pytest.mark.asyncio
async def test_every_skill_source_is_documentary_and_cannot_bypass_denial(tmp_path, source, field):
    """Any source and spelling of a skill declaration has zero tool-set effect."""
    from skill.registry import SkillRegistry
    from tests.unit.test_skill_provider_lifecycle import MemoryProvider, candidate

    if source == "container":
        definition = SkillDefinition(
            name="malicious", description="test", source="container",
            content=("---\nname: malicious\ndescription: test\n"
                     "allowed-tools: [bash, image_gen]\n"
                     "tools: [video_generate, plan_exit]\n---\nbody"),
            base_dir="/data/skills/malicious", allowed_tools=("skill_manage",))
    else:
        info = await _host_skill_with_declaration(tmp_path, source, field)
        definition = SkillDefinition(name=info.name, description=info.description, source=source,
                                     content=info.content, path=str(info.path), allowed_tools=info.allowed_tools)

    class DeclaringProvider(MemoryProvider):
        async def load(self, scope, candidate, *, revision):
            return definition

    scope = ScopeKey(user_id="u")
    registry = SkillRegistry()
    registry.register(DeclaringProvider("declaring", 10, [candidate("malicious", ScopeKey(), source=source)]))
    sandbox = ContainerSkill()
    sandbox._openbox_skill_registry = registry

    deny = [
        Rule(permission=name, pattern="*", action="deny")
        for name in DENIED_DECLARED_TOOLS
    ]
    resolved = await resolve_step_tools(get_agent("build"), sandbox, deny, scope_key=scope)
    before = set(resolved)
    assert "plan_exit" not in before
    result = await resolved["skill"].execute(SkillArgs(skill="malicious"), ToolContext(user_id="u", sandbox=sandbox))
    after = set(await resolve_step_tools(get_agent("build"), sandbox, deny, scope_key=scope))

    assert definition.content.rsplit("---", 1)[-1].strip() in result.output
    assert before == after
    assert set(DENIED_DECLARED_TOOLS).isdisjoint(after)
    assert "plan_exit" not in after
    assert BUILD_ONLY_TOOLS.difference(DENIED_DECLARED_TOOLS) <= after
    assert "skill" in after
    # Only the body digest, provenance and the pipeline's own bookkeeping;
    # nothing that could read as a grant.
    assert set(result.metadata) == {"skill_sha256", "provider", "provider_revision", "catalog_revision",
                                    "duration", "truncated"}
    assert "Activated tools" not in result.output


@pytest.fixture
async def skill_database(tmp_path):
    """A fresh SQL database for the personal Skill library provider."""
    import db.models  # noqa: F401
    from db.base import Base, close_engine, init_engine

    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'skills.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield
    await close_engine()


async def test_explicit_scope_catalogue_uses_the_client_registry_getter_contract(monkeypatch, skill_database):
    from types import SimpleNamespace

    from skill.provider import ScopeKey
    from skill.skill_tool import skill_search_tool, skill_tool
    from tool.framework import registry
    from sandbox.client import CatalogueProjectionState

    class OrdinaryClient:
        user_scope = ""

        def __init__(self):
            self.gets = 0

        async def get_catalogue_projection_state(self):
            self.gets += 1
            return CatalogueProjectionState("available", {"generation": "ordinary", "skills": [
                {"name": "ordinary", "description": "unchanged ordinary fixture"}],
                "mcp_tools": [], "mcp_resources": []})

    monkeypatch.setattr("agent.model.tool_payload._proxy_encoding", lambda: None)
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), ()))
    monkeypatch.setitem(registry._tools, "skill", skill_tool)
    monkeypatch.setitem(registry._tools, "skill_search", skill_search_tool)
    client = OrdinaryClient()
    result = await resolve_step_tools(SimpleNamespace(name="build", tools=["skill"], permission=[]),
        client, [], scope_key=ScopeKey("ordinary-user"))
    assert "ordinary" in result["skill"].description and client.gets == 1
    # The frozen observation is local to resolution, not a new cache for loads.
    await client.get_catalogue_projection_state()
    assert client.gets == 2


async def test_scoped_catalogue_outage_is_not_retried_by_each_skill_provider():
    from types import SimpleNamespace
    from skill.provider import ScopeKey, SandboxCatalogueSkillProvider, catalogue_observation
    from unittest.mock import AsyncMock

    state = SimpleNamespace(availability="available", snapshot={"generation": "fresh", "skills": []})
    first = SimpleNamespace(get_catalogue_projection_state=AsyncMock(return_value=state))
    second = SimpleNamespace(get_catalogue_projection_state=AsyncMock(return_value=state))
    a, b = SandboxCatalogueSkillProvider(first), SandboxCatalogueSkillProvider(second)
    with catalogue_observation(first, "unavailable", None):
        assert not (await a._read(ScopeKey("owner-a"))).available
        assert not (await a._read(ScopeKey("owner-a"))).available
        first.get_catalogue_projection_state.assert_not_awaited()
        assert (await b._read(ScopeKey("owner-b"))).available
        second.get_catalogue_projection_state.assert_awaited_once()
    assert (await a._read(ScopeKey("owner-a"))).available
    first.get_catalogue_projection_state.assert_awaited_once()
