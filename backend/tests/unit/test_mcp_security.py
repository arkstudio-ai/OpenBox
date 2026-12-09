"""Security contracts for dynamic MCP discovery and execution."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent.hooks import ToolHooks
from agent.tools.runtime import assemble_tool_runtime
from agent.tools.resolution import _CatalogueSnapshotSandbox, resolve_step_tools
from mcp.tool_catalog import merge_sandbox_tools
from permission.permission import Rule
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_processor_tool_concurrency import processor_spy  # noqa: F401
from mcp.catalogue import build_bindings, build_meta_search_index, _canonical_tool_id, _clear_mcp_normalization_cache
from mcp.mcp_tool import (
    MCP_CANONICAL_PREFIX,
    MCP_FAILURE_IDENTITY_CHARS,
    MCP_FAILURE_MAX_BYTES,
    MCP_META_INDEX_PARAMETER_LIMIT,
    MCP_RESOURCE_CANONICAL_PREFIX,
    _DISCOVERY_EVIDENCE,
    _canonical_resource_id,
    create_mcp_resource_tool,
    create_mcp_tools,
)
from tool.framework.tool import ToolContext, ToolInfo, ToolResult
from tool.framework.truncation import MAX_BYTES, MAX_LINES
from tool.framework.step_exposure import StepExposure


def _raw_tool(index: int, *, server: str = "srv", name: str | None = None) -> dict:
    tool_name = name or f"search_fixture_{index}"
    return {
        "server": server,
        "name": tool_name,
        "description": f"fixture capability {index}",
        "input_schema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
        },
    }


class Sandbox:
    def __init__(self, tools: list[dict], sandbox_id: str = "sandbox-a"):
        self.tools = tools
        self.sandbox_id = sandbox_id
        self.calls: list[tuple[str, str, dict]] = []
        self.raise_call: Exception | None = None
        self.tool_list_calls = 0
        self.resource_list_calls = 0

    async def list_mcp_tools(self):
        self.tool_list_calls += 1
        return self.tools

    async def list_mcp_resources(self):
        self.resource_list_calls += 1
        return []

    async def call_mcp_tool(self, server: str, tool: str, arguments: dict):
        self.calls.append((server, tool, arguments))
        if self.raise_call is not None:
            raise self.raise_call
        return {"isError": False, "content": [{"type": "text", "text": "ok"}]}

    async def write_file(self, _path: str, _content: str):
        return None


class ProjectedSandbox(Sandbox):
    """Minimal coherent projection carrying an authoritative raw digest."""

    def __init__(
        self,
        tools: list[dict],
        *,
        generation: str = "mcp-generation-a",
        user_id: str = "user-a",
        project_id: str = "project-a",
        sandbox_id: str = "sandbox-a",
    ):
        super().__init__(tools, sandbox_id=sandbox_id)
        self._snapshot = {
            "boot_id": "boot-a",
            "mcp_generation": generation,
            "generation": f"catalogue-{generation}",
        }
        self._sandbox = SimpleNamespace(
            user_id=user_id,
            account_id="account-a",
            project_id=project_id,
            sandbox_id=sandbox_id,
            base_url="http://action.test",
            region="region-a",
            api_key="credential-a",
        )

    async def list_mcp_tools(self):
        self.tool_list_calls += 1
        await asyncio.sleep(0)
        return self.tools

    def set_generation(self, generation: str) -> None:
        self._snapshot["mcp_generation"] = generation
        self._snapshot["generation"] = f"catalogue-{generation}"


def _ctx(sandbox: Sandbox, authorize=None, **overrides) -> ToolContext:
    values = {
        "user_id": "user-a",
        "project_id": "project-a",
        "session_id": "session-a",
        "run_id": "run-a",
        "agent_id": "build",
        "sandbox": sandbox,
        "_authorize_tool": authorize or (lambda _tool_id, _args: _allow()),
    }
    values.update(overrides)
    return ToolContext(**values)


async def _allow():
    return None


@pytest.fixture(autouse=True)
def _clear_evidence():
    _DISCOVERY_EVIDENCE.clear()
    _clear_mcp_normalization_cache()
    yield
    _DISCOVERY_EVIDENCE.clear()
    _clear_mcp_normalization_cache()


def test_canonical_id_is_bounded_and_stable_for_untrusted_long_names():
    canonical = _canonical_tool_id("server/" + "s" * 10_000, "tool/" + "t" * 10_000)
    assert canonical.startswith(MCP_CANONICAL_PREFIX)
    assert len(canonical) == 59
    assert canonical == _canonical_tool_id(
        "server/" + "s" * 10_000,
        "tool/" + "t" * 10_000,
    )


def test_resource_permission_id_is_bounded_stable_and_tuple_unambiguous():
    canonical = _canonical_resource_id(
        "server/" + "s" * 10_000,
        "resource://" + "u" * 100_000,
    )

    assert canonical.startswith(MCP_RESOURCE_CANONICAL_PREFIX)
    assert len(canonical) == len(MCP_RESOURCE_CANONICAL_PREFIX) + 52
    assert canonical == _canonical_resource_id(
        "server/" + "s" * 10_000,
        "resource://" + "u" * 100_000,
    )
    assert _canonical_resource_id("a/b", "c") != _canonical_resource_id("a", "b/c")


@pytest.mark.asyncio
async def test_resource_read_authorizes_exact_uri_with_last_match_rules():
    class ResourceSandbox(Sandbox):
        def __init__(self):
            super().__init__([])
            self.reads: list[tuple[str, str]] = []

        async def read_mcp_resource(self, server: str, uri: str):
            self.reads.append((server, uri))
            return {"contents": [{"text": "short resource"}]}

    sandbox = ResourceSandbox()
    denied_uri = "resource://private"
    allowed_uri = "resource://public"
    denied_id = _canonical_resource_id("srv", denied_uri)
    allowed_id = _canonical_resource_id("srv", allowed_uri)
    hooks = ToolHooks(
        "session-a",
        "user-a",
        config_rules=[
            Rule(permission="mcp_read_resource", pattern="*", action="allow"),
            Rule(permission="mcp_read_resource", pattern=allowed_id, action="deny"),
            Rule(permission="mcp_read_resource", pattern=denied_id, action="deny"),
            # The later exact allow proves the existing last-match semantics
            # are retained for one resource without widening its neighbor.
            Rule(permission="mcp_read_resource", pattern=allowed_id, action="allow"),
        ],
    )
    tool = create_mcp_resource_tool()
    ctx = _ctx(sandbox)

    denied = await hooks.wrap_execute(
        "mcp_read_resource",
        tool.execute,
        {"server": "srv", "uri": denied_uri},
        ctx,
    )
    allowed = await hooks.wrap_execute(
        "mcp_read_resource",
        tool.execute,
        {"server": "srv", "uri": allowed_uri},
        ctx,
    )

    assert denied.metadata["blocked"] is True
    assert denied_uri not in denied.output
    assert allowed.output == "short resource"
    assert allowed.metadata["truncated"] is False
    assert sandbox.reads == [("srv", allowed_uri)]


@pytest.mark.asyncio
async def test_resource_body_is_safely_bounded_without_copying_blob_or_unknown_content(caplog):
    blob_secret = "BLOB_SECRET_934e"
    unknown_secret = "CONTENT_SECRET_c612"
    text_marker = "TEXT_BODY_5c78"

    class ResourceSandbox(Sandbox):
        def __init__(self):
            super().__init__([])
            self.reads = 0
            self.writes = 0

        async def read_mcp_resource(self, _server: str, _uri: str):
            self.reads += 1
            return {
                "contents": [
                    {
                        "blob": blob_secret * 100_000,
                        "mimeType": "application/octet-stream" + "m" * 10_000,
                    },
                    {"content": unknown_secret * 100_000},
                    {"text": (text_marker + "\n") * 100_000},
                ]
            }

        async def write_file(self, _path: str, _content: str):
            self.writes += 1

    sandbox = ResourceSandbox()
    tool = create_mcp_resource_tool()
    hooks = ToolHooks(
        "session-a",
        "user-a",
        config_rules=[
            Rule(permission="mcp_read_resource", pattern="*", action="allow")
        ],
    )
    result = await hooks.wrap_execute(
        "mcp_read_resource",
        tool.execute,
        {"server": "srv", "uri": "resource://large"},
        _ctx(sandbox),
    )

    assert result.metadata["truncated"] is True
    assert text_marker in result.output
    assert blob_secret not in result.output
    assert unknown_secret not in result.output
    # The dispatcher's common limit, not a resource-specific one.
    assert "omitted from the middle of this output" in result.output
    assert len(result.output.encode("utf-8")) <= MAX_BYTES
    assert result.output.count("\n") + 1 <= MAX_LINES
    assert sandbox.reads == 1
    assert sandbox.writes == 0
    assert blob_secret not in caplog.text
    assert unknown_secret not in caplog.text


@pytest.mark.asyncio
async def test_all_mcp_toolinfo_is_explicitly_sandbox_plane():
    direct = await create_mcp_tools(
        Sandbox([_raw_tool(1, name="direct")]), [], agent_id="build"
    )
    direct_name, direct_info = next(iter(direct.items()))
    direct_id = _canonical_tool_id("srv", "direct")
    assert (
        direct_info.source,
        direct_info.plane,
        direct_info.canonical_id,
        direct_info.provider_name,
        direct_info.pack,
        direct_info.same_response_safe,
    ) == ("mcp", "sandbox", direct_id, direct_name, None, False)

    meta = await create_mcp_tools(
        Sandbox([_raw_tool(i) for i in range(41)]), [], agent_id="build"
    )
    for name, info in meta.items():
        assert (
            info.source,
            info.plane,
            info.canonical_id,
            info.provider_name,
            info.pack,
            info.same_response_safe,
        ) == ("mcp", "sandbox", name, name, None, False)

    resource = create_mcp_resource_tool()
    assert (
        resource.source,
        resource.plane,
        resource.canonical_id,
        resource.provider_name,
        resource.pack,
        resource.same_response_safe,
    ) == (
        "mcp",
        "sandbox",
        "mcp_read_resource",
        "mcp_read_resource",
        None,
        False,
    )


@pytest.mark.asyncio
async def test_explicit_empty_agent_tool_allowlist_never_discovers_sandbox_tools():
    class EmptyAgent:
        name = "locked-down"
        tools = []
        permission = []

    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await resolve_step_tools(EmptyAgent(), sandbox, [])

    assert tools == {}
    assert sandbox.tool_list_calls == 0
    assert sandbox.resource_list_calls == 0


@pytest.mark.asyncio
async def test_resolution_marks_cold_catalogue_unavailable_then_recovers(
    monkeypatch,
):
    from agent.tools import resolution

    class Params:
        @classmethod
        def model_json_schema(cls):
            return {"type": "object", "properties": {}}

    async def execute(_args, _ctx):
        return ToolResult(title="platform")

    platform = ToolInfo(
        id="platform_tool",
        parameters=Params,
        description="platform",
        execute=execute,
    )
    monkeypatch.setattr(
        resolution,
        "get_tools_for_agent",
        lambda _ids: {"platform_tool": platform},
    )

    class Agent:
        name = "build"
        tools = ["platform_tool"]
        permission = []

    sandbox = Sandbox([_raw_tool(99, name="must_not_be_read_directly")])
    state = SimpleNamespace(availability="unavailable", snapshot=None)

    async def get_state():
        return state

    sandbox.get_catalogue_projection_state = get_state
    cold = await resolve_step_tools(
        Agent(), sandbox, [], return_catalogue_state=True
    )
    assert cold.catalogue_availability == "unavailable"
    assert cold.tools == {"platform_tool": platform}
    assert sandbox.tool_list_calls == sandbox.resource_list_calls == 0

    snapshot = {
        "skills": [],
        "mcp_tools": [_raw_tool(1, name="after_reconnect")],
        "mcp_resources": [],
    }
    state = SimpleNamespace(availability="stale", snapshot=snapshot)
    stale = await resolve_step_tools(
        Agent(), sandbox, [], return_catalogue_state=True
    )
    assert stale.catalogue_availability == "stale"
    assert any(
        tool.canonical_id == _canonical_tool_id("srv", "after_reconnect")
        for tool in stale.tools.values()
    )

    state = SimpleNamespace(availability="available", snapshot=snapshot)
    recovered = await resolve_step_tools(
        Agent(), sandbox, [], return_catalogue_state=True
    )
    assert recovered.catalogue_availability == "available"
    assert "platform_tool" in recovered.tools
    assert any(
        tool.canonical_id == _canonical_tool_id("srv", "after_reconnect")
        for tool in recovered.tools.values()
    )
    # MCP and resource listings came from the same captured snapshot, not a
    # second live directory request that could cross generations.
    assert sandbox.tool_list_calls == sandbox.resource_list_calls == 0

    state = SimpleNamespace(availability="stale", snapshot={})
    malformed = await resolve_step_tools(
        Agent(), sandbox, [], return_catalogue_state=True
    )
    assert malformed.catalogue_availability == "unavailable"
    assert malformed.tools == {"platform_tool": platform}

    class BrokenLegacySandbox:
        async def list_skills(self):
            raise ConnectionError("legacy tunnel offline")

        async def list_mcp_tools(self):
            raise AssertionError("must stop after the first failed list")

        async def list_mcp_resources(self):
            raise AssertionError("must stop after the first failed list")

    legacy = await resolve_step_tools(
        Agent(), BrokenLegacySandbox(), [], return_catalogue_state=True
    )
    assert legacy.catalogue_availability == "unavailable"
    assert legacy.tools == {"platform_tool": platform}


@pytest.mark.asyncio
async def test_stale_projection_keeps_revealed_mcp_binding_and_executes_once(
    monkeypatch,
):
    """A warm tunnel outage fails at execution, not historical replay."""

    from agent.tools import resolution
    from tool.framework.capability_search import capability_search_tool

    target = _raw_tool(1, name="get_sum")
    target_id = _canonical_tool_id("srv", "get_sum")

    class OfflineSandbox(Sandbox):
        async def get_catalogue_projection_state(self):
            return SimpleNamespace(
                availability="stale",
                snapshot={
                    "skills": [],
                    "mcp_tools": [target],
                    "mcp_resources": [],
                },
            )

        async def call_mcp_tool(self, server: str, tool: str, arguments: dict):
            self.calls.append((server, tool, arguments))
            import httpx

            request = httpx.Request("POST", "http://wuying.test/mcp")
            raise httpx.ConnectError("tunnel disconnected", request=request)

    class Agent:
        name = "build"
        tools = ["capability_search"]
        permission = []

    monkeypatch.setattr(
        resolution,
        "get_tools_for_agent",
        lambda _ids: {"capability_search": capability_search_tool},
    )
    sandbox = OfflineSandbox([target])
    resolved = await resolve_step_tools(
        Agent(), sandbox, [], return_catalogue_state=True
    )
    runtime = assemble_tool_runtime(
        resolved.tools,
        mode="portable",
        agent_name="build",
        revealed_ids={target_id},
    )

    assert resolved.catalogue_availability == "stale"
    assert target_id in runtime.provider_plan.direct_ids
    assert target_id in runtime.step_executable_ids
    assert target_id in runtime.provider_to_canonical.values()

    result = await runtime.execution_lookup[target_id].execute(
        {"value": "3"},
        _ctx(sandbox),
    )

    assert "Could not reach the MCP server" in result.output
    assert sandbox.calls == [("srv", "get_sum", {"value": "3"})]


@pytest.mark.asyncio
async def test_direct_mode_resolves_truncation_collision_with_stable_wire_names():
    common = "x" * 100
    raw = [
        _raw_tool(1, name=f"{common}-alpha"),
        _raw_tool(2, name=f"{common}-beta"),
    ]
    sandbox = Sandbox(raw)

    first = await create_mcp_tools(sandbox, [], agent_id="build")
    second = await create_mcp_tools(
        Sandbox(list(reversed(raw))), [], agent_id="build"
    )

    assert len(first) == 2
    assert set(first) == set(second)
    assert all(len(name) <= 64 for name in first)
    assert len(set(first)) == 2

    authorized = []

    async def authorize(tool_id, arguments):
        authorized.append((tool_id, arguments))
        return None

    ctx = _ctx(sandbox, authorize)
    for provider_name, info in first.items():
        await info.execute({"value": provider_name, "ignored": None}, ctx)

    assert {call[:2] for call in sandbox.calls} == {
        ("srv", f"{common}-alpha"),
        ("srv", f"{common}-beta"),
    }
    assert len({tool_id for tool_id, _args in authorized}) == 2
    assert all(tool_id.startswith(MCP_CANONICAL_PREFIX) for tool_id, _args in authorized)
    assert all(args == {"value": name} for (_tool, args), name in zip(authorized, first))


@pytest.mark.asyncio
async def test_canonical_deny_filters_before_direct_index_without_hiding_neighbor():
    raw = [_raw_tool(1, name="alpha"), _raw_tool(2, name="beta")]
    denied = _canonical_tool_id("srv", "beta")
    tools = await create_mcp_tools(
        Sandbox(raw),
        [Rule(permission=denied, pattern="*", action="deny")],
        agent_id="build",
    )

    assert len(tools) == 1
    only_executor = next(iter(tools.values())).execute
    assert only_executor._mcp_raw_identity == ("srv", "alpha")


@pytest.mark.asyncio
async def test_ambiguous_legacy_deny_fails_closed_but_canonical_allow_is_exact():
    raw = [
        _raw_tool(1, name="report.v1"),
        _raw_tool(2, name="report/v1"),
    ]
    legacy_collision = "mcp_srv_report_v1"
    selected = _canonical_tool_id("srv", "report.v1")
    rules = [
        Rule(permission=legacy_collision, pattern="*", action="deny"),
        Rule(permission=selected, pattern="*", action="allow"),
    ]

    tools = await create_mcp_tools(
        Sandbox(raw), rules, agent_id="build"
    )

    assert len(tools) == 1
    executor = next(iter(tools.values())).execute
    assert executor._mcp_canonical_id == selected
    assert executor._mcp_raw_identity == ("srv", "report.v1")


@pytest.mark.asyncio
async def test_threshold_uses_permission_filtered_count():
    raw = [_raw_tool(i) for i in range(41)]
    rules = [
        Rule(
            permission=_canonical_tool_id("srv", f"search_fixture_{i}"),
            pattern="*",
            action="deny",
        )
        for i in (0, 1)
    ]
    tools = await create_mcp_tools(Sandbox(raw), rules, agent_id="build")

    assert len(tools) == 39
    assert "mcp_find_tool" not in tools
    assert "mcp_call_tool" not in tools


@pytest.mark.asyncio
async def test_small_catalogue_with_one_oversized_schema_uses_meta_without_truncation():
    sentinel = "OVERSIZED_MCP_SCHEMA_SENTINEL_35d4"
    raw = [_raw_tool(1, name="large")]
    raw[0]["input_schema"]["properties"][sentinel] = {
        "type": "string",
        "description": "x" * 6_000,
    }

    tools = await create_mcp_tools(Sandbox(raw), [], agent_id="build")

    assert set(tools) == {"mcp_find_tool", "mcp_call_tool"}
    assert sentinel not in tools["mcp_find_tool"].description


@pytest.mark.asyncio
async def test_small_catalogue_over_total_definition_budget_uses_meta():
    raw = []
    for index in range(8):
        tool = _raw_tool(index)
        tool["input_schema"]["properties"][f"payload_{index}"] = {
            "type": "string",
            "description": str(index) * 4_500,
        }
        raw.append(tool)

    tools = await create_mcp_tools(Sandbox(raw), [], agent_id="build")

    assert set(tools) == {"mcp_find_tool", "mcp_call_tool"}


@pytest.mark.asyncio
async def test_meta_search_obeys_aggregate_call_id_and_output_limits():
    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    ctx = _ctx(
        sandbox,
        exposure=StepExposure(max_search_calls=1, max_reveals=2, max_result_chars=700),
    )

    first = await tools["mcp_find_tool"].execute(
        {"query": "fixture", "server": "srv"}, ctx
    )
    second = await tools["mcp_find_tool"].execute(
        {"query": "fixture", "server": "srv"}, ctx
    )

    assert first.metadata.get("blocked") is not True
    assert first.output.count("canonical_id:") <= 2
    assert len(first.output) <= 700
    assert len(ctx.exposure.revealed_ids) <= 2
    assert second.metadata["blocked"] is True


@pytest.mark.asyncio
async def test_meta_search_uses_bounded_index_but_call_keeps_full_arguments():
    class CountingProperties(dict):
        visits = 0

        def items(self):
            for item in super().items():
                type(self).visits += 1
                yield item

    late_parameter = "late_parameter_9999"
    properties = CountingProperties({
        **{
            f"parameter_{index:04d}": {
                "type": "string",
                "description": "parameter hint " + ("x" * 1_000),
            }
            for index in range(10_000)
        },
        late_parameter: {
            "type": "string",
            "description": "must stay in the execution contract",
        },
    })
    target = {
        "server": "bounded-server-" + ("s" * 10_000),
        "name": "bounded_index_target_" + ("n" * 10_000),
        "description": "bounded-search " + ("d" * 100_000),
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": [late_parameter] * 10_000,
        },
    }
    target_binding = build_bindings([target])
    CountingProperties.visits = 0
    bounded_index = build_meta_search_index(target_binding)
    assert CountingProperties.visits <= MCP_META_INDEX_PARAMETER_LIMIT
    assert len(bounded_index) == 1
    assert len(bounded_index[0].searchable) <= 402
    assert len(bounded_index[0].description_hint) <= 200
    assert len(bounded_index[0].parameter_details) <= MCP_META_INDEX_PARAMETER_LIMIT

    raw = [target, *[_raw_tool(index) for index in range(40)]]
    sandbox = Sandbox(raw)
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    assert set(tools) == {"mcp_find_tool", "mcp_call_tool"}
    assert len(tools["mcp_find_tool"].description) < 2_000

    # Catalogue digesting may inspect the full contract once. Repeated search
    # must use only the precomputed bounded projection and never revisit it.
    CountingProperties.visits = 0
    ctx = _ctx(sandbox)
    found = await tools["mcp_find_tool"].execute(
        {"query": "bounded-search", "server": ""}, ctx
    )
    assert CountingProperties.visits == 0
    assert len(found.output) <= 2_000
    assert found.output.count("parameter_") <= MCP_META_INDEX_PARAMETER_LIMIT
    assert late_parameter not in found.output

    target_id = _canonical_tool_id(target["server"], target["name"])
    called = await tools["mcp_call_tool"].execute(
        {
            "canonical_id": target_id,
            "arguments": {late_parameter: "preserved"},
        },
        ctx,
    )
    assert called.metadata.get("blocked") is not True
    assert sandbox.calls == [
        (target["server"], target["name"], {late_parameter: "preserved"})
    ]


@pytest.mark.asyncio
async def test_normalization_cache_singleflights_and_does_not_rewalk_same_generation(
    monkeypatch,
):
    from mcp import catalogue as mcp_module

    class CountingProperties(dict):
        visits = 0

        def items(self):
            for item in super().items():
                type(self).visits += 1
                yield item

    properties = CountingProperties({
        f"parameter_{index}": {"type": "string"}
        for index in range(10_000)
    })
    target = {
        "server": "srv",
        "name": "large_cached_schema",
        "description": "cache target",
        "input_schema": {"type": "object", "properties": properties},
    }
    sandbox = ProjectedSandbox(
        [target, *[_raw_tool(index) for index in range(40)]]
    )
    original = mcp_module._build_normalization_artifacts
    builds = 0

    def counted(raw):
        nonlocal builds
        builds += 1
        return original(raw)

    monkeypatch.setattr(mcp_module, "_build_normalization_artifacts", counted)
    first = await asyncio.gather(*[
        create_mcp_tools(sandbox, [], agent_id="build")
        for _ in range(12)
    ])

    assert builds == 1
    assert CountingProperties.visits >= 10_000
    assert all(set(tools) == {"mcp_find_tool", "mcp_call_tool"} for tools in first)

    CountingProperties.visits = 0
    await create_mcp_tools(sandbox, [], agent_id="build")
    assert builds == 1
    assert CountingProperties.visits == 0


@pytest.mark.asyncio
async def test_normalization_cache_filters_permission_after_every_read(monkeypatch):
    from mcp import catalogue as mcp_module

    sentinel = "CACHED_DENIED_MCP_SENTINEL_583c"
    target = _raw_tool(99, name=sentinel)
    target["description"] = sentinel
    raw = [target, *[_raw_tool(index) for index in range(41)]]
    sandbox = ProjectedSandbox(raw)
    original = mcp_module._build_normalization_artifacts
    builds = 0

    def counted(items):
        nonlocal builds
        builds += 1
        return original(items)

    monkeypatch.setattr(mcp_module, "_build_normalization_artifacts", counted)
    allowed = await create_mcp_tools(sandbox, [], agent_id="build")
    denied_id = _canonical_tool_id("srv", sentinel)
    denied = await create_mcp_tools(
        sandbox,
        [Rule(permission=denied_id, pattern="*", action="deny")],
        agent_id="build",
    )
    result = await denied["mcp_find_tool"].execute(
        {"query": sentinel}, _ctx(sandbox)
    )

    assert builds == 1
    assert set(allowed) == set(denied) == {"mcp_find_tool", "mcp_call_tool"}
    assert sentinel not in result.title + result.output


@pytest.mark.asyncio
async def test_normalization_cache_is_scope_generation_and_schema_isolated(monkeypatch):
    from mcp import catalogue as mcp_module

    original = mcp_module._build_normalization_artifacts
    builds = 0

    def counted(items):
        nonlocal builds
        builds += 1
        return original(items)

    monkeypatch.setattr(mcp_module, "_build_normalization_artifacts", counted)
    raw = [_raw_tool(1, name="scoped")]
    sandbox = ProjectedSandbox(raw)

    first = await create_mcp_tools(sandbox, [], agent_id="build")
    await create_mcp_tools(sandbox, [], agent_id="build")
    assert builds == 1

    # Every available isolation dimension participates in the opaque key.
    for attribute, value in (
        ("user_id", "user-b"),
        ("project_id", "project-b"),
        ("sandbox_id", "sandbox-b"),
        ("region", "region-b"),
        ("api_key", "credential-b"),
    ):
        setattr(sandbox._sandbox, attribute, value)
        await create_mcp_tools(sandbox, [], agent_id="build")
    assert builds == 6

    schema = next(iter(first.values())).parameters.model_json_schema()
    schema["properties"]["value"]["type"] = "number"
    same_generation = await create_mcp_tools(sandbox, [], agent_id="build")
    clean = next(iter(same_generation.values())).parameters.model_json_schema()
    assert clean["properties"]["value"]["type"] == "string"

    raw[0]["input_schema"]["properties"]["changed"] = {"type": "boolean"}
    sandbox.set_generation("mcp-generation-b")
    changed = await create_mcp_tools(sandbox, [], agent_id="build")
    changed_schema = next(iter(changed.values())).parameters.model_json_schema()
    assert changed_schema["properties"]["changed"]["type"] == "boolean"
    assert builds == 7


@pytest.mark.asyncio
async def test_normalization_cache_ttl_capacity_and_failure_recovery(monkeypatch):
    from mcp import catalogue as mcp_module

    now = 10.0
    monkeypatch.setattr(mcp_module, "_mcp_normalization_now", lambda: now)
    monkeypatch.setattr(mcp_module, "MCP_NORMALIZATION_CACHE_TTL_SECONDS", 5.0)
    monkeypatch.setattr(mcp_module, "MCP_NORMALIZATION_CACHE_MAX_ENTRIES", 2)
    original = mcp_module._build_normalization_artifacts
    attempts = 0

    def flaky(items):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient normalization failure")
        return original(items)

    monkeypatch.setattr(mcp_module, "_build_normalization_artifacts", flaky)
    first_sandbox = ProjectedSandbox([_raw_tool(1)])
    assert await create_mcp_tools(first_sandbox, [], agent_id="build") == {}
    assert await create_mcp_tools(first_sandbox, [], agent_id="build")
    assert attempts == 2
    assert await create_mcp_tools(first_sandbox, [], agent_id="build")
    assert attempts == 2

    now += 6.0
    assert await create_mcp_tools(first_sandbox, [], agent_id="build")
    assert attempts == 3

    await create_mcp_tools(
        ProjectedSandbox([_raw_tool(2)], generation="generation-2"),
        [],
        agent_id="build",
    )
    await create_mcp_tools(
        ProjectedSandbox([_raw_tool(3)], generation="generation-3"),
        [],
        agent_id="build",
    )
    assert len(mcp_module._MCP_NORMALIZATION_CACHE) <= 2
    assert attempts == 5


@pytest.mark.asyncio
async def test_meta_connect_failure_never_reflects_unbounded_raw_identity():
    import httpx

    sentinel = "RAW_MCP_IDENTITY_SECRET_19af"
    target = {
        "server": sentinel + ("s" * 100_000),
        "name": sentinel + ("n" * 100_000),
        "description": "bounded-failure-target",
        "input_schema": {"type": "object", "properties": {}},
    }
    sandbox = Sandbox([target, *[_raw_tool(index) for index in range(40)]])
    sandbox.raise_call = httpx.ConnectError("tunnel offline")
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    ctx = _ctx(sandbox)
    target_id = _canonical_tool_id(target["server"], target["name"])

    found = await tools["mcp_find_tool"].execute(
        {"query": "bounded-failure-target"}, ctx
    )
    result = await tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, ctx
    )

    assert target_id in found.output
    assert sentinel not in result.title + result.output
    assert target["server"] not in result.title + result.output
    assert target["name"] not in result.title + result.output
    assert target_id in result.title + result.output
    assert len(result.title.encode("utf-8")) <= MCP_FAILURE_IDENTITY_CHARS + 40
    assert len(result.output.encode("utf-8")) <= MCP_FAILURE_MAX_BYTES
    assert {key: value for key, value in result.metadata.items() if key != "duration"} == {
        "truncated": True,
        "identity_redacted": True,
        "error": True,
    }
    assert sandbox.calls == [(target["server"], target["name"], {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
async def test_direct_result_title_never_reflects_unbounded_raw_identity(is_error):
    sentinel = "RAW_DIRECT_MCP_IDENTITY_SECRET_283a"
    target = {
        "server": "srv",
        "name": sentinel + ("n" * 100_000),
        "description": "direct bounded result title",
        "input_schema": {"type": "object", "properties": {}},
    }
    remote_result = {
        "isError": is_error,
        "content": [{"type": "text", "text": "unchanged direct output"}],
    }

    class ResultSandbox(Sandbox):
        async def call_mcp_tool(self, server: str, tool: str, arguments: dict):
            self.calls.append((server, tool, arguments))
            return remote_result

    sandbox = ResultSandbox([target])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    assert set(tools) != {"mcp_find_tool", "mcp_call_tool"}
    result = await next(iter(tools.values())).execute({}, _ctx(sandbox))
    target_id = _canonical_tool_id(target["server"], target["name"])

    assert result.title == f"{'Error: ' if is_error else ''}{target_id}"
    assert sentinel not in result.title
    assert target["name"] not in result.title
    assert result.output == json.dumps(remote_result, ensure_ascii=False, default=str)
    assert sandbox.calls == [(target["server"], target["name"], {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
async def test_meta_result_title_never_reflects_unbounded_raw_identity(is_error):
    sentinel = "RAW_META_MCP_IDENTITY_SECRET_b717"
    target = {
        "server": sentinel + ("s" * 100_000),
        "name": sentinel + ("n" * 100_000),
        "description": "meta bounded result title",
        "input_schema": {"type": "object", "properties": {}},
    }
    remote_result = {
        "isError": is_error,
        "content": [{"type": "text", "text": "unchanged meta output"}],
    }

    class ResultSandbox(Sandbox):
        async def call_mcp_tool(self, server: str, tool: str, arguments: dict):
            self.calls.append((server, tool, arguments))
            return remote_result

    sandbox = ResultSandbox([target, *[_raw_tool(index) for index in range(40)]])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    ctx = _ctx(sandbox)
    target_id = _canonical_tool_id(target["server"], target["name"])
    await tools["mcp_find_tool"].execute({"query": "bounded result title"}, ctx)
    result = await tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, ctx
    )

    assert result.title == f"{'Error: ' if is_error else ''}{target_id}"
    assert sentinel not in result.title
    assert target["server"] not in result.title
    assert target["name"] not in result.title
    assert result.output == json.dumps(remote_result, ensure_ascii=False, default=str)
    assert sandbox.calls == [(target["server"], target["name"], {})]


@pytest.mark.asyncio
async def test_meta_index_never_leaks_or_executes_denied_tool():
    sentinel = "DENIED_MCP_SENTINEL_7d12"
    raw = [_raw_tool(i) for i in range(42)]
    raw[-1] = {
        "server": f"server-{sentinel}",
        "name": f"tool-{sentinel}",
        "description": f"description-{sentinel}",
        "input_schema": {
            "type": "object",
            "properties": {sentinel: {"type": "string"}},
        },
    }
    denied_id = _canonical_tool_id(raw[-1]["server"], raw[-1]["name"])
    sandbox = Sandbox(raw)
    tools = await create_mcp_tools(
        sandbox,
        [Rule(permission=denied_id, pattern="*", action="deny")],
        agent_id="build",
    )
    assert set(tools) == {"mcp_find_tool", "mcp_call_tool"}
    assert sentinel not in tools["mcp_find_tool"].description

    ctx = _ctx(sandbox)
    found = await tools["mcp_find_tool"].execute(
        {"query": sentinel, "server": ""}, ctx
    )
    guessed = await tools["mcp_call_tool"].execute(
        {"canonical_id": denied_id, "arguments": {"secret": sentinel}}, ctx
    )

    assert sentinel not in found.title + found.output + str(found.metadata)
    assert guessed.metadata["error_code"] == "invalid_arguments"
    assert sentinel not in guessed.title + guessed.output
    assert sandbox.calls == []


@pytest.mark.parametrize("meta", [False, True], ids=["direct", "discovered"])
async def test_declared_mcp_schema_blocks_the_entire_batch_before_dispatch(state, meta):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now
    from tool.framework.batch import batch_tool

    target = _raw_tool(0)
    target["input_schema"] = {
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/choice"}, "note": {"type": ["null", "string"]}},
        "$defs": {"choice": {"type": "integer", "enum": [1, 2]}},
        "required": ["value", "note"],
    }
    sandbox = Sandbox([target, *([_raw_tool(i) for i in range(1, 41)] if meta else [])])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    ctx = _ctx(sandbox, session_id="s1", user_id="u1", message_id="m-mcp-schema", _tool_execution_lookup=tools)
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id="s1", user_id="u1", role="assistant", created_at=now()))
    hooks = ToolHooks("s1", "u1")
    hooks.authorize_tool = lambda *_args, **_kwargs: _allow()
    batches = iter(range(100))

    async def run_batch(invocations):
        ctx.part_id = f"batch-{next(batches)}"
        ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
        return await batch_tool.execute({"invocations": invocations}, ctx)

    identity = _canonical_tool_id("srv", target["name"])
    name = "mcp_call_tool" if meta else next(iter(tools))

    def invocation(arguments):
        params = {"canonical_id": identity, "arguments": arguments} if meta else arguments
        return {"tool": name, "parameters": params}

    valid = {"value": 1, "note": None}
    if meta:
        guessed = await run_batch([invocation({})])
        assert "Use mcp_find_tool first" in guessed.output
        assert sandbox.calls == []
        found = await tools["mcp_find_tool"].execute({"query": target["name"]}, ctx)
        assert identity in found.output
    for invalid in ({"note": None}, {"value": "1", "note": None}, {"value": 3, "note": None}):
        result = await run_batch([invocation(valid), invocation(invalid)])
        assert result.metadata["failed_count"] == 2
        assert "Invalid input" in result.output
        assert sandbox.calls == []
    result = await run_batch([invocation(valid)])
    assert result.metadata["completed_count"] == 1
    assert sandbox.calls == [("srv", target["name"], valid)]


@pytest.mark.parametrize("deny_second", [False, True])
async def test_batch_grants_exact_mcp_arguments_before_first_send(state, deny_second):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now
    from tool.framework.batch import batch_tool

    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    names = ["search_fixture_12", "search_fixture_30"]
    ids = [_canonical_tool_id("srv", name) for name in names]
    grants = []

    async def authorize(tool_id, args):
        if tool_id in ids:
            assert sandbox.calls == []
            grants.append((tool_id, args))
            if deny_second and tool_id == ids[1]:
                return ToolResult(title="Permission denied", metadata={"blocked": True})
        return None

    ctx = _ctx(sandbox, authorize, session_id="s1", user_id="u1", _tool_execution_lookup=tools)
    ctx.message_id, ctx.part_id = "m-mcp-batch", "parent"
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id="s1", user_id="u1", role="assistant", created_at=now()))
    hooks = ToolHooks("s1", "u1")
    hooks.authorize_tool = authorize
    ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
    children = []
    for name, identity in zip(names, ids, strict=True):
        found = await tools["mcp_find_tool"].execute({"query": name}, ctx)
        assert identity in found.output
        children.append({"tool": "mcp_call_tool", "parameters": {
            "canonical_id": identity, "arguments": json.dumps({"value": name})}})
    result = await batch_tool.execute({"invocations": children}, ctx)
    assert grants == [(identity, {"value": name}) for name, identity in zip(names, ids, strict=True)]
    assert sandbox.calls == ([] if deny_second else [("srv", name, {"value": name}) for name in names])
    assert result.metadata["failed_count"] == (2 if deny_second else 0)


@pytest.mark.parametrize("dialect", ["responses", "litellm"])
async def test_direct_mcp_advertises_the_array_item_schema_it_executes(dialect):
    from agent.model.tool_payload import build_tool_definitions
    from jsonschema import Draft202012Validator

    tool = _raw_tool(0)
    tool["input_schema"] = {
        "type": "object", "$defs": {"record": {"type": "object", "required": ["n"],
                                               "properties": {"n": {"type": "integer"}}}},
        "properties": {"values": {"type": "array", "items": {"$ref": "#/$defs/record"}}},
        "required": ["values"],
    }
    sandbox = Sandbox([tool])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    definition, = build_tool_definitions(tools, dialect)
    schema = definition.get("function", definition)["parameters"]
    payload = {"values": [{"n": 7}]}
    assert Draft202012Validator(schema).is_valid(payload)
    assert not Draft202012Validator(schema).is_valid({"values": ["wrong"]})
    await next(iter(tools.values())).execute(payload, _ctx(sandbox))
    assert sandbox.calls == [("srv", tool["name"], payload)]


@pytest.mark.asyncio
async def test_meta_call_requires_exact_discovery_and_authorizes_canonical_args():
    raw = [_raw_tool(i) for i in range(41)]
    sandbox = Sandbox(raw)
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_17")
    authorized = []

    async def authorize(tool_id, arguments):
        authorized.append((tool_id, arguments))
        return None

    ctx = _ctx(sandbox)
    hooks = ToolHooks("session-a", "user-a")
    hooks.authorize_tool = authorize
    call = tools["mcp_call_tool"]

    def dispatch(arguments):
        return hooks.wrap_execute(call.id, call.execute, arguments, ctx, tool_info=call)

    guessed = await dispatch({"canonical_id": target_id, "arguments": {"value": "before"}})
    fuzzy = await dispatch({"canonical_id": "search_fixture_17", "arguments": {}})
    assert "Use mcp_find_tool first" in guessed.output
    assert guessed.metadata["error_code"] == fuzzy.metadata["error_code"] == "invalid_arguments"
    assert sandbox.calls == []
    assert authorized == []

    found = await tools["mcp_find_tool"].execute(
        {"query": "fixture_17", "server": "srv"}, ctx
    )
    assert target_id in found.output
    sent = {"canonical_id": target_id, "arguments": {"value": "after", "drop": None}}
    result = await dispatch(sent)

    assert result.metadata.get("blocked") is not True
    # The meta tool's own permission, then the discovered tool's, once, on what is sent.
    assert authorized == [("mcp_call_tool", sent), (target_id, {"value": "after"})]
    assert sandbox.calls == [("srv", "search_fixture_17", {"value": "after"})]


@pytest.mark.asyncio
async def test_discovery_evidence_survives_per_step_tool_reconstruction():
    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    first_step = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_12")
    ctx = _ctx(sandbox)
    await first_step["mcp_find_tool"].execute({"query": "fixture_12"}, ctx)

    second_step = await create_mcp_tools(sandbox, [], agent_id="build")
    result = await second_step["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {"value": "next-step"}},
        ctx,
    )

    assert result.metadata.get("blocked") is not True
    assert sandbox.calls == [
        ("srv", "search_fixture_12", {"value": "next-step"})
    ]


@pytest.mark.asyncio
async def test_discovery_evidence_unwraps_snapshot_but_isolates_real_sandboxes():
    class RuntimeSandbox:
        # Deliberately identical across the two live objects: isolation must not
        # rely on an endpoint being globally unique.
        base_url = "http://shared-action.test"

        def __init__(self):
            self.calls: list[tuple[str, str, dict]] = []

        async def call_mcp_tool(self, server: str, tool: str, arguments: dict):
            self.calls.append((server, tool, arguments))
            return {"isError": False, "content": [{"type": "text", "text": "ok"}]}

    raw = [_raw_tool(index) for index in range(41)]
    snapshot = {
        "boot_id": "boot-a",
        "mcp_generation": "mcp-generation-a",
        "generation": "catalogue-generation-a",
        "skills": [],
        "mcp_tools": raw,
        "mcp_resources": [],
    }
    real = RuntimeSandbox()
    first_step = await create_mcp_tools(
        _CatalogueSnapshotSandbox(real, snapshot, skills_confirmed=True), [], agent_id="build"
    )
    target_id = _canonical_tool_id("srv", "search_fixture_17")
    ctx = _ctx(real)

    found = await first_step["mcp_find_tool"].execute(
        {"query": "fixture_17", "server": "srv"}, ctx
    )
    assert target_id in found.output

    # A new per-step snapshot wrapper around the same real client must retain
    # the evidence recorded by the preceding search.
    second_step = await create_mcp_tools(
        _CatalogueSnapshotSandbox(real, snapshot, skills_confirmed=True), [], agent_id="build"
    )
    called = await second_step["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {"value": "same-client"}},
        ctx,
    )
    assert called.metadata.get("blocked") is not True
    assert real.calls == [
        ("srv", "search_fixture_17", {"value": "same-client"})
    ]

    # A distinct live client with the same public URL cannot reuse that bearer
    # evidence.
    other_real = RuntimeSandbox()
    isolated = await second_step["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, _ctx(other_real)
    )
    assert isolated.metadata["blocked"] is True
    assert other_real.calls == []


@pytest.mark.asyncio
async def test_call_time_underlying_authorization_can_block_execution():
    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_5")

    async def deny(_tool_id, _arguments):
        return ToolResult(
            title="Permission denied",
            output="blocked",
            metadata={"blocked": True},
        )

    ctx = _ctx(sandbox, deny)
    await tools["mcp_find_tool"].execute({"query": "fixture_5"}, ctx)
    result = await tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {"value": "x"}}, ctx
    )

    assert result.title == "Permission denied"
    assert sandbox.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("user_id", "user-b"),
        ("project_id", "project-b"),
        ("session_id", "session-b"),
        ("run_id", "run-b"),
    ],
)
async def test_discovery_evidence_is_bound_to_context_scope(field, other):
    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_9")
    original = _ctx(sandbox)
    await tools["mcp_find_tool"].execute({"query": "fixture_9"}, original)

    changed = replace(original, **{field: other})
    result = await tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, changed
    )

    assert result.metadata["blocked"] is True
    assert sandbox.calls == []


@pytest.mark.asyncio
async def test_evidence_is_bound_to_agent_sandbox_generation_and_schema_digest():
    raw = [_raw_tool(i) for i in range(41)]
    sandbox = Sandbox(raw)
    build_tools = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_3")
    ctx = _ctx(sandbox)
    await build_tools["mcp_find_tool"].execute({"query": "fixture_3"}, ctx)

    other_agent_tools = await create_mcp_tools(sandbox, [], agent_id="plan")
    other_agent = await other_agent_tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, ctx
    )

    other_sandbox = Sandbox(raw, sandbox_id="sandbox-b")
    sandbox_changed = await build_tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, _ctx(other_sandbox)
    )

    refreshed = [dict(item) for item in raw]
    refreshed[3] = {
        **refreshed[3],
        "description": "schema generation changed",
        "input_schema": {
            "type": "object",
            "properties": {"new_value": {"type": "integer"}},
        },
    }
    refreshed_tools = await create_mcp_tools(
        Sandbox(refreshed, sandbox_id="sandbox-a"), [], agent_id="build"
    )
    generation_changed = await refreshed_tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, ctx
    )

    assert other_agent.metadata["blocked"] is True
    assert sandbox_changed.metadata["blocked"] is True
    assert generation_changed.metadata["blocked"] is True
    assert sandbox.calls == []
    assert other_sandbox.calls == []


@pytest.mark.asyncio
async def test_expired_evidence_cannot_execute():
    sandbox = Sandbox([_raw_tool(i) for i in range(41)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    target_id = _canonical_tool_id("srv", "search_fixture_7")
    ctx = _ctx(sandbox)
    await tools["mcp_find_tool"].execute({"query": "fixture_7"}, ctx)
    for key in list(_DISCOVERY_EVIDENCE):
        _DISCOVERY_EVIDENCE[key] = 0.0

    result = await tools["mcp_call_tool"].execute(
        {"canonical_id": target_id, "arguments": {}}, ctx
    )
    assert result.metadata["blocked"] is True
    assert sandbox.calls == []


def test_ambiguous_canonical_digest_fails_closed(monkeypatch):
    forced = MCP_CANONICAL_PREFIX + "a" * 52
    monkeypatch.setattr("mcp.catalogue._canonical_tool_id", lambda _server, _name: forced)
    bindings = build_bindings([
        _raw_tool(1, server="one", name="alpha"),
        _raw_tool(2, server="two", name="beta"),
    ])
    assert bindings == []


@pytest.mark.asyncio
async def test_merge_passes_rules_and_never_overwrites_platform_namespace(monkeypatch):
    captured = {}

    class Params:
        @classmethod
        def model_json_schema(cls):
            return {"type": "object", "properties": {}}

    async def execute(_args, _ctx):
        return ToolResult(title="mcp")

    async def fake_create(_sandbox, ruleset, *, agent_id):
        captured["ruleset"] = ruleset
        captured["agent_id"] = agent_id
        return {
            "mcp_collision": ToolInfo(
                id="mcp_collision", parameters=Params, description="mcp", execute=execute
            )
        }

    monkeypatch.setattr("mcp.mcp_tool.create_mcp_tools", fake_create)
    original = ToolInfo(
        id="mcp_collision", parameters=Params, description="platform", execute=execute
    )
    rules = [Rule(permission="mcp:*", pattern="*", action="deny")]
    tools = {"mcp_collision": original}

    result = await merge_sandbox_tools(
        tools, Sandbox([]), rules, agent_id="build"
    )

    assert result["mcp_collision"] is original
    assert captured == {"ruleset": rules, "agent_id": "build"}


@pytest.mark.asyncio
async def test_merge_never_installs_partial_meta_pair_over_platform_tool(monkeypatch):
    class Params:
        @classmethod
        def model_json_schema(cls):
            return {"type": "object", "properties": {}}

    async def execute(_args, _ctx):
        return ToolResult(title="ok")

    async def fake_create(_sandbox, _ruleset, *, agent_id):
        assert agent_id == "build"
        return {
            name: ToolInfo(
                id=name, parameters=Params, description=name, execute=execute
            )
            for name in ("mcp_find_tool", "mcp_call_tool")
        }

    monkeypatch.setattr("mcp.mcp_tool.create_mcp_tools", fake_create)
    platform_find = ToolInfo(
        id="mcp_find_tool",
        parameters=Params,
        description="platform",
        execute=execute,
    )
    result = await merge_sandbox_tools(
        {"mcp_find_tool": platform_find}, Sandbox([]), [], agent_id="build"
    )

    assert result == {"mcp_find_tool": platform_find}


@pytest.mark.asyncio
async def test_success_and_failure_logs_never_contain_argument_values(monkeypatch):
    sentinel = "SECRET_ARGUMENT_SENTINEL_92b1"
    sandbox = Sandbox([_raw_tool(1, name="safe_tool")])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    messages = []

    def capture(message, *args, **_kwargs):
        messages.append(message % args if args else str(message))

    monkeypatch.setattr("mcp.mcp_tool.log.info", capture)
    monkeypatch.setattr("mcp.mcp_tool.log.error", capture)
    info = next(iter(tools.values()))
    ctx = _ctx(sandbox)
    await info.execute({"value": sentinel}, ctx)
    sandbox.raise_call = RuntimeError(f"rejected {sentinel}")
    await info.execute({"value": sentinel}, ctx)

    assert sentinel not in "\n".join(messages)
    assert any("argument_count=1" in message for message in messages)


@pytest.mark.parametrize("overflow", [False, True], ids=["switch_off", "switch_on"])
@pytest.mark.parametrize("meta", [False, True], ids=["direct", "discovered"])
async def test_a_large_result_is_bounded_by_the_common_path_and_leaves_only_prunable_files(
        meta, overflow, monkeypatch, tmp_path):
    """Defect 16: MCP wrote tool_<ULID>.json beside a .txt view, whatever the
    overflow switch said, and the prune deletes only tool_<ULID>.txt."""
    import core.config as config_mod
    import tool.framework.truncation as truncation
    from core.config import AgentTuningConfig, OpenBoxConfig

    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(
        agent_tuning=AgentTuningConfig(tool_output_overflow_in_sandbox=overflow)))
    remote_result = {"isError": True, "content": [{"type": "text", "text": "剧本" * MAX_BYTES}]}
    raw = json.dumps(remote_result, ensure_ascii=False)

    class Remote(Sandbox):
        contents: dict[str, str] = {}

        async def call_mcp_tool(self, *args):
            return remote_result

        async def write_file(self, path, content):
            if not overflow:
                pytest.fail("A result was written to the sandbox with the overflow switch off")
            self.contents[path] = content

    sandbox = Remote([_raw_tool(i) for i in range(42 if meta else 1)])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    ctx = _ctx(sandbox)
    args = {}
    if meta:
        await tools["mcp_find_tool"].execute({"query": "fixture_0"}, ctx)
        call = tools["mcp_call_tool"]
        args = {"canonical_id": _canonical_tool_id("srv", "search_fixture_0"), "arguments": {}}
    else:
        call, = tools.values()
    hooks = ToolHooks("session-a", "user-a")
    hooks.authorize_tool = lambda *_args, **_kwargs: _allow()
    files = sandbox
    files.contents = {}
    result = await hooks.wrap_execute(call.id, call.execute, args, ctx, tool_info=call)

    assert result.metadata["truncated"] is True and result.metadata["error"] is True
    assert len(result.output.encode("utf-8")) <= MAX_BYTES
    assert "omitted from the middle of this output" in result.output
    if not overflow:
        assert files.contents == {}
        return
    # One file, named as the prune expects, holding the whole result.
    path, = files.contents
    directory, _, name = path.rpartition("/")
    assert directory == f"{truncation.SANDBOX_OVERFLOW_DIR}/session-a"
    assert truncation._OVERFLOW_FILE.fullmatch(name)
    assert files.contents[path] == raw and path in result.output


# --- One dispatch path: validation, permission and failure (plan section 5) ---------


def _step_binding(tools: dict[str, ToolInfo]):
    """The step binding production builds: executors by canonical ID, wire names mapped to it."""
    from tests.support.step_binding import step_binding
    return step_binding(tools, lookup={info.canonical_id: info for info in tools.values()},
                        names={name: info.canonical_id for name, info in tools.items()})


def _tool_call(name: str, args: dict, call_id: str = "mcp-call") -> list[dict]:
    return [{"type": "tool_call", "tool": name, "args": args, "call_id": call_id, "invalid": False},
            {"type": "finish", "reason": "tool_calls", "usage": {}}]


async def test_a_null_optional_argument_is_authorized_once_before_the_call_starts(monkeypatch, processor_spy):
    """Defect 15: the hooks authorized the raw arguments, the executor dropped
    the null optional one and authorized again, after TOOL_RUNNING."""
    from tests.unit.test_processor_tool_concurrency import run_step, stream_of

    target = _raw_tool(0, name="create_issue")
    target["input_schema"] = {"type": "object", "required": ["title"],
                              "properties": {"title": {"type": "string"}, "body": {"type": "string"}}}
    sandbox = Sandbox([target])
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    (name, info), = tools.items()
    _saves, events = processor_spy
    grants = []

    async def authorize(tool_id, args, **_kwargs):
        grants.append((tool_id, args, [event for event, _ in events].count("tool.running")))
        return None

    hooks = ToolHooks("session", "user")
    hooks.authorize_tool = authorize
    ctx = _ctx(sandbox, session_id="session", user_id="user")
    await run_step(monkeypatch, tools=tools, hooks=hooks, ctx=ctx, abort=asyncio.Event(),
                   stream=stream_of(_tool_call(name, {"title": "t", "body": None})), binding=_step_binding(tools))

    assert grants == [(info.canonical_id, {"title": "t"}, 0)]
    assert sandbox.calls == [("srv", "create_issue", {"title": "t"})]


@pytest.mark.parametrize(("names", "rule", "asks"), [
    (["alpha"], "mcp_srv_alpha", True),
    # A shared legacy name: an exact ask cannot pick one tool, a wildcard applies to all.
    (["report.v1", "report/v1"], "mcp_srv_report_v1", False),
    (["report.v1", "report/v1"], "mcp_srv_report_*", True),
], ids=["unique", "shared_exact", "shared_wildcard"])
async def test_a_legacy_name_ask_rule_asks_at_call_time(monkeypatch, processor_spy, names, rule, asks):
    """Defect 13: the catalogue kept a tool under a legacy-name ask rule, then the
    call was authorized under its canonical ID only, which the rule never named."""
    from permission import permission as perm_mod
    from tests.unit.test_processor_tool_concurrency import run_step, stream_of

    asked = []

    async def check(*, permission, patterns, config_rules, **_kwargs):
        if any(perm_mod.evaluate(permission, pattern, config_rules).action == "ask" for pattern in patterns):
            asked.append(permission)
            raise perm_mod.PermissionRejectedError()

    monkeypatch.setattr(perm_mod, "check", check)
    rules = [Rule(permission="*", pattern="*", action="allow"), Rule(permission=rule, pattern="*", action="ask")]
    sandbox = Sandbox([_raw_tool(index, name=name) for index, name in enumerate(names)])
    tools = await create_mcp_tools(sandbox, rules, agent_id="build")
    name, info = next((name, info) for name, info in tools.items()
                      if info.execute._mcp_raw_identity == ("srv", names[0]))
    await run_step(monkeypatch, tools=tools, hooks=ToolHooks("session", "user", config_rules=rules),
                   ctx=_ctx(sandbox, session_id="session", user_id="user"), abort=asyncio.Event(),
                   stream=stream_of(_tool_call(name, {"value": "x"})), binding=_step_binding(tools))

    assert asked == ([info.canonical_id] if asks else [])
    assert sandbox.calls == ([] if asks else [("srv", names[0], {"value": "x"})])


@pytest.mark.parametrize("meta", [False, True], ids=["direct", "discovered"])
async def test_an_mcp_failure_ends_the_call_as_failed(meta):
    """Defect 14: a timed-out or missing-sandbox MCP call ended as completed."""
    import httpx

    sandbox = Sandbox([_raw_tool(i) for i in range(41 if meta else 1)])
    sandbox.raise_call = httpx.ReadTimeout("")
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    hooks = ToolHooks("session-a", "user-a")
    hooks.authorize_tool = lambda *_args, **_kwargs: _allow()
    ctx = _ctx(sandbox)
    if meta:
        await tools["mcp_find_tool"].execute({"query": "fixture_0"}, ctx)
        call = tools["mcp_call_tool"]
        args = {"canonical_id": _canonical_tool_id("srv", "search_fixture_0"), "arguments": {}}
    else:
        call, = tools.values()
        args = {}

    results = [await hooks.wrap_execute(call.id, call.execute, args, ctx, tool_info=call)]
    assert "timed out" in results[0].output
    if not meta:
        # A discovered call is validated against the sandbox that discovered it.
        results.append(await hooks.wrap_execute(call.id, call.execute, args, _ctx(None), tool_info=call))
        assert "No sandbox available" in results[1].output
    for result in results:
        # Set only when the terminal event is the failed one (ToolDispatchOutcome.for_result).
        assert result.metadata["error"] is True
        assert result.metadata["failure_code"] == "tool_reported_error"


@pytest.mark.parametrize("stop", ["revoked", "lease_lost"])
async def test_an_mcp_call_reraises_a_stop_signal(stop):
    """Defect 14: a revoked run or a lost lease during the MCP call became an
    ordinary "MCP tool error" result, and the run went on to its next fence."""
    from agent.run_fence import LeaseLostError
    from agent.run_fence import RunRevoked

    error = (RunRevoked(SimpleNamespace(run_id="mcp-stop-signal"), "superseded", "MCP call")
             if stop == "revoked" else LeaseLostError("lease lost"))
    sandbox = Sandbox([_raw_tool(0)])
    sandbox.raise_call = error
    tools = await create_mcp_tools(sandbox, [], agent_id="build")
    (_name, call), = tools.items()
    hooks = ToolHooks("session-a", "user-a")
    hooks.authorize_tool = lambda *_args, **_kwargs: _allow()

    with pytest.raises(type(error)):
        await hooks.wrap_execute(call.id, call.execute, {}, _ctx(sandbox), tool_info=call)
    assert len(sandbox.calls) == 1
