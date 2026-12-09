"""Whole requests, prefix reuse, pruning and measured compaction recovery."""
from dataclasses import replace
import json

import pytest
from pydantic import ValidationError

from agent.context import compaction
from agent.model import llm
from agent.context.budget import (
    RequestPrefix,
    count_payload,
    measure_request,
    request_payload,
    stage_summary_threshold,
)
from core.config import PRODUCT_CHAT_MODEL, CompactionConfig, ModelConfig, OpenBoxConfig
from tool.catalogs.domain_packs import STAGE_EVIDENCE_HEADING
from tests.support.proxy_tokenizer import production_tokenizer  # noqa: F401
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_full_history import _seed
from tests.unit.test_long_history_context import long_chat, _send  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401

# These budgets are sized with the production tokenizer (tests/support/proxy_tokenizer.py).
pytestmark = pytest.mark.usefixtures("production_tokenizer")


def test_eighty_percent_threshold_and_output_headroom(monkeypatch):
    cfg = OpenBoxConfig(models=[ModelConfig(id="openai/gemini-test", context_limit=1_000_000)])
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    budget = measure_request("openai/gemini-test", [], RequestPrefix())
    assert budget.threshold == 800000
    cfg.compaction.reserved = 300000
    assert measure_request("openai/gemini-test", [], RequestPrefix()).threshold == 700000
    cfg.compaction.reserved = None
    assert measure_request("openai/gpt-4o", [], RequestPrefix()).threshold == 96000
    with pytest.raises(ValidationError):
        CompactionConfig(threshold_ratio=0.8, retain_ratio=0.9)


def test_stage_summary_threshold_follows_the_billing_cutoff():
    assert stage_summary_threshold("openai/gpt-6.2-sol") == 250_000
    assert stage_summary_threshold("test/unpriced") is None


@pytest.mark.parametrize(("lines", "provider_input", "under_pressure"), [
    (4619, 122737, False),
    (5915, 157729, True),
])
def test_gpt_62_sol_compaction_threshold_on_measured_transcript(monkeypatch, lines, provider_input, under_pressure):
    model = "openai/gpt-6.2-sol"
    config = OpenBoxConfig(model=model, models=[ModelConfig(id=model, context_limit=200000, max_tokens=40000)])
    monkeypatch.setattr("core.config.get_config", lambda: config)
    line = "产品模板编号 {i}，对白开始于第 3 秒。Review cut {i}: preserve the dialogue and audio.\n"
    transcript = "".join(line.format(i=i) for i in range(lines)) + "\n请只回复 OK。"
    budget = measure_request(
        model, [{"role": "user", "content": transcript}],
        RequestPrefix(system=["Review the synthetic notes and answer only OK."]),
    )
    assert budget.estimator == "request-v1/o200k_base-v1" and budget.threshold == 160000
    assert budget.input_tokens >= provider_input
    assert budget.under_pressure == under_pressure


@pytest.mark.parametrize("complete", [True, False], ids=["keeps-evidence", "falls-back"])
async def test_cost_stage_summary_preserves_reported_source_and_keeps_work_running(
    state, long_chat, monkeypatch, complete,
):
    from models.message import TextPart, TokenUsage
    from session.session import create_assistant_message, create_user_message, save_part, update_message_info

    _small_window(monkeypatch, prune=True)
    monkeypatch.setattr("agent.context.budget.stage_summary_threshold", lambda model: 9_000)
    monkeypatch.setattr(compaction, "STAGE_SUMMARY_TAIL_TOKENS", 128)
    # Two reads of about 4,400 tokens each put the request over the 9,000
    # stage threshold and under the 16,000 compaction threshold.
    ids = await _seed("s1", "u1", turns=2, tool_output="Raw original source material " * 1100)
    answer = await create_assistant_message("s1", ids[-2], agent="build", model_id="openai/gpt-4o", user_id="u1")
    citation = "Source: [Original lesson](https://example.test/original)\n02:51–02:56 shows the starting number."
    await save_part(TextPart(text=citation, session_id="s1", message_id=answer.id), is_new=True, user_id="u1")
    answer.finish = "stop"
    answer.tokens = TokenUsage(input=9200, output=1)
    await update_message_info(answer, user_id="u1")
    await create_user_message("s1", "Later context. " * 100, user_id="u1", model="openai/gpt-4o")
    calls = []
    observed_intents = []
    collect_signals_for_user = long_chat.loop.collect_exposure_signals

    async def collect_signals(user, **kwargs):
        signals = await collect_signals_for_user(user, **kwargs)
        observed_intents.append(signals.user_task_text)
        return signals

    async def summary(**kwargs):
        calls.append(("summary", kwargs["messages"]))
        yield {"type": "text_delta", "text": "Continue the lesson research."}
        yield {"type": "finish", "reason": "stop" if complete else "length", "usage": {"input": 8000, "output": 20}}

    async def provider(**kwargs):
        calls.append(("model", kwargs["messages"]))
        yield {"type": "text_delta", "text": "Done."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 400, "output": 10}}

    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr(long_chat.loop, "collect_exposure_signals", collect_signals)
    await _send(long_chat, "Continue using the original material.")
    # A summary cut at the output limit is asked for once more, then dropped.
    assert [kind for kind, _ in calls] == ["summary"] * (1 if complete else 2) + ["model"]
    assert "Keep an evidence ledger" in calls[0][1][-1]["content"]
    assert all("Keep an evidence ledger" in data[-1]["content"] for kind, data in calls if kind == "summary")
    continuation = "\n".join(str(message.get("content", "")) for message in calls[-1][1])
    assert citation in continuation
    assert (STAGE_EVIDENCE_HEADING in continuation) is complete
    assert observed_intents == ["Continue using the original material."] * 3
    assert not [data for kind, data in state if kind == "session.error"]


def test_the_evidence_ledger_is_the_web_packs_stage_summary_not_the_kernels(long_chat):
    """Compaction asks the tool packs what a stage summary keeps; only the web pack keeps sources."""
    from pathlib import Path

    from agent.extensions import extensions, stage_summaries
    from models.message import MessageWithParts, TextPart

    [rules] = stage_summaries()
    assert [pack.name for pack in extensions().tool_packs if getattr(pack, "stage_summary", None)] == ["platform.web"]
    assert rules.instructions.startswith("This is a checkpoint for a task still in progress.\nKeep an evidence ledger")
    cited = "Source: https://example.test/a\n02:51 shows it."

    def answer(text, **info):
        return MessageWithParts(id="m", session_id="s", role="assistant", finish="stop", **info,
                                parts=[TextPart(text=text, session_id="s", message_id="m")])

    earlier = answer(f"Summary.\n\n{STAGE_EVIDENCE_HEADING}\n{cited}", summary=True, agent="compaction")
    assert rules.carry_forward([earlier, answer(cited), answer("no source")]) == f"{STAGE_EVIDENCE_HEADING}\n{cited}"
    assert rules.carry_forward([answer("no source")]) == ""
    source = Path(compaction.__file__).read_text().lower()
    assert "evidence ledger" not in source and "media time" not in source


def test_request_count_includes_tools_arguments_and_unicode(long_chat):
    tool = long_chat.tools["read"]
    tool.description = "Required tool semantics 中文参数 " * 1500
    source = [{"role": "assistant", "content": "", "tool_calls": [{
        "id": "call", "type": "function", "function": {"name": "read", "arguments": json.dumps({
            "instruction": "必须保留这些约束。" * 2000,
        }, ensure_ascii=False)},
    }]}]
    empty = measure_request("openai/gpt-4o", [], RequestPrefix())
    full = measure_request("openai/gpt-4o", source, RequestPrefix(
        system=["System instruction " * 1000], tools=long_chat.tools,
    ))
    assert full.input_tokens > empty.input_tokens + 15000
    assert count_payload("中文用户约束" * 1000) > len("中文用户约束" * 1000) // 4


def test_repeated_platform_snapshot_preserves_provider_calibration(long_chat):
    from models.message import InputTokenAnchor, TokenUsage
    from session.request_checkpoint import model_prompt_shape_digest, model_tool_definition_digest

    model = "openai/gpt-4o"
    prefix = RequestPrefix(system=["system"], binding_digest="a" * 64)
    history = [{"role": "user", "content": "Read the file"}]
    first = list(history)
    measured = measure_request(model, first, prefix)
    digest = model_prompt_shape_digest(
        system=prefix.system, messages=first, model_id=model, provider_binding_digest=prefix.binding_digest,
        tool_schema_digest=model_tool_definition_digest([]), tool_choice=None, variant=None,
    )
    previous = TokenUsage(input=measured.input_tokens + 100,
                          input_anchor=InputTokenAnchor(prompt_digest=digest, message_count=len(first),
                              estimated_tokens=measured.input_tokens, estimator=measured.estimator))
    history.append({"role": "assistant", "content": "File read."})
    from dataclasses import replace
    history.append({"role": "user", "content": "My next request"})
    for system, delta in [(["system"], 100), (["system", "updated scope"], 0)]:
        sized = measure_request(model, history, replace(prefix, system=system), previous_usage=previous)
        assert sized.input_tokens == sized.estimated_input_tokens + delta


async def test_only_an_append_to_the_measured_request_can_reuse_provider_input(long_chat, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent.model.request import _prepare_checkpointed_provider_attempt
    from models.message import InputTokenAnchor, TokenUsage

    model = "openai/gpt-4o"
    history = [{"role": "user", "content": "original"},
               {"role": "tool", "tool_call_id": "a", "content": "result"}]
    prefix = RequestPrefix(system=["system"], tools=long_chat.tools, binding_digest="a" * 64)

    async def surface():
        return SimpleNamespace(event_sequence=2, event_digest="b" * 64)

    async def project(_):
        return history

    async def checkpoint(*_):
        pass

    frozen = await _prepare_checkpointed_provider_attempt(
        load_surface=surface, build_messages=project, checkpoint=checkpoint,
        system=prefix.system, tools=prefix.tools, model_id=model,
        provider_binding_digest=prefix.binding_digest, payload_dialect="litellm",
        tool_choice=None, user_variant=None,
    )
    original = measure_request(model, history, prefix)
    usage = TokenUsage(input=original.threshold + 5000, input_anchor=InputTokenAnchor(
        prompt_digest=frozen.prompt_shape_digest, message_count=len(history),
        estimated_tokens=original.estimated_input_tokens, estimator=original.estimator,
    ))
    appended = [*history, {"role": "user", "content": "next"}]
    raw = measure_request(model, appended, prefix)
    sized = measure_request(model, appended, prefix, previous_usage=usage)
    assert sized.input_tokens == usage.input + raw.input_tokens - original.input_tokens
    assert sized.under_pressure and not raw.under_pressure

    for route, messages, current in (
        ("openai/gpt-5.4", appended, prefix),
        (model, appended, replace(prefix, binding_digest="c" * 64)),
        (model, appended, replace(prefix, tools={})),
        (model, appended, replace(prefix, system=["refreshed evidence"])),
        (model, [history[0], {**history[1], "content": "pruned"}, appended[-1]], prefix),
        (model, [{"role": "user", "content": "summary"}], prefix),
    ):
        actual = measure_request(route, messages, current, previous_usage=usage)
        assert actual.input_tokens == actual.estimated_input_tokens
        assert not actual.under_pressure
    legacy = measure_request(model, appended, prefix, previous_usage=TokenUsage(input=usage.input))
    assert legacy == raw

    old_anchor = usage.input_anchor.model_copy(update={"estimator": None})
    unversioned = usage.model_copy(update={"input_anchor": old_anchor})
    assert measure_request(model, appended, prefix, previous_usage=unversioned) == raw
    # A worker restart can produce identical wire bytes with a different local tokenizer.
    monkeypatch.setattr("agent.model.tool_payload._proxy_encoding", lambda: None)
    fallback = measure_request(model, appended, prefix)
    assert fallback.estimator != original.estimator
    assert measure_request(model, appended, prefix, previous_usage=usage) == fallback


@pytest.mark.parametrize("scenario,attempts", [("plain", 1), ("selected", 1), ("retry", 2)])
async def test_identical_projections_are_measured_once_per_provider_attempt(
    state, monkeypatch, tmp_path, scenario, attempts,
):
    from unittest.mock import Mock

    from agent.context import budget
    from agent.model import tool_payload
    from tests.replay import harness

    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    # The replay harness pins its golden files to the fallback. Exercise the
    # real local vocabulary here, including both gates around a selected Skill.
    encoding = tool_payload._proxy_encoding()
    install_environment = harness.install_environment

    def install(*args):
        config = install_environment(*args)
        monkeypatch.setattr(tool_payload, "_proxy_encoding", lambda: encoding)
        return config

    monkeypatch.setattr(harness, "install_environment", install)
    measure = Mock(wraps=budget.measure_wire_input)
    monkeypatch.setattr(budget, "measure_wire_input", measure)
    turn = {"user": "Work on this task", "replies": [{"text": "Done"}]}
    if scenario == "selected":
        turn["selected_skills"] = ["guide"]
    if scenario == "retry":
        turn["replies"].insert(0, {"rate_limited": {"message": "429 Too Many Requests", "retry_after_ms": 5}})
    case = {
        "skills": {"guide": "---\nname: guide\ndescription: Guide\n---\nUSE_THE_GUIDE"},
        "config": {"permission": {"skill": {"guide": "allow"}}},
        "turns": [turn],
    }
    observed = await harness.run_case(case, monkeypatch, tmp_path / "workdir")
    assert len(observed["requests"]) == attempts
    assert ("USE_THE_GUIDE" in str(observed["requests"][0]["body"]["messages"])) == (scenario == "selected")
    assert measure.call_count == attempts


def test_attempt_measurement_tracks_actual_wire_and_budget_settings(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent.context.budget import AttemptMeasurement
    from models.message import InputTokenAnchor, TokenUsage

    from tests.support.model_routes import route_to_responses

    model = "openai/gpt-5.4"
    config = OpenBoxConfig()
    monkeypatch.setattr("core.config.get_config", lambda: config)
    route_to_responses(monkeypatch, model)
    plan = SimpleNamespace(tools=[{"type": "function", "name": "read"}])
    prefix = RequestPrefix(system=["Rules"], native_plan=plan, binding_digest="a" * 64)
    messages = [{"role": "user", "content": "A"}]
    memo = AttemptMeasurement()

    def sized(current=prefix, route=model, output=1024, usage=None):
        return measure_request(route, messages, current, max_output_tokens=output, previous_usage=usage, memo=memo)

    initial = sized()
    assert sized() is initial
    # Mutations can occur in place even though the prefix dataclass is frozen.
    messages[0]["content"] = "A " * 200
    assert sized().estimated_input_tokens > initial.estimated_input_tokens
    prior = sized()
    plan.tools[0]["description"] = "Instructions " * 200
    assert sized().estimated_input_tokens > prior.estimated_input_tokens
    native = sized()
    assert sized(replace(prefix, native_plan=None)) is not native
    assert sized(route="openai/gpt-4o") is not native
    prior = sized()
    assert sized(output=2048).output_tokens != prior.output_tokens
    prior = sized()
    config.compaction.threshold_ratio = 0.7
    assert sized().threshold < prior.threshold
    portable = replace(prefix, native_plan=None)
    prior = sized(portable)
    assert sized(replace(portable, binding_digest="b" * 64)) is not prior
    prior = sized(portable)
    usage = TokenUsage(input=1000, input_anchor=InputTokenAnchor(
        prompt_digest="d" * 64, message_count=1, estimated_tokens=20, estimator=prior.estimator,
    ))
    assert sized(portable, usage=usage) is not prior


def test_unicode_count_remains_conservative_without_a_local_tokenizer(monkeypatch):
    monkeypatch.setattr("agent.model.tool_payload._proxy_encoding", lambda: None)
    value = "中文用户约束" * 1000
    assert count_payload(value) >= len(value)


def test_schema_property_named_type_is_not_an_image_block():
    schema = {"type": "object", "properties": {"type": {
        "type": "string", "description": "Required event type " * 1000,
    }}}
    assert count_payload(schema) > 1000


@pytest.mark.parametrize("responses", [False, True])
async def test_compaction_reuses_chat_wire_prefix_and_caps_output(long_chat, monkeypatch, responses):
    import httpx
    import litellm
    from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices
    from tests.unit.test_llm_tool_search_responses import _FakeAsyncClient, _FakeResponse

    captured = []
    from tests.support.model_routes import route_to_responses

    model = "openai/gpt-5.4" if responses else "openai/gpt-4o"
    route_to_responses(monkeypatch, "openai/gpt-5.4")
    prefix = RequestPrefix(system=["Stable system prefix", "Project instructions"],
                           tools=long_chat.tools, cache_key="tenant-session-digest")
    messages = [{"role": "user", "content": "Summarize our work"}]
    if responses:
        reply = {"type": "response.completed", "response": {"id": "r1", "output": []}}
        replies = [_FakeResponse(200, lines=[f"data: {json.dumps(reply)}", "data: [DONE]"])]
        monkeypatch.setattr(httpx, "AsyncClient", lambda **_: _FakeAsyncClient(replies, captured))
        stream = llm._stream_responses_api
    else:
        async def chunks():
            yield ModelResponseStream(choices=[StreamingChoices(index=0, delta=Delta(content="Summary"),
                                                                 finish_reason="stop")])

        async def completion(**kwargs):
            captured.append(kwargs)
            return chunks()
        monkeypatch.setattr(litellm, "acompletion", completion)
        stream = llm._stream_litellm_direct
    monkeypatch.setattr(llm, "provider_kwargs", lambda _: {
        "api_key": "fixture", "api_base": "https://fixture.invalid/v1",
    })
    events = [event async for event in stream(
        model, prefix.system, messages, prefix.tools, purpose="compaction",
        cache_key=prefix.cache_key, tool_choice="none", max_output_tokens=2048,
    )]
    assert events[-1]["type"] == "finish"
    payload = captured[0][2]["json"] if responses else captured[0]
    expected = request_payload(model, messages, prefix)
    key = "input" if responses else "messages"
    assert payload[key] == expected[key]
    assert payload["tools"] == expected["tools"]
    assert payload["prompt_cache_key"] == prefix.cache_key
    assert payload["tool_choice"] == "none"
    assert payload["max_output_tokens" if responses else "max_tokens"] == 2048


def _small_window(monkeypatch, *, prune):
    from core.config import get_config
    cfg = get_config()
    # The loop pins product chat to one route; give that route the small window.
    cfg.models = [ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=20000, max_tokens=2048)]
    cfg.compaction.prune = prune
    monkeypatch.setattr(llm, "model_profile", lambda model, real=llm.model_profile: replace(real(model), max_output=2048))
    return cfg


async def _submit_compaction_task(harness, text, *, direct):
    if direct:
        # Cron/Task callers commit input before run_loop reserves its lease.
        from session.session import create_user_message
        from tests.unit.test_long_history_context import _drain_tasks

        await create_user_message("s1", text, model="openai/gpt-4o", user_id="u1")
        await harness.loop.run_loop("s1", user_id="u1")
        await _drain_tasks(harness)
    else:
        await _send(harness, text, asynchronous=True)


@pytest.mark.parametrize("direct", [False, True], ids=["api", "direct-run"])
async def test_new_input_triggers_compaction_before_provider_without_previous_usage(
    state, long_chat, monkeypatch, direct,
):
    _small_window(monkeypatch, prune=False)
    await _seed("s1", "u1", turns=5, tool_output="Original source fact " * 600)
    calls = []

    async def summary(**kwargs):
        calls.append(("summary", kwargs))
        yield {"type": "text_delta", "text": "Original work and the new constraints summarized."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 10}}

    async def provider(**kwargs):
        calls.append(("model", kwargs))
        yield {"type": "text_delta", "text": "Done."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 10}}

    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    await _submit_compaction_task(long_chat, "新增必要条件。" * 2500, direct=direct)
    kinds = [kind for kind, _ in calls]
    assert kinds[0] == "summary" and kinds[-1] == "model" and kinds.count("model") == 1
    final = calls[-1][1]
    summary_call = next(kwargs for kind, kwargs in calls if kind == "summary")
    assert summary_call["system"] == final["system"]
    assert set(summary_call["tools"]) == set(final["tools"])
    assert summary_call["cache_key"] == final["cache_key"]
    assert measure_request(PRODUCT_CHAT_MODEL, final["llm_messages"] if "llm_messages" in final
                           else final["messages"], RequestPrefix(system=final["system"], tools=final["tools"])).input_tokens < 16000


async def test_pruning_remeasures_and_avoids_a_summary_call(state, long_chat, monkeypatch):
    _small_window(monkeypatch, prune=True)
    await _seed("s1", "u1", turns=8, tool_output="Old source data " * 1000)
    calls = []

    async def no_summary(**_kwargs):
        raise AssertionError("Pruning alone should make this request fit")
        yield

    async def provider(**kwargs):
        calls.append(kwargs)
        yield {"type": "text_delta", "text": "Done after pruning."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 10}}

    monkeypatch.setattr("agent.model.llm.stream_llm", no_summary)
    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    await _send(long_chat, "Continue after pruning old tool results")
    assert len(calls) == 1
    payload = json.dumps(calls[0]["messages"], ensure_ascii=False)
    assert payload.count("Old source data") < 8 * 1000
    assert "Continue after pruning old tool results" in payload


@pytest.mark.parametrize("direct", [False, True], ids=["api", "direct-run"])
@pytest.mark.parametrize("old_turns", [0, 5], ids=["first-turn", "existing-history"])
async def test_tool_output_crosses_the_budget_inside_the_same_run(
    state, long_chat, monkeypatch, direct, old_turns,
):
    """Fresh tool bytes, not a fabricated provider usage, trigger the next loop check."""
    from pydantic import BaseModel
    from tool.framework.tool import ToolResult, define_tool

    _small_window(monkeypatch, prune=False)
    if old_turns:
        await _seed("s1", "u1", turns=old_turns)
    calls = []

    class ReadArgs(BaseModel):
        pass

    async def read(_args, _ctx):
        calls.append("tool")
        return ToolResult(title="Synthetic context growth", output="1 " * 9500)

    long_chat.tools["read"] = define_tool(
        "read", description="Read synthetic data", parameters=ReadArgs,
        execute=read, sandbox_required=False,
    )

    async def summary(**kwargs):
        calls.append("chunk" if kwargs.get("billing_kind") == "compaction_chunk" else "summary")
        yield {"type": "text_delta", "text": "Read completed. Synthetic numeric data received. Finish the current task."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 20}}

    async def provider(**kwargs):
        calls.append("model")
        if calls == ["model"]:
            yield {"type": "tool_call", "tool": "read", "args": {}, "call_id": "grow-context"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {"input": 1000, "output": 20}}
        else:
            yield {"type": "text_delta", "text": "Continued after automatic optimization."}
            yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 20}}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    await _submit_compaction_task(long_chat, "Read once, then finish this task.", direct=direct)
    assert calls[:2] == ["model", "tool"]
    assert calls[-2:] == ["summary", "model"]
    assert all(call == "chunk" for call in calls[2:-2])
    assert not [data for kind, data in state if kind == "session.error"]

    # The original anchor must survive lease release and the next history read.
    from session.request_checkpoint import load_canonical_model_surface
    from tests.unit.event_log_parity import verify_agent_event_parity
    from session.session import get_session

    surface = await load_canonical_model_surface("s1", user_id="u1")
    assert surface.messages[-1].finish == "stop"
    persisted = surface.messages[-1].tokens
    assert persisted.input_anchor is not None and persisted.input_anchor.message_count > 0
    assert "input_anchor" not in persisted.model_dump()
    assert (await get_session("s1", user_id="u1")).status.value == "idle"
    parity = await verify_agent_event_parity("s1", user_id="u1")
    assert parity.ok, parity


@pytest.mark.parametrize("recovered", [True, False], ids=["second-summary-fits", "bounded-stop"])
async def test_remeasure_after_summary_retries_with_a_bound(state, long_chat, monkeypatch, recovered):
    cfg = _small_window(monkeypatch, prune=False)
    cfg.compaction.max_tokens = 1024
    cfg.compaction.preserve_recent_tokens = 1600
    cfg.compaction.tail_turns = None
    await _seed("s1", "u1", turns=5, tool_output="Earlier task detail " * 500)

    async def system(*_args, **_kwargs):
        return ["prefix " * 14250]
    monkeypatch.setattr(long_chat.loop, "_build_system_prompt", system)
    finals, requests = [], []

    async def summary(**kwargs):
        if kwargs["billing_kind"] == "compaction":
            finals.append(kwargs)
            # Each summary shrinks its source. Only the second, shorter
            # summary in the recovery case leaves enough room for the tail.
            words = 800 if len(finals) == 1 else (100 if recovered else 700)
            value = " detail" * words
        else:
            value = "Chunk facts preserved."
        yield {"type": "text_delta", "text": value}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 20}}

    async def provider(**kwargs):
        requests.append(kwargs)
        yield {"type": "text_delta", "text": "Done after measured compaction."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 20}}

    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    await _send(long_chat, "current constraint " * 600)
    assert len(finals) == 2
    assert len(requests) == (1 if recovered else 0)
    if not recovered:
        assert any(data.get("error", {}).get("code") == "COMPACTION_FAILED" for _, data in state)
