"""Main-chat structured output is validated against the caller's schema.

The synthetic tool's parameters are a pass-through model, so before this
anything the model sent was captured as the answer. It now uses the subtask
path's validator: a violation goes back to the model and nothing is captured.
"""
import asyncio

from agent.structured_output import create_structured_output_tool

SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "count": {"type": "integer"}},
    "required": ["name"],
    "additionalProperties": False,
}


def _run(schema, payload):
    captured = []
    tool = create_structured_output_tool(schema, captured.append)
    result = asyncio.run(tool.execute(payload, None))
    return captured, result


def test_valid_answer_is_captured():
    captured, result = _run(SCHEMA, {"name": "openbox", "count": 3})
    assert captured == [{"name": "openbox", "count": 3}]
    assert result.metadata.get("structured") is True


def test_wrong_type_is_rejected_and_not_captured():
    captured, result = _run(SCHEMA, {"name": "openbox", "count": "three"})
    assert captured == []
    assert result.metadata.get("error") is True
    assert result.metadata.get("structured") is False
    assert "count" in result.output and "StructuredOutput again" in result.output
    assert "subagent" not in result.output


def test_missing_required_field_is_rejected():
    captured, result = _run(SCHEMA, {"count": 1})
    assert captured == []
    assert "name" in result.output


def test_extra_field_is_rejected_when_schema_forbids_it():
    captured, _ = _run(SCHEMA, {"name": "x", "extra": True})
    assert captured == []


def test_schema_outside_the_validator_bounds_keeps_old_behaviour():
    # Not an object schema with properties: captured unvalidated, as before.
    schema = {"type": "object", "additionalProperties": {"type": "string"}}
    captured, result = _run(schema, {"anything": 1})
    assert captured == [{"anything": 1}]
    assert result.metadata.get("structured") is True


# The caller's schema comes from the API (PromptBody.format), so checking it
# locally must never run its regular expressions or fetch what it points at.

REGEX_SCHEMA = {
    "type": "object",
    "properties": {"x": {"type": "string", "pattern": "^(a+)+$"}},
    "required": ["x"],
}


def test_a_schema_with_a_pattern_is_not_run_locally():
    from agent.structured_output import _validator

    # Checked first: were the pattern run, the answer below would backtrack for hours.
    assert _validator(REGEX_SCHEMA) is None
    captured, result = _run(REGEX_SCHEMA, {"x": "a" * 40 + "!"})
    assert captured == [{"x": "a" * 40 + "!"}]
    assert result.metadata.get("structured") is True


def test_pattern_properties_are_not_run_locally_either():
    from agent.structured_output import _validator

    schema = {"type": "object", "properties": {"a": {"type": "string"}},
              "patternProperties": {"^(a+)+$": {"type": "string"}}}
    assert _validator(schema) is None


def test_a_property_named_pattern_does_not_switch_validation_off():
    from agent.structured_output import _validator

    schema = {"type": "object", "properties": {"pattern": {"type": "string"}}}
    assert _validator(schema) is not None
    captured, _ = _run(schema, {"pattern": 3})
    assert captured == []


def _no_network(monkeypatch):
    import urllib.request

    import jsonschema.validators

    def refuse(*args, **kwargs):
        raise AssertionError("schema validation tried to fetch a document")

    monkeypatch.setattr(jsonschema.validators, "urlopen", refuse, raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)


def test_a_reference_to_another_document_is_never_fetched(monkeypatch):
    from agent.structured_output import _validator

    _no_network(monkeypatch)
    for keyword in ("$ref", "$dynamicRef"):
        schema = {"type": "object",
                  "properties": {"x": {keyword: "http://100.100.100.200/latest/meta-data"}}}
        assert _validator(schema) is None
        captured, result = _run(schema, {"x": 1})
        assert captured == [{"x": 1}]
        assert result.metadata.get("structured") is True


def test_a_reference_inside_the_schema_is_still_checked(monkeypatch):
    _no_network(monkeypatch)
    schema = {"type": "object", "$defs": {"n": {"type": "integer"}},
              "properties": {"x": {"$ref": "#/$defs/n"}}, "required": ["x"]}
    captured, result = _run(schema, {"x": "one"})
    assert captured == []
    assert result.metadata.get("error") is True
    captured, _ = _run(schema, {"x": 1})
    assert captured == [{"x": 1}]


def test_the_subtask_validator_refuses_a_reference_it_would_have_to_fetch(monkeypatch):
    import pytest

    from agent.subagent_composition import SubagentCompositionError, validate_structured_result

    _no_network(monkeypatch)
    schema = {"type": "object", "properties": {"x": {"$ref": "https://example.invalid/s.json"}}}
    with pytest.raises(SubagentCompositionError, match="outside itself"):
        validate_structured_result(schema, {"x": 1})
