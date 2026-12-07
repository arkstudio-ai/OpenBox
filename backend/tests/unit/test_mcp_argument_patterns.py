"""MCP arguments are checked locally without running the server's regular expressions.

The local check runs synchronously on the event loop. A server could declare a
pattern such as ``^(a+)+$``; with Python's backtracking engine one short
argument then stalls every session in the backend process (0.6 s at 24
characters, five times slower for every two more). The server validates its
own arguments, so the local check drops the server's regexes and stays a
looser early check, never a stricter one.
"""
import time

import pytest
from pydantic import ValidationError

from mcp.catalogue import checked_arguments, input_validator, make_raw_schema_model

EVIL = "^(a+)+$"


def test_a_catastrophic_pattern_neither_blocks_nor_rejects():
    schema = {"type": "object", "properties": {"q": {"type": "string", "pattern": EVIL}}, "required": ["q"]}
    started = time.monotonic()
    assert checked_arguments(input_validator(schema), {"q": "a" * 60 + "!"}) == {"q": "a" * 60 + "!"}
    assert time.monotonic() - started < 0.5


def test_patterns_are_dropped_everywhere_a_subschema_can_hold_one():
    schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "string", "pattern": EVIL}},
            "tuple": {"type": "array", "prefixItems": [{"type": "string", "pattern": EVIL}]},
            "choice": {"anyOf": [{"type": "string", "pattern": EVIL}, {"type": "integer"}]},
            "names": {"type": "object", "propertyNames": {"pattern": EVIL}},
            "ref": {"$ref": "#/$defs/slow"},
        },
        "$defs": {"slow": {"type": "string", "pattern": EVIL}},
    }
    long = "a" * 60 + "!"
    arguments = {"items": [long], "tuple": [long], "choice": long, "names": {long: 1}, "ref": long}
    started = time.monotonic()
    assert checked_arguments(input_validator(schema), arguments) == arguments
    assert time.monotonic() - started < 0.5


def test_pattern_properties_no_longer_make_names_fail_additional_properties():
    schema = {"type": "object", "patternProperties": {EVIL: {"type": "string"}}, "additionalProperties": False}
    started = time.monotonic()
    assert checked_arguments(input_validator(schema), {"a" * 60 + "!": "x"})
    assert time.monotonic() - started < 0.5


def test_everything_else_is_still_checked_locally():
    schema = {"type": "object", "additionalProperties": False, "required": ["pattern"],
              "properties": {"pattern": {"type": "string", "maxLength": 3, "pattern": EVIL},
                             "count": {"type": "integer", "minimum": 1}}}
    validator = input_validator(schema)
    # A property that is itself named "pattern" keeps its schema.
    assert checked_arguments(validator, {"pattern": "abc", "count": 2}) == {"pattern": "abc", "count": 2}
    for wrong in ({"pattern": "abcd"}, {"pattern": 1}, {"pattern": "a", "count": 0}, {"count": 2},
                  {"pattern": "a", "extra": True}):
        with pytest.raises(ValueError, match="do not satisfy"):
            checked_arguments(validator, wrong)


def test_the_model_facing_schema_still_shows_the_servers_pattern():
    schema = {"type": "object", "properties": {"code": {"type": "string", "pattern": "^[A-Z]{3}$"}}}
    model = make_raw_schema_model(schema, "mcp:v2:test:tool")
    assert model.model_json_schema()["properties"]["code"]["pattern"] == "^[A-Z]{3}$"
    assert model.model_validate({"code": "lowercase is left to the server"})
    with pytest.raises(ValidationError):
        model.model_validate({"code": 7})
