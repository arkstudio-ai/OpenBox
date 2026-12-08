"""Production tool serialization and definition budget measurement."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

import agent.model.tool_payload as payload
from agent.model.tool_payload import build_tool_definitions, measure_tool_definitions


class ParametersThatMustNotBeRead:
    @classmethod
    def model_json_schema(cls):
        raise AssertionError("raw_schema must take precedence")


def _tools():
    schema = {
        "$defs": {
            "Item": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            }
        },
        "type": "object",
        "properties": {"item": {"$ref": "#/$defs/Item"}},
        "required": ["item"],
    }
    return schema, {
        "alpha": SimpleNamespace(
            description="first definition",
            raw_schema=schema,
            parameters=ParametersThatMustNotBeRead,
        ),
        "beta": SimpleNamespace(
            description="second definition",
            raw_schema={"type": "object", "properties": {}},
            parameters=ParametersThatMustNotBeRead,
        ),
    }


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def test_responses_builder_and_meter_share_the_exact_serialization():
    raw_schema, tools = _tools()
    original = copy.deepcopy(raw_schema)

    definitions = build_tool_definitions(tools, "responses")
    metrics = measure_tool_definitions(
        tools,
        "responses",
        direct_ids={"alpha"},
        revealed_ids={"beta"},
        sources={"alpha": "platform", "beta": "sandbox"},
    )

    assert [item["name"] for item in definitions] == ["alpha", "beta"]
    assert metrics.catalogue_wire_definition_chars == len(_compact(definitions))
    assert metrics.initial_model_visible_definition_chars == len(_compact([definitions[0]]))
    assert metrics.revealed_model_visible_definition_chars == len(_compact([definitions[1]]))
    assert {item.tool_id for item in metrics.items} == {"alpha", "beta"}
    assert sum(item.definition_chars for item in metrics.items) == metrics.catalogue_wire_definition_chars
    assert dict(metrics.source_counts) == {"platform": 1, "sandbox": 1}
    assert raw_schema == original
    assert "$ref" not in _compact(definitions)


def test_litellm_builder_has_the_real_function_wrapper():
    _schema, tools = _tools()
    definitions = build_tool_definitions(tools, "litellm")
    metrics = measure_tool_definitions(tools, "litellm")

    assert definitions[0] == {
        "type": "function",
        "function": {
            "name": "alpha",
            "description": "first definition",
            "parameters": {
                "type": "object",
                "properties": {
                    "item": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                    }
                },
                "required": ["item"],
            },
        },
    }
    assert metrics.catalogue_wire_definition_chars == len(_compact(definitions))
    assert metrics.initial_model_visible_definition_chars == metrics.catalogue_wire_definition_chars
    assert metrics.revealed_model_visible_definition_chars == 0


def test_empty_tool_payload_costs_zero_not_an_unsent_empty_array():
    metrics = measure_tool_definitions({}, "responses")
    assert metrics.tool_count == 0
    assert metrics.catalogue_wire_definition_chars == 0
    assert metrics.initial_model_visible_definition_chars == 0
    assert metrics.revealed_model_visible_definition_chars == 0


def test_litellm_noop_is_built_and_measured_by_the_same_serializer():
    definitions = build_tool_definitions({}, "litellm", include_noop=True)
    metrics = measure_tool_definitions({}, "litellm", include_noop=True)

    assert definitions[0]["function"]["name"] == "_noop"
    assert metrics.tool_count == 1
    assert metrics.catalogue_wire_definition_chars == len(_compact(definitions))
    assert metrics.initial_model_visible_definition_chars == metrics.catalogue_wire_definition_chars
    assert dict(metrics.source_counts) == {"synthetic": 1}


@pytest.mark.parametrize("dialect", ["litellm", "responses"])
def test_frozen_definitions_own_nested_schemas_and_refresh_on_the_next_step(dialect):
    raw, tools = _tools()
    bound = {"wire_alias": tools["alpha"]}
    original = build_tool_definitions(bound, dialect)
    alternate = "responses" if dialect == "litellm" else "litellm"
    original_alternate = build_tool_definitions(bound, alternate)
    first = payload.FrozenProviderTools.freeze(bound, dialect)
    wire = payload.request_tool_definitions(first, dialect)
    assert wire == original and "wire_alias" in _compact(wire)
    function = wire[0].get("function", wire[0])
    function["parameters"]["properties"].clear()
    first["wire_alias"].raw_schema.clear()
    raw["$defs"]["Item"]["properties"]["value"]["type"] = "integer"
    tools["alpha"].description = "new version"

    assert payload.request_tool_definitions(first, dialect) == original
    assert payload.request_tool_definitions(first, alternate) == original_alternate
    next_step = payload.FrozenProviderTools.freeze(bound, dialect)
    current = payload.request_tool_definitions(next_step, dialect)
    assert current == build_tool_definitions(bound, dialect)
    assert "integer" in _compact(current) and "new version" in _compact(current)


def test_empty_frozen_tools_select_noop_from_each_projected_history(monkeypatch):
    from agent.context.budget import RequestPrefix, request_payload
    from tests.support.model_routes import route_to_responses
    route_to_responses(monkeypatch, "openai/gpt-5.4")

    prefix = RequestPrefix(tools=payload.FrozenProviderTools.freeze({}, "litellm"))
    history = [{"role": "tool", "content": "result", "tool_call_id": "call"}]
    assert request_payload("openai/gpt-4o", [], prefix)["tools"] == []
    wire = request_payload("openai/gpt-4o", history, prefix)["tools"]
    assert wire == build_tool_definitions({}, "litellm", include_noop=True)
    wire[0]["function"]["parameters"]["properties"]["wrong"] = {}
    assert request_payload("openai/gpt-4o", history, prefix)["tools"] != wire
    assert request_payload("openai/gpt-5.4", history, prefix)["tools"] == []


def test_proxy_tokenizer_failure_falls_back_without_blocking(monkeypatch):
    class BrokenEncoding:
        def encode(self, _text):
            raise RuntimeError("tokenizer unavailable")

    monkeypatch.setattr(payload, "_proxy_encoding", lambda: None)
    fallback = payload.measure_proxy_tokens("中文参数")
    monkeypatch.setattr(payload, "_proxy_encoding", lambda: BrokenEncoding())
    assert payload.measure_proxy_tokens("中文参数") == fallback
    _schema, tools = _tools()
    metrics = measure_tool_definitions(tools, "responses")
    assert metrics.catalogue_wire_proxy_tokens > 0


@pytest.mark.parametrize(("model", "dialect"), [("openai/gpt-4o", "litellm"), ("openai/gpt-5.1", "responses")])
def test_frozen_schemas_decode_once_on_budget_hit_and_reprice_new_binding(monkeypatch, model, dialect):
    from agent.context.budget import AttemptMeasurement, RequestPrefix, measure_request
    from tests.support.model_routes import route_to_responses
    if dialect == "responses":
        route_to_responses(monkeypatch, model)

    schema, tools = _tools()
    frozen = payload.FrozenProviderTools.freeze(tools, dialect)
    original = payload.FrozenProviderTools.definitions
    reads = []
    def observed(self, target):
        reads.append(target)
        return original(self, target)
    monkeypatch.setattr(payload.FrozenProviderTools, "definitions", observed)
    memo = AttemptMeasurement()
    messages = [{"role": "user", "content": "review"}]
    def measure(binding):
        return measure_request(model, messages, RequestPrefix(tools=binding), memo=memo)
    initial = measure(frozen)
    schema["description"] = "long field " * 500
    assert measure(frozen) is initial and reads == [dialect]
    assert measure(payload.FrozenProviderTools.freeze(tools, dialect)).input_tokens > initial.input_tokens
    assert reads == [dialect, dialect]
