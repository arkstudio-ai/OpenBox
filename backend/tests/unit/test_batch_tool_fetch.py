"""B4: fetch several deferred tools by exact name in one call.

The reveal rules of the deferred-loading plan hold: only the step's discovery
frontier is revealed, nothing becomes callable in this response, unknown,
denied and hidden names get the same words, the per-step limits are unchanged.
"""
import pytest
from pydantic import BaseModel

from agent.tools.exposure import (
    SAME_RESPONSE_SAFE_TOOL_IDS_V1,
    RevealBudgetExceeded,
    build_eligible_catalog,
)
from tool.framework.capability_search import (
    CapabilitySearchArgs,
    capability_search_tool,
    execute_capability_search,
)
from tool.framework.tool import ToolContext, ToolInfo, ToolResult
from tool.framework.step_exposure import StepExposure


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


def _ctx(catalogue, observed, *, discovery=None, available=(), refuse_over=None, too_large=(), attempts=None):
    async def commit(ids, generation, digests):
        if attempts is not None:
            attempts.append(ids)
        if (refuse_over is not None and len(ids) > refuse_over) or set(ids) & set(too_large):
            raise RevealBudgetExceeded("Requested tool schemas cannot fit the next step's definition budget")
        observed.append(ids)

    return ToolContext(
        session_id="session_1", user_id="user_1", run_id="run_1", workspace_id="ws",
        available_tools=frozenset(available),
        exposure=StepExposure(
            catalog=catalogue,
            discovery_ids=frozenset(discovery if discovery is not None else catalogue.entries),
            commit_reveal=commit,
        ),
    )


async def test_several_names_are_fetched_in_one_call_one_line_each():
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
    assert ctx.exposure.revealed_ids == {"web_search", "cron", "web_fetch"}
    # Nothing becomes callable in this response.
    assert ctx.available_tools == frozenset({"read"})


async def test_what_does_not_fit_the_next_step_is_left_for_later():
    catalogue = _catalogue("a_tool", "b_tool", "c_tool")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(names=["c_tool", "a_tool", "b_tool"]),
                                             _ctx(catalogue, observed, refuse_over=2))
    assert observed == [("c_tool", "a_tool")]
    assert "definition budget is full: b_tool" in result.output


async def test_a_single_name_that_cannot_fit_still_fails_as_before():
    catalogue = _catalogue("a_tool")
    with pytest.raises(ValueError):
        await execute_capability_search(CapabilitySearchArgs(names=["a_tool"]),
                                        _ctx(catalogue, [], refuse_over=0))


async def test_the_step_reveal_limit_still_applies():
    catalogue = _catalogue("a1", "a2", "a3", "a4", "a5")
    observed = []
    ctx = _ctx(catalogue, observed)
    ctx.exposure.max_reveals = 2
    result = await execute_capability_search(CapabilitySearchArgs(names=["a1", "a2", "a3"]), ctx)
    assert observed == [("a1", "a2")]
    assert "fetch limit is reached: a3" in result.output
    again = await execute_capability_search(CapabilitySearchArgs(names=["a1"]), ctx)
    assert again.metadata.get("blocked") is True


async def test_names_already_fetched_this_step_are_not_fetched_twice():
    catalogue = _catalogue("a1", "a2")
    observed = []
    ctx = _ctx(catalogue, observed)
    await execute_capability_search(CapabilitySearchArgs(names=["a1"]), ctx)
    result = await execute_capability_search(CapabilitySearchArgs(names=["a1", "a2"]), ctx)
    assert observed == [("a1",), ("a2",)]
    assert "Already fetched in this step: a1" in result.output


async def test_unknown_denied_and_hidden_names_read_the_same():
    catalogue = _catalogue("visible_hidden", "other")
    outputs = []
    for name in ("never_registered", "visible_hidden"):
        ctx = _ctx(catalogue, [], discovery={"other"})
        outputs.append((await execute_capability_search(CapabilitySearchArgs(names=[name]), ctx)).output)
    assert outputs[0] == outputs[1]


async def test_a_query_without_names_keeps_lexical_search():
    catalogue = _catalogue("web_search", "cron")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(query="web_search"), _ctx(catalogue, observed))
    assert observed == [("web_search",)]
    assert "typed schema will be available on the next step" in result.output




def test_the_same_reply_allowlist_is_unchanged():
    assert SAME_RESPONSE_SAFE_TOOL_IDS_V1 == frozenset({"read", "glob", "grep", "todo_read"})


async def test_a_first_name_too_large_does_not_block_the_names_after_it():
    """Found on 2026-11-29: only prefixes were tried, so ["video_generate",
    "video_compose", "music_search"] fetched nothing when video_generate alone
    did not fit, although the other two did."""
    catalogue = _catalogue("big_tool", "a_tool", "b_tool")
    observed = []
    result = await execute_capability_search(CapabilitySearchArgs(names=["big_tool", "a_tool", "b_tool"]),
                                             _ctx(catalogue, observed, too_large={"big_tool"}))
    assert observed == [("a_tool", "b_tool")]
    assert "definition budget is full: big_tool" in result.output
    assert result.metadata == {"count": 2}


async def test_earlier_names_are_preferred_when_only_some_fit():
    catalogue = _catalogue("a_tool", "b_tool", "c_tool")
    observed = []
    await execute_capability_search(CapabilitySearchArgs(names=["c_tool", "a_tool", "b_tool"]),
                                    _ctx(catalogue, observed, refuse_over=1))
    assert observed == [("c_tool",)]


async def test_only_a_budget_refusal_is_retried():
    catalogue = _catalogue("a_tool", "b_tool")
    attempts = []

    async def stale(ids, generation, digests):
        attempts.append(ids)
        raise ValueError("stale capability catalogue generation")

    ctx = _ctx(catalogue, [])
    ctx.exposure.commit_reveal = stale
    with pytest.raises(ValueError, match="stale"):
        await execute_capability_search(CapabilitySearchArgs(names=["a_tool", "b_tool"]), ctx)
    assert attempts == [("a_tool", "b_tool")]


def test_the_description_states_the_per_call_limit():
    assert "up to 5" in capability_search_tool.description
    assert CapabilitySearchArgs.model_json_schema()["properties"]["names"]["maxItems"] == 5
