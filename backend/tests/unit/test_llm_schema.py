"""Regression tests for provider-compatible tool schemas."""

from dataclasses import replace
import copy
import json
from types import SimpleNamespace

import pytest

import agent.model.llm as llm
from agent.model.llm import _inline_refs, _tool_parameters_schema
from agent.model.tool_payload import build_tool_definitions
from tool.framework.registry import get_tool, register_builtin_tools


PERMANENT_MEDIA_TOOLS = (
    "video_generate",
    "video_transcribe",
    "image_gen",
    "creator_context",
)

EXPECTED_ACTIONS = {
    # prepare_template and await_ready since 7c8fa116; retry_rejected since be990e06.
    "video_generate": {
        "models", "prepare_template", "validate", "submit", "retry_rejected", "status", "await_ready",
        "wait", "cancel", "fetch", "attach",
    },
    "video_transcribe": {"submit", "status", "wait", "cancel", "retry"},
    "creator_context": {
        "get_user_context", "write_memory", "propose_memory",
        "search_memories", "list_active_memories",
    },
}


class ParametersThatMustNotBeRead:
    @classmethod
    def model_json_schema(cls):
        raise AssertionError("raw_schema must take precedence")


def test_inline_refs_preserves_a_property_literally_named_title():
    schema = {
        "title": "ProjectArgs",
        "type": "object",
        "properties": {
            "title": {"title": "Title", "type": "string"},
            "brief": {"title": "Brief", "type": "string"},
        },
        "required": ["title", "brief"],
    }

    result = _inline_refs(schema)

    assert set(result["properties"]) == {"title", "brief"}
    assert result["properties"]["title"] == {"type": "string"}
    assert result["required"] == ["title", "brief"]
    assert "ProjectArgs" not in str(result)


def test_inline_refs_is_repeatable_and_does_not_mutate_the_source():
    schema = {
        "$defs": {
            "Item": {
                "title": "Item",
                "type": "object",
                "properties": {
                    "kind": {"enum": ["a", "b"]},
                    "count": {"type": "integer", "minimum": 1, "maximum": 3},
                },
                "required": ["kind", "count"],
            }
        },
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "maxItems": 4,
                "items": {"$ref": "#/$defs/Item"},
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }
    original = {
        "$defs": {name: dict(value) for name, value in schema["$defs"].items()},
        **{key: value for key, value in schema.items() if key != "$defs"},
    }

    first = _inline_refs(schema)
    second = _inline_refs(schema)

    assert first == second
    assert schema == original
    assert "$ref" not in str(first)
    assert first["properties"]["items"]["maxItems"] == 4
    item = first["properties"]["items"]["items"]
    assert item["required"] == ["kind", "count"]
    assert item["properties"]["kind"]["enum"] == ["a", "b"]
    assert item["properties"]["count"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 3,
    }
    assert first["additionalProperties"] is False


def test_empty_raw_schema_is_respected():
    tool = SimpleNamespace(raw_schema={}, parameters=ParametersThatMustNotBeRead)
    assert _tool_parameters_schema(tool) == {}


def test_permanent_media_tool_schemas_fit_the_request_budget():
    register_builtin_tools()
    sizes = {}
    schemas = {}
    for name in PERMANENT_MEDIA_TOOLS:
        tool = get_tool(name)
        schema = _tool_parameters_schema(tool)
        schemas[name] = schema
        payload = {
            "name": name,
            "description": tool.description,
            "parameters": schema,
        }
        sizes[name] = len(json.dumps(payload, ensure_ascii=False))

        assert schema["type"] == "object", name
        assert schema["properties"], name
        assert "$ref" not in json.dumps(schema), name

    assert sum(sizes.values()) <= 10_000, sizes

    # Also budget the real provider envelopes, including their function wrappers.
    tools = {name: get_tool(name) for name in PERMANENT_MEDIA_TOOLS}
    for dialect in ("responses", "litellm"):
        wire = json.dumps(build_tool_definitions(tools, dialect),
                          ensure_ascii=False, separators=(",", ":"))
        assert len(wire) <= 10_000, (dialect, len(wire))

    for name, actions in EXPECTED_ACTIONS.items():
        assert schemas[name]["required"] == ["action"]
        assert set(schemas[name]["properties"]["action"]["enum"]) == actions

    image = get_tool("image_gen").parameters
    assert set(schemas["image_gen"]["properties"]["action"]["enum"]) == {"models", "validate", "generate"}
    assert image.model_validate({"action": "models"}).prompt is None
    for action in ("validate", "generate"):
        with pytest.raises(ValueError, match="require a prompt"):
            image.model_validate({"action": action})
    assert schemas["image_gen"]["properties"]["n"]["minimum"] == 1
    assert schemas["image_gen"]["properties"]["n"]["maximum"] == 4
    assert schemas["image_gen"]["properties"]["input_images"]["maxItems"] == 16

    generate = schemas["video_generate"]["properties"]
    assert (generate["duration"]["minimum"], generate["duration"]["maximum"]) == (-1, 300)
    assert generate["input_assets"]["maxItems"] == 8
    assert generate["seed"]["minimum"] == 0

    assert "plan_items" not in generate  # billing plans are no longer an agent argument
    assert "fresh take" in generate["idempotency_key"]["description"]
    assert generate["allow_duplicate"]["default"] is False

    for name in ("video_generate", "video_transcribe"):
        properties = schemas[name]["properties"]
        assert (properties["wait_seconds"]["minimum"],
                properties["wait_seconds"]["maximum"]) == (0.0, 25.0)
        assert (properties["idempotency_key"]["minLength"],
                properties["idempotency_key"]["maxLength"]) == (3, 180)

    context = schemas["creator_context"]["properties"]
    assert (context["limit"]["minimum"], context["limit"]["maximum"]) == (1, 100)
    assert (context["confidence"]["minimum"],
            context["confidence"]["maximum"]) == (0, 100)

    # The budget is not permission to erase the non-obvious safety contract.
    assert "idempotency_key" in get_tool("video_generate").description
    assert "ambiguous" in get_tool("video_generate").description
    assert "confirmation card" in get_tool("creator_context").description
    assert "never crosses users" in get_tool("creator_context").description


def _provider_probe_tools():
    raw_schema = {
        "$defs": {
            "Item": {
                "title": "Item",
                "type": "object",
                "properties": {
                    "title": {"title": "Title", "type": "string"},
                    "count": {"type": "integer", "minimum": 1, "maximum": 3},
                },
                "required": ["title", "count"],
            }
        },
        "title": "Probe",
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "maxItems": 4,
                "items": {"$ref": "#/$defs/Item"},
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }
    tools = {
        "schema_probe": SimpleNamespace(
            description="nested schema probe",
            raw_schema=raw_schema,
            parameters=ParametersThatMustNotBeRead,
        ),
        "empty_probe": SimpleNamespace(
            description="empty schema probe",
            raw_schema={},
            parameters=ParametersThatMustNotBeRead,
        ),
    }
    return raw_schema, tools


def _assert_stable_normalized_provider_tools(captured, raw_schema, nested):
    assert len(captured) == 2
    first = captured[0]["tools"]
    second = captured[1]["tools"]
    assert first == second

    first_by_name = {
        normalized["name"]: normalized
        for normalized in (nested(item) for item in first)
    }
    schema = first_by_name["schema_probe"]["parameters"]
    assert "$defs" not in schema
    assert "$ref" not in json.dumps(schema)
    assert schema["properties"]["items"]["maxItems"] == 4
    item = schema["properties"]["items"]["items"]
    assert item["properties"]["title"] == {"type": "string"}
    assert item["properties"]["count"] == {
        "type": "integer", "minimum": 1, "maximum": 3,
    }
    assert first_by_name["empty_probe"]["parameters"] == {}

    # Both provider calls reused this exact source object.
    assert "$defs" in raw_schema
    assert raw_schema["properties"]["items"]["items"] == {
        "$ref": "#/$defs/Item"
    }


@pytest.mark.asyncio
async def test_responses_payload_uses_stable_normalized_schemas(monkeypatch):
    import httpx

    raw_schema, tools = _provider_probe_tools()
    original = copy.deepcopy(raw_schema)
    captured = []

    class FakeResponse:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def aiter_lines(self):
            yield 'data: {"type":"response.completed","response":{"id":"schema-probe","output":[]}}'
            yield "data: [DONE]"

    class FakeClient:
        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def stream(self, _method, _url, **kwargs):
            captured.append(copy.deepcopy(kwargs["json"]))
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        llm, "provider_kwargs",
        lambda _model: {"api_key": "test", "api_base": "https://example.test/v1"},
    )
    monkeypatch.setattr(llm, "_get_variant_kwargs", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(llm, "model_profile", lambda model, real=llm.model_profile: replace(real(model), max_output=1000))

    for _ in range(2):
        events = [
            event
            async for event in llm._stream_responses_api(
                "openai/gpt-5-test", [], [], tools
            )
        ]
        assert events[-1]["type"] == "finish"

    _assert_stable_normalized_provider_tools(captured, raw_schema, lambda item: item)
    assert raw_schema == original


@pytest.mark.asyncio
async def test_litellm_payload_uses_stable_normalized_schemas(monkeypatch):
    import litellm

    raw_schema, tools = _provider_probe_tools()
    original = copy.deepcopy(raw_schema)
    captured = []

    class EmptyStream:
        _hidden_params = {}
        usage = None
        sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.sent:
                from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices
                self.sent = True
                return ModelResponseStream(choices=[StreamingChoices(
                    index=0, delta=Delta(), finish_reason="stop")])
            raise StopAsyncIteration

    async def fake_completion(**kwargs):
        assert kwargs["timeout"].connect == 10 and kwargs["timeout"].write == 30
        assert kwargs["timeout"].read == 60 and kwargs["num_retries"] == 0
        captured.append(copy.deepcopy(kwargs))
        return EmptyStream()

    # _stream_litellm_direct configures these module globals. Register their
    # current values with monkeypatch so this test restores them afterwards.
    for setting in ("modify_params", "drop_params", "reasoning_auto_summary"):
        monkeypatch.setattr(litellm, setting, getattr(litellm, setting))
    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    monkeypatch.setattr(llm, "_get_variant_kwargs", lambda *_args: {})
    monkeypatch.setattr(llm, "model_profile", lambda model, real=llm.model_profile: replace(real(model), max_output=1000))
    monkeypatch.setattr(llm, "_detect_provider", lambda _model: "anthropic")

    for _ in range(2):
        events = [
            event
            async for event in llm._stream_litellm_direct(
                "anthropic/test", [], [], tools
            )
        ]
        assert events[-1]["type"] == "finish"

    def nested(item):
        return item["function"]

    _assert_stable_normalized_provider_tools(captured, raw_schema, nested)
    assert raw_schema == original
