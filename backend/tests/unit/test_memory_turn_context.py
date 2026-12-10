"""Per-turn context, isolation and transient outputs as kernel interfaces (memory stages two and three).

docs/kernel-refactor/memory-stage2-3.md. The kernel imports nothing from
``memory``: recall is a ``ContextSource`` gathered per step under its stated
failure policy, the read scope is the kernel's own hard gate on history, and
the isolation and transient-output rules are registered by ``MemoryCleanup``.
These tests pin the kernel's side of the contracts and the memory rules that
must hold through them (9.1): the read scope cuts history and is fail-closed,
a failed read is disclosed, recall is never replayed as history.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main
from agent import extensions as ext
from core.config import MemoryConfig
from memory.session_policy import MEMORY_CAPABILITIES
from tests.unit.test_memory_plugin import with_memory, without_memory_feature
from tests.unit.test_run_fencing_api import loop_harness, state, statements  # noqa: F401


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def _names(items):
    return [item.name for item in items]


def _sources(registry, method):
    """The context sources that define ``method``, in registration order."""
    return [source.name for source in registry.context_sources if callable(getattr(source, method, None))]


def test_the_entry_point_registers_memorys_context_and_obligation_units(kernel_extensions):
    for registry in (main._build_kernel_extensions(None), kernel_extensions):
        # Plan mode and the assistant's revision baseline contribute per turn too (重构 3).
        assert _sources(registry, "open_run") == ["plan_mode", "memory.recall", "assistant.revision_baseline"]
        assert _sources(registry, "project") == ["memory.tool_projection", "assistant.plan_review",
                                                 "light.fixed_template_skill"]
        assert _sources(registry, "isolated") == ["memory.isolation"]
        assert _sources(registry, "operation") == ["memory.transient_reads"]
        assert _names(registry.settlement_participants) == ["memory.extraction_receipt"]
    bare = without_memory_feature()
    # The feature's recall and re-read leave with it; the obligations stay.
    assert _sources(bare, "open_run") == ["assistant.revision_baseline"]
    assert _sources(bare, "project") == ["assistant.plan_review"]
    assert _sources(bare, "isolated") == ["memory.isolation"]
    assert _sources(bare, "operation") == ["memory.transient_reads"]


# ---------------------------------------------------------------------------
# gather_context: concurrency, time limit, failure policies
# ---------------------------------------------------------------------------


class Provider:
    def __init__(self, name, failure=ext.CONTEXT_FAILURE_STATUS, time_limit=None, contribute=None):
        self.name, self.failure, self.time_limit = name, failure, time_limit
        self.run = Run(self, contribute)

    def open_run(self, session_id):
        self.run.session_id = session_id
        return self.run


class Run:
    def __init__(self, provider, contribute):
        self.provider, self._contribute = provider, contribute
        self.errors, self.closed = [], False

    def prefetch(self, turn):
        pass

    async def contribute(self, step):
        return await self._contribute(step)

    async def unavailable(self, step, error):
        self.errors.append(error)
        return f"{self.provider.name}:status"

    def close(self):
        self.closed = True
        if self.provider.name == "broken-close":
            raise RuntimeError("close failed")


class Plugin:
    def __init__(self, *providers):
        self.name, self.providers = "test.context." + "-".join(p.name for p in providers), providers

    def register(self, registry):
        for provider in self.providers:
            registry.add_context_source(provider)


STEP = ext.ContextStep(turn=None, ctx=None, step=1)


async def _gather(*providers):
    with ext.use(ext.KernelExtensions().add(Plugin(*providers))):
        runs = ext.open_context_runs("s1")
        return await ext.gather_context(runs, STEP), runs


def _returns(value):
    async def contribute(step):
        return value
    return contribute


def _raises(step):
    raise RuntimeError("provider down")


async def _raising(step):
    _raises(step)


async def test_contributions_keep_registration_order_and_none_adds_nothing():
    found, _runs = await _gather(Provider("a", contribute=_returns("A")), Provider("b", contribute=_returns(None)),
                                 Provider("c", contribute=_returns("C")))
    assert found == ("A", "C")


async def test_providers_are_gathered_concurrently():
    first_started, second_started = asyncio.Event(), asyncio.Event()

    async def first(step):
        first_started.set()
        await second_started.wait()
        return "first"

    async def second(step):
        second_started.set()
        await first_started.wait()
        return "second"
    # Run one after the other, each would wait for the other forever.
    found, _runs = await asyncio.wait_for(_gather(Provider("a", contribute=first), Provider("b", contribute=second)), 2)
    assert found == ("first", "second")


async def test_failure_policies():
    skipped, _ = await _gather(Provider("skip", failure=ext.CONTEXT_FAILURE_SKIP, contribute=_raising))
    assert skipped == ()
    status = Provider("status", failure=ext.CONTEXT_FAILURE_STATUS, contribute=_raising)
    disclosed, _ = await _gather(status)
    assert disclosed == ("status:status",) and isinstance(status.run.errors[0], RuntimeError)
    with pytest.raises(RuntimeError, match="provider down"):
        await _gather(Provider("raise", failure=ext.CONTEXT_FAILURE_RAISE, contribute=_raising))


async def test_the_time_limit_applies_the_failure_policy():
    async def slow(step):
        await asyncio.sleep(5)
        return "late"
    provider = Provider("slow", time_limit=0.01, contribute=slow)
    found, _ = await asyncio.wait_for(_gather(provider), 2)
    assert found == ("slow:status",) and isinstance(provider.run.errors[0], asyncio.TimeoutError)


def test_an_unknown_failure_policy_is_refused_at_registration():
    with pytest.raises(ValueError, match="unknown failure policy"):
        ext.KernelExtensions().add(Plugin(Provider("odd", failure="ignore", contribute=_returns(None))))


@pytest.mark.parametrize("source, missing", [
    (SimpleNamespace(name="recall", open_run=lambda session_id: None, failure="skip"), "open_run without time_limit"),
    (SimpleNamespace(name="isolation", isolated=lambda session: True), "isolated without withheld"),
    (SimpleNamespace(name="reads", operation=lambda tool, part: None, guard=lambda part, *, verified: part),
     "operation without tool_ids"),
    (SimpleNamespace(name="reads", tool_ids=frozenset(), operation=lambda tool, part: None), "operation without guard"),
    (SimpleNamespace(name="projection", project=lambda messages, **_: messages), "project without needs_refresh"),
])
def test_a_context_source_registers_what_each_of_its_parts_needs(source, missing):
    with pytest.raises(ext.IncompleteRegistration, match=missing):
        ext.KernelExtensions().add_context_source(source)


async def test_one_failing_close_never_stops_the_rest():
    _found, runs = await _gather(Provider("broken-close", contribute=_returns(None)),
                                 Provider("b", contribute=_returns(None)))
    ext.close_context_runs(runs)
    assert [run.closed for _provider, run in runs] == [True, True]


def test_the_narrowest_read_scope_wins():
    full = SimpleNamespace(read_scope=lambda: ext.FULL_HISTORY)
    cut = SimpleNamespace(read_scope=lambda: ext.ReadScope(history=False, reason="read_policy:no_history"))
    assert ext.context_read_scope(()) == ext.FULL_HISTORY
    assert ext.context_read_scope((full, full)) == ext.FULL_HISTORY
    assert ext.context_read_scope((full, cut)) == ext.ReadScope(history=False, reason="read_policy:no_history")


# ---------------------------------------------------------------------------
# Isolation and transient outputs (registered by MemoryCleanup)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("registered", [with_memory, without_memory_feature])
def test_isolated_sessions_get_no_memory_capability_with_or_without_the_feature(registered):
    standard = SimpleNamespace(memory_policy="standard", kind="normal")
    delegated = SimpleNamespace(memory_policy="assistant_isolated", kind="normal")
    assistant = SimpleNamespace(memory_policy="standard", kind="assistant")
    with ext.use(registered()):
        assert not ext.context_isolated(standard) and ext.withheld_tools(standard) == frozenset()
        for session in (delegated, assistant):
            assert ext.context_isolated(session) and ext.withheld_tools(session) == MEMORY_CAPABILITIES
    with ext.use(ext.KernelExtensions()):
        assert not ext.context_isolated(delegated) and ext.withheld_tools(delegated) == frozenset()


def test_memory_reads_are_transient_and_a_failing_declaration_fails_closed():
    from session.event_append import strip_memory_text
    search = {"type": "tool", "tool": "memory_search", "output": "PRIVATE BODY", "metadata": {}}
    plain = {"type": "tool", "tool": "bash", "output": "ls output", "metadata": {}}
    with ext.use(without_memory_feature()):
        assert ext.transient_operation("memory_search", search) == "memory_search"
        assert ext.transient_operation("batch", {"input": {"invocations": [{"tool": "memory_read_sources"}]}}) == "batch"
        assert ext.transient_operation("bash", plain) is None
        guarded = ext.guard_transient_part(dict(search), verified=False)
        assert "PRIVATE BODY" not in json.dumps(guarded, ensure_ascii=False)

    class Broken:
        name = "broken"
        tool_ids = frozenset({"bash"})

        def operation(self, tool, part):
            raise RuntimeError("declaration failed")

        def guard(self, part, *, verified):
            return part

    class BrokenPlugin:
        name = "test.broken"

        def register(self, registry):
            registry.add_context_source(Broken())
    with ext.use(ext.KernelExtensions().add(BrokenPlugin())):
        assert ext.transient_operation("bash", plain) == "unknown"
        assert "ls output" not in strip_memory_text(dict(plain))["output"]
        # Fail closed only for the tools it covers: another tool's output is kept.
        read = {"type": "tool", "tool": "read", "output": "file text", "metadata": {}}
        assert ext.transient_operation("read", read) is None
        assert strip_memory_text(dict(read))["output"] == "file text"


# ---------------------------------------------------------------------------
# The real loop: read scope, disclosure, recall never replayed as history
# ---------------------------------------------------------------------------


def _semantic_bundle(turn, policy):
    from memory.packet import TurnContext  # noqa: F401  (the turn passed in is one)
    scope = SimpleNamespace(user_id=turn.user_id, workspace_id=turn.workspace_id, project_id=turn.project_id,
                            include_all_projects=turn.include_all_projects)
    return {"_semantic_packet": True, "_turn": turn, "_access_scope": scope,
            "route": {"read_policy": policy}, "status": "complete", "items": [],
            "stable_background": {"items": []}, "settings": {}, "degraded_reasons": [], "budget": {},
            "known_gaps": []}


@pytest.fixture
def semantic_loop(loop_harness, monkeypatch):
    """The real loop with semantic recall on and the memory packet replaced.

    ``run_turn(text, *policies)`` runs one turn; each recall in it takes the next
    policy ("fail" raises), and it returns the turn's last request.
    """
    from core.config import get_config
    from session.session import create_user_message, update_session
    config = get_config()
    config.memory = MemoryConfig(retrieval_v2=True, semantic_recall=True)
    policies, payloads = [], []

    async def prepare_context(turn, memory_config):
        policy = policies.pop(0)
        if policy == "fail":
            raise RuntimeError("router unavailable")
        return _semantic_bundle(turn, policy)

    async def refresh(bundle, scope, memory_config):
        return bundle
    monkeypatch.setattr("memory.packet.prepare_context", prepare_context)
    monkeypatch.setattr("memory.orchestrator.refresh_memory_context", refresh)
    monkeypatch.setattr("memory.recalls.record_usage", AsyncMock())
    monkeypatch.setattr("memory.observability.add_debug_step", AsyncMock())
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))

    async def provider(*args, **kwargs):
        payloads.append(kwargs["messages"])
        yield {"type": "text_delta", "text": "done"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)

    async def run_turn(text, *step_policies):
        policies.extend(step_policies)
        await update_session("s1", user_id="u1", title="bench", model="openai/gpt-4o")
        await create_user_message("s1", text, model="openai/gpt-4o", user_id="u1")
        assert await loop_harness.loop.run_loop("s1", user_id="u1") is not None
        return payloads[-1]
    return run_turn


def _text(messages):
    return json.dumps(messages, ensure_ascii=False)


def _last_user(messages):
    content = [message for message in messages if message.get("role") == "user"][-1]["content"]
    return content if isinstance(content, str) else _text(content)


async def test_a_restricted_read_scope_sends_no_earlier_history(semantic_loop):
    first = await semantic_loop("CANARY_ONE 今天的安排", "allowed")
    assert "<memory_context>" in _last_user(first)
    restricted = await semantic_loop("这次别看之前聊的", "no_history")
    assert "CANARY_ONE" not in _text(restricted)
    assert '"read_policy":"no_history"' in _last_user(restricted)
    allowed = await semantic_loop("继续", "allowed")
    assert "CANARY_ONE" in _text(allowed)


async def test_a_failed_read_is_disclosed_and_fails_closed(semantic_loop):
    await semantic_loop("CANARY_TWO 记一下", "allowed")
    failed = await semantic_loop("再看看", "fail")
    # Fail closed: no earlier history; disclosed: the model is told to say memory was unavailable.
    assert "CANARY_TWO" not in _text(failed)
    assert "The memory lookup was unavailable for this reply" in _last_user(failed)
    assert '"read_policy":"uncertain"' in _last_user(failed)


@pytest.mark.parametrize("semantic", [False, True])
async def test_a_failed_recall_runs_again_at_most_twice_15_seconds_after_each_failure(monkeypatch, semantic):
    """Not on every step (each recall can take 3 s), but not never: the fail-closed packet cuts the history."""
    from memory.turn_context import MemoryRecallRun
    calls, clock = [], [100.0]

    async def failing_recall(inputs, *, session_id, turn_id, config):
        calls.append((turn_id, clock[0]))
        # e.g. routing answered (a model call), then a later read failed
        raise RuntimeError("transient failure after routing")
    monkeypatch.setattr("memory.recall_ahead.recall", failing_recall)
    monkeypatch.setattr("memory.turn_context.monotonic", lambda: clock[0])
    config = SimpleNamespace(memory=MemoryConfig(retrieval_v2=True, route_jev=True, semantic_recall=semantic))
    session = SimpleNamespace(id="s1", kind="normal", memory_policy="standard", workspace_id="ws", project_id="p")

    def turn_of(message_id):
        message = SimpleNamespace(id=message_id, role="user", session_id="s1",
                                  parts=[{"type": "text", "text": "我喜欢什么？"}])
        return SimpleNamespace(config=config, session=session, user_message=message, history=[message],
                               user_id="user", run_id="run", model_id="m", session_id="s1")
    run = MemoryRecallRun("s1")
    notices = []
    # (turn, seconds into the run) of each step
    steps = [("turn-1", 0), ("turn-1", 14), ("turn-1", 15), ("turn-1", 29), ("turn-1", 30), ("turn-1", 45),
             ("turn-1", 600), ("turn-2", 601)]
    for message_id, at in steps:
        clock[0] = 100.0 + at
        turn = turn_of(message_id)
        run.prefetch(turn)
        contribution = await run.contribute(SimpleNamespace(turn=turn, ctx=SimpleNamespace(_plugin_state={}), step=1))
        contribution.render()
        notices.append(contribution.bundle["status"] == "unavailable"
                       and "The memory lookup was unavailable for this reply" in str(contribution.fragment))
    run.close()
    # Every step still tells the model the lookup failed; a new turn tries again.
    assert calls == [("turn-1", 100.0), ("turn-1", 115.0), ("turn-1", 130.0), ("turn-2", 701.0)]
    assert notices == [True] * len(steps)


@pytest.mark.parametrize(("paused", "restored"), [(14, False), (15, True)])
async def test_a_tool_turn_gets_its_history_back_once_a_failed_recall_succeeds(
        semantic_loop, loop_harness, monkeypatch, paused, restored):
    """Step 1's recall fails and cuts the history; a step 15 s later recalls again and reads it."""
    from pydantic import BaseModel
    from tool.framework.tool import ToolResult, define_tool
    await semantic_loop("CANARY_SIX 记一下", "allowed")
    clock = [1000.0]
    monkeypatch.setattr("memory.turn_context.monotonic", lambda: clock[0])

    class PauseArgs(BaseModel):
        seconds: int

    async def pause(args, ctx):
        clock[0] += args.seconds
        return ToolResult(title="pause", output="ok")
    loop_harness.tools["pause"] = define_tool("pause", description="Wait.", parameters=PauseArgs, execute=pause,
                                              sandbox_required=False)
    requests = []

    async def provider(**kwargs):
        requests.append(kwargs["messages"])
        if len(requests) == 1:
            yield {"type": "tool_call", "tool": "pause", "call_id": "pause-call", "invalid": False,
                   "args": {"seconds": paused}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
            return
        yield {"type": "text_delta", "text": "done"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    await semantic_loop("继续", "fail", "allowed")
    failed, later = requests
    assert "CANARY_SIX" not in _text(failed)
    assert "The memory lookup was unavailable for this reply" in _last_user(failed)
    assert ("CANARY_SIX" in _text(later)) is restored
    assert ('"read_policy":"allowed"' in _last_user(later)) is restored
    assert ("The memory lookup was unavailable for this reply" in _last_user(later)) is not restored


async def test_recall_rides_on_the_newest_message_and_is_never_replayed(semantic_loop):
    await semantic_loop("CANARY_THREE 第一句", "allowed")
    await semantic_loop("第二句", "allowed")
    third = await semantic_loop("第三句", "allowed")
    # One recall block in the whole request, on the newest user message only.
    assert _text(third).count("<memory_context>") == 1
    assert "<memory_context>" in _last_user(third)
    assert "CANARY_THREE" in _text(third)


async def test_without_the_feature_plugin_the_loop_recalls_nothing(semantic_loop):
    with ext.use(without_memory_feature()):
        bare = await semantic_loop("CANARY_FOUR 没有记忆插件", "allowed")
    assert "<memory_context>" not in _text(bare)


def test_a_failing_prefetch_follows_the_providers_failure_policy():
    """A prefetch only starts work early: ``skip`` and ``status`` leave it to ``contribute``, ``raise`` ends the turn."""
    class Prefetching(Run):
        def prefetch(self, turn):
            self.errors.append("prefetch")
            raise RuntimeError("prefetch down")

    providers = [Provider("skip", failure=ext.CONTEXT_FAILURE_SKIP, contribute=_returns(None)),
                 Provider("status", failure=ext.CONTEXT_FAILURE_STATUS, contribute=_returns(None))]
    for provider in providers:
        provider.run = Prefetching(provider, provider.run._contribute)
    with ext.use(ext.KernelExtensions().add(Plugin(*providers))):
        ext.prefetch_context(ext.open_context_runs("s1"), None)
    assert [provider.run.errors for provider in providers] == [["prefetch"], ["prefetch"]]
    raising = Provider("raise", failure=ext.CONTEXT_FAILURE_RAISE, contribute=_returns(None))
    raising.run = Prefetching(raising, raising.run._contribute)
    with ext.use(ext.KernelExtensions().add(Plugin(raising))):
        with pytest.raises(RuntimeError, match="prefetch down"):
            ext.prefetch_context(ext.open_context_runs("s1"), None)


async def test_a_turn_whose_recall_cannot_start_early_still_answers(semantic_loop, monkeypatch):
    """Memory's prefetch fails under its ``status`` policy: the reply discloses it instead of failing the turn."""
    def broken(*args, **kwargs):
        raise RuntimeError("recall inputs unavailable")
    monkeypatch.setattr("memory.recall_ahead.recall_inputs", broken)
    failed = await semantic_loop("再看看", "allowed")
    assert "The memory lookup was unavailable for this reply" in _last_user(failed)
