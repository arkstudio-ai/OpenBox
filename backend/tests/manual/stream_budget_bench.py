"""Offline measurements. Invoke this file explicitly with pytest -s; see refactor plan 4."""
import base64
import json
import math
import os
import statistics
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from agent import processor
from agent.context.budget import AttemptMeasurement, RequestPrefix, measure_request, request_payload
from agent.model.tool_payload import FrozenProviderTools
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from session.fold_cache import clear_event_fold_cache
from session.request_checkpoint import load_canonical_model_surface
from session.session import create_assistant_message
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_full_history import _account, _seed
from tool.framework.registry import list_tools, register_builtin_tools


def durations(samples):
    return {"p50_ms": round(statistics.median(samples), 3),
            "p95_ms": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 3)}


@pytest.mark.parametrize("interval", [1, 4])
async def test_checkpoint_storage(state, monkeypatch, interval):
    monkeypatch.setattr(processor, "STREAM_CHECKPOINT_INTERVAL", interval)
    user, session = await _account()
    history = await _seed(session.id, user, turns=250)
    message = await create_assistant_message(session.id, history[-2], user_id=user)
    clock = 0
    monkeypatch.setattr(processor, "time", SimpleNamespace(monotonic=lambda: clock))
    step = SimpleNamespace(ctx=SimpleNamespace(), session_id=session.id, user_id=user,
                           assistant_info=message, run_fence=None, text_part_id=None,
                           collected_text="", reasoning_part_id=None, collected_reasoning="")
    for channel in ("text", "reasoning"):
        handler = getattr(processor, f"_on_{channel}_delta")
        times = []
        for i in range(120):
            clock += 1.01
            start = time.perf_counter()
            await handler(step, {"text": f"{i:04d}" + "x" * 996})
            times.append((time.perf_counter() - start) * 1000)
        part_id = getattr(step, f"{channel}_part_id")
        async with get_db_session() as db:
            rows = (await db.scalars(select(AgentEvent.payload).where(
                AgentEvent.part_id == part_id).order_by(AgentEvent.sequence))).all()
        texts = [row["part"]["data"]["text"] for row in rows]
        clear_event_fold_cache()
        surface = await load_canonical_model_surface(session.id, user_id=user)
        stored = next(p for m in surface.messages for p in m.parts if p.id == part_id)
        produced = getattr(step, "collected_" + channel)
        assert stored.text == texts[-1] and produced.startswith(stored.text)
        assert len(surface.messages) == len(history) + 1
        assert len(produced) - len(stored.text) == (interval - 1) * 1000
        print(channel, interval, len(history), len(rows), len(stored.text),
              sum(len(t.encode()) for t in texts), durations(times))


def _screenshots():
    images = [Path(p).read_bytes() for p in os.environ["OPENBOX_BENCH_SCREENSHOTS"].split(os.pathsep)]
    assert len(images) == 3 and all(p.startswith(b"\x89PNG") for p in images)
    return ["data:image/png;base64," + base64.b64encode(data).decode() for data in images]


def _long_history():
    return [{"role": "user" if i % 2 == 0 else "assistant",
                "content": f"Exchange {i} " + "Review the tool result and compare the previous step. " * 3}
               for i in range(500)]


def test_request_measurement(monkeypatch):
    from core.config import OpenBoxConfig, ProviderConfig
    config = OpenBoxConfig(provider={"openai": ProviderConfig()})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    urls = _screenshots()
    register_builtin_tools(load_custom=False)
    tools = {tool.id: tool for tool in list_tools()}
    assert tools
    history = _long_history()
    for model, dialect in (("openai/gpt-4o", "litellm"), ("openai/gpt-5.1", "responses")):
        frozen = FrozenProviderTools.freeze(tools, dialect)
        for label, selected, shots in (("text", {}, []), ("screenshots", {}, urls),
                                        ("full", frozen, urls)):
            messages = [*history, {"role": "user", "content": "Review the result", "_images": shots}]
            prefix = RequestPrefix(system=["Workspace instructions"], tools=selected)
            memo = AttemptMeasurement()
            def measure():
                return measure_request(model, messages, prefix, memo=memo)
            expected = measure()
            cold, hits = [], []
            for _ in range(30):
                memo.last = None
                start = time.perf_counter()
                value = measure()
                mid = time.perf_counter()
                assert measure() is value
                end = time.perf_counter()
                cold.append((mid - start) * 1000)
                hits.append((end - mid) * 1000)
                assert value == expected
            payload = request_payload(model, messages, prefix)
            schema_bytes = len(json.dumps(payload["tools"], ensure_ascii=False, separators=(",", ":")).encode())
            print(model, label, len(messages), len(shots), len(selected), schema_bytes,
                  value.input_tokens, value.estimator, durations(cold), durations(hits))


def test_resident_tool_cost(monkeypatch):
    """Use the same long multimodal request and two consecutive steps for every profile."""
    from agent.agent import get_agent
    from agent.extensions import admit_pack_tools
    from agent.tools.exposure import preferred_editor_id
    from agent.tools.runtime import assemble_tool_runtime
    from core.config import OpenBoxConfig, ProviderConfig
    from memory.tools import MEMORY_TOOL_IDS, MEMORY_WRITE_TOOL_IDS
    from tests.manual.prompt_cache_metrics import CacheRun
    from tool.framework.registry import get_tools_for_agent

    config = OpenBoxConfig(provider={"openai": ProviderConfig()})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    register_builtin_tools(load_custom=False)
    all_tools = {tool.id: tool for tool in list_tools()}
    build = get_tools_for_agent(get_agent("build").tools)
    history = [*_long_history(), {"role": "user", "content": "Review the result", "_images": _screenshots()}]
    followup = [*history, {"role": "assistant", "content": "I reviewed the result."},
                {"role": "user", "content": "Summarize the differences."}]

    for model, dialect in (("openai/gpt-4o", "litellm"), ("openai/gpt-5.1", "responses")):
        profiles = {"full_catalogue": all_tools}
        for enabled in (False, True):
            config.memory.retrieval_v2 = config.memory.semantic_recall = config.memory.lazy_read_planning = enabled
            eligible = admit_pack_tools(build, user_id="bench")
            runtime = assemble_tool_runtime(eligible, mode="portable", agent_name="build",
                                            editor_id=preferred_editor_id(model, eligible))
            included = set(runtime.provider_tools) & (MEMORY_TOOL_IDS | MEMORY_WRITE_TOOL_IDS)
            assert included == (MEMORY_TOOL_IDS | MEMORY_WRITE_TOOL_IDS if enabled else set())
            profiles["memory_on" if enabled else "memory_off"] = runtime.provider_tools
        for profile, tools in profiles.items():
            prefix = RequestPrefix(system=["Workspace instructions"], tools=FrozenProviderTools.freeze(tools, dialect))
            run = CacheRun("bench")
            for step, messages in enumerate((history, followup), 1):
                budget = measure_request(model, messages, prefix)
                payload = request_payload(model, messages, prefix)
                run.open("bench", model, payload, dialect, message_id=str(step))
                receipt = run.receipts[-1]
                assert receipt["visible_tool_count"] == len(tools)
                print(json.dumps({"profile": profile, "messages": len(messages), "input_estimate": budget.input_tokens,
                                  **receipt}, sort_keys=True))
