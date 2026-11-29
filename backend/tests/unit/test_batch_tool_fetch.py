"""B4: fetch several deferred tools by exact name in one call (agent_tuning.batch_tool_fetch).

The reveal rules of the deferred-loading plan hold: only the step's discovery
frontier is revealed, nothing becomes callable in this response, unknown,
denied and hidden names get the same words, the per-step limits are unchanged.
"""
import pytest
from pydantic import BaseModel

import core.config as config_mod
from agent.tool_exposure import SAME_RESPONSE_SAFE_TOOL_IDS_V1, build_eligible_catalog
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.capability_search import (
    BATCH_FETCH_DESCRIPTION,
    CapabilitySearchArgs,
    capability_search_tool,
    execute_capability_search,
)
from tool.tool import ToolContext, ToolInfo, ToolResult


class Args(BaseModel):
    target: str = ""


async def _noop(args, ctx):
    return ToolResult(title="ok", output="ok")


def _catalogue(*names):
    return build_eligible_catalog({
        name: ToolInfo(id=name, description=f"Use {name} for its own job. More detail follows here.",
                       parameters=Args, execute=_noop)
        for name in names
    })


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields)))

    return install


def _ctx(catalogue, observed, *, discovery=None, available=(), refuse_over=None, workspace_id="ws"):
    async def commit(ids, generation, digests):
        if refuse_over is not None and len(ids) > refuse_over:
            raise ValueError("Requested tool schemas cannot fit the next step's definition budget")
        observed.append(ids)

    return ToolContext(
        session_id="session_1", user_id="user_1", run_id="run_1", workspace_id=workspace_id,
        available_tools=frozenset(available),
        _capability_catalog=catalogue,
        _capability_discovery_ids=frozenset(discovery if discovery is not None else catalogue.entries),
        _commit_tool_reveal=commit,
    )


async def test_switch_off_keeps_the_search_blocks(tuning):
    tuning()
    catalogue = _catalogue("web_search", "web_fetch")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(names=["web_search", "web_fetch"]),
                                             _ctx(catalogue, observed))
    assert observed == [("web_search", "web_fetch")]
    assert "typed schema will be available on the next step" in result.output


async def test_several_names_are_fetched_in_one_call_one_line_each(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("web_search", "web_fetch", "cron", "read")
    observed = []
    ctx = _ctx(catalogue, observed, discovery={"web_search", "web_fetch", "cron"}, available={"read"})
    result = await execute_capability_search(
        CapabilitySearchArgs(names=["web_search", "cron", "web_fetch", "read", "secret_denied"]), ctx)
    assert observed == [("web_search", "cron", "web_fetch")]
    assert result.metadata == {"count": 3}
    lines = result.output.splitlines()
    assert lines[0].startswith("Fetched")
    assert lines[1].startswith("- web_search: Use web_search for its own job.")
    assert "Already callable now: read" in result.output
    assert "secret_denied" not in result.output
    assert "1 of the requested names" in result.output
    assert ctx._capability_revealed_ids == {"web_search", "cron", "web_fetch"}
    # Nothing becomes callable in this response.
    assert ctx.available_tools == frozenset({"read"})


async def test_what_does_not_fit_the_next_step_is_left_for_later(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("a_tool", "b_tool", "c_tool")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(names=["c_tool", "a_tool", "b_tool"]),
                                             _ctx(catalogue, observed, refuse_over=2))
    assert observed == [("c_tool", "a_tool")]
    assert "definition budget is full: b_tool" in result.output


async def test_a_single_name_that_cannot_fit_still_fails_as_before(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("a_tool")
    with pytest.raises(ValueError):
        await execute_capability_search(CapabilitySearchArgs(names=["a_tool"]),
                                        _ctx(catalogue, [], refuse_over=0))


async def test_the_step_reveal_limit_still_applies(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("a1", "a2", "a3", "a4", "a5")
    observed = []
    ctx = _ctx(catalogue, observed)
    ctx._capability_max_reveals = 2
    result = await execute_capability_search(CapabilitySearchArgs(names=["a1", "a2", "a3"]), ctx)
    assert observed == [("a1", "a2")]
    assert "fetch limit is reached: a3" in result.output
    again = await execute_capability_search(CapabilitySearchArgs(names=["a1"]), ctx)
    assert again.metadata.get("blocked") is True


async def test_names_already_fetched_this_step_are_not_fetched_twice(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("a1", "a2")
    observed = []
    ctx = _ctx(catalogue, observed)
    await execute_capability_search(CapabilitySearchArgs(names=["a1"]), ctx)
    result = await execute_capability_search(CapabilitySearchArgs(names=["a1", "a2"]), ctx)
    assert observed == [("a1",), ("a2",)]
    assert "Already fetched in this step: a1" in result.output


async def test_unknown_denied_and_hidden_names_read_the_same(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("visible_hidden", "other")
    outputs = []
    for name in ("never_registered", "visible_hidden"):
        ctx = _ctx(catalogue, [], discovery={"other"})
        outputs.append((await execute_capability_search(CapabilitySearchArgs(names=[name]), ctx)).output)
    assert outputs[0] == outputs[1]


async def test_a_query_without_names_keeps_lexical_search(tuning):
    tuning(batch_tool_fetch=True)
    catalogue = _catalogue("web_search", "cron")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(query="web_search"), _ctx(catalogue, observed))
    assert observed == [("web_search",)]
    assert "typed schema will be available on the next step" in result.output


async def test_the_workspace_list_scopes_the_switch(tuning):
    tuning(batch_tool_fetch=True, workspaces=["ws_internal"])
    catalogue = _catalogue("cron")
    outside = await execute_capability_search(CapabilitySearchArgs(names=["cron"]),
                                              _ctx(catalogue, [], workspace_id="ws_customer"))
    inside = await execute_capability_search(CapabilitySearchArgs(names=["cron"]),
                                             _ctx(catalogue, [], workspace_id="ws_internal"))
    assert "typed schema" in outside.output
    assert inside.output.startswith("Fetched")


async def test_resolution_swaps_only_the_description_while_on(tuning):
    from agent.agent import AGENTS
    from agent.tool_resolution import resolve_step_tools
    from tool import registry

    registry.register_builtin_tools(load_custom=False)
    tuning()
    off = await resolve_step_tools(AGENTS["build"], None, [], workspace_id="ws")
    tuning(batch_tool_fetch=True)
    on = await resolve_step_tools(AGENTS["build"], None, [], workspace_id="ws")
    assert off["capability_search"].description == capability_search_tool.description
    assert on["capability_search"].description == BATCH_FETCH_DESCRIPTION
    assert on["capability_search"].parameters is off["capability_search"].parameters
    assert on["capability_search"].execute is off["capability_search"].execute
    assert set(on) == set(off)


def test_the_same_reply_allowlist_is_unchanged():
    assert SAME_RESPONSE_SAFE_TOOL_IDS_V1 == frozenset({"read", "glob", "grep", "todo_read"})
