"""Canonical tool-definition serialization and payload measurement.

Every provider path and every budget test must use these builders.  Keeping
the byte-counting beside the production serializer prevents a test from
measuring a Pydantic intermediate that is never sent on the wire.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from functools import lru_cache
import json
from types import MappingProxyType
from typing import Literal, Mapping

from agent.model.image_tokens import TileProfile, WireImageMeter
from core.token import token_estimate
from tool.framework.tool import ToolInfo


ToolDialect = Literal["responses", "litellm"]


@dataclass(frozen=True)
class ToolDefinitionSize:
    """Size breakdown for one serialized tool definition."""

    tool_id: str
    definition_chars: int
    description_chars: int
    schema_chars: int


@dataclass(frozen=True)
class ToolPayloadMetrics:
    """The three distinct definition budgets used by exposure planning."""

    dialect: ToolDialect
    tool_count: int
    catalogue_wire_definition_chars: int
    initial_model_visible_definition_chars: int
    revealed_model_visible_definition_chars: int
    catalogue_wire_proxy_tokens: int
    initial_model_visible_proxy_tokens: int
    revealed_model_visible_proxy_tokens: int
    items: tuple[ToolDefinitionSize, ...]
    source_counts: tuple[tuple[str, int], ...]

    @property
    def largest_items(self) -> tuple[ToolDefinitionSize, ...]:
        return tuple(
            sorted(self.items, key=lambda item: (-item.definition_chars, item.tool_id))[:5]
        )


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@lru_cache(maxsize=1)
def _proxy_encoding():
    from core.local_tokenizer import load_local_encoding

    return load_local_encoding()


def measure_proxy_tokens(text: str) -> tuple[int, str]:
    """Return a count and the version of the estimator that actually produced it."""
    encoding = _proxy_encoding()
    if encoding is not None:
        try:
            return len(encoding.encode(text, disallowed_special=())), "o200k_base-v1"
        except Exception:
            # A locally unavailable tokenizer must not reject a model request.
            pass
    return max(token_estimate(text), (len(text.encode("utf-8")) + 2) // 3), "utf8-proxy-v1"


def measure_wire_input(value: object, *, image_profile: TileProfile | None = None) -> tuple[int, str]:
    """Count wire text and visual input, keeping binary data out of the tokenizer."""
    meter = None
    visual_tokens = 0

    def normalized(item):
        nonlocal meter, visual_tokens
        if isinstance(item, dict):
            kind = item.get("type")
            if kind in ("image_url", "input_image"):
                if meter is None:
                    meter = WireImageMeter(image_profile)
                source = item.get("image_url")
                if kind == "image_url":
                    image = source if isinstance(source, dict) else {}
                    detail, url = image.get("detail", "auto"), image.get("url")
                else:
                    detail, url = item.get("detail", "auto"), source
                visual_tokens += meter.tokens(url, detail)
                return {"type": "image", "detail": detail if detail in ("auto", "low", "high", "original") else "unknown"}
            return {key: normalized(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalized(child) for child in item]
        return item

    # Tool schema examples may themselves contain image-shaped dictionaries;
    # all of their literal text is visible to the model.
    if isinstance(value, dict) and ("input" in value or "messages" in value):
        wire = {key: normalized(child) if key in ("input", "messages") else child for key, child in value.items()}
    else:
        wire = normalized(value)
    text = json.dumps(wire, ensure_ascii=False, separators=(",", ":"), default=str)
    tokens, estimator = measure_proxy_tokens(text)
    if meter is None:
        return tokens, f"request-v1/{estimator}"
    rule = f"tiles-{image_profile.base}-{image_profile.tile}" if image_profile else "fallback"
    return tokens + visual_tokens, f"request-image-v2/{rule}/{estimator}"


def proxy_token_count(text: str) -> int:
    return measure_proxy_tokens(text)[0]


def _noop_definition(dialect: ToolDialect) -> dict:
    if dialect != "litellm":
        raise ValueError("_noop compatibility definition is LiteLLM-only")
    return {"type": "function", "function": {
        "name": "_noop",
        "description": "Placeholder for proxy compatibility",
        "parameters": {"type": "object", "properties": {}},
    }}


def _parameters_schema(tool: ToolInfo) -> dict:
    # Local import avoids making schema normalization depend on this module
    # while agent.model.llm keeps the compatibility exports used by existing tests.
    from agent.model.llm import _tool_parameters_schema

    return _tool_parameters_schema(tool)


def _wire_function(function: dict, dialect: ToolDialect) -> dict:
    if dialect == "responses":
        return {"type": "function", **function}
    if dialect == "litellm":
        return {"type": "function", "function": function}
    raise ValueError(f"Unsupported tool dialect: {dialect}")


def build_tool_definitions(
    tools: Mapping[str, ToolInfo],
    dialect: ToolDialect,
    *,
    include_noop: bool = False,
) -> list[dict]:
    """Build the exact provider definitions in deterministic mapping order."""

    definitions: list[dict] = []
    if include_noop:
        definitions.append(_noop_definition(dialect))
    for tool_id, tool in tools.items():
        function = {
            "name": tool_id,
            "description": tool.description,
            "parameters": _parameters_schema(tool),
        }
        definitions.append(_wire_function(function, dialect))
    return definitions


@dataclass(frozen=True, slots=True, eq=False)
class FrozenProviderTools(Mapping[str, ToolInfo]):
    """One step's provider names, callables and owned wire definitions."""

    _tools: Mapping[str, ToolInfo]
    dialect: ToolDialect
    wire_json: str = field(repr=False)

    @classmethod
    def freeze(cls, tools: Mapping[str, ToolInfo], dialect: ToolDialect) -> FrozenProviderTools:
        if isinstance(tools, cls):
            if tools.dialect == dialect:
                return tools
            return cls(tools._tools, dialect, _compact(tools.definitions(dialect)))
        owned = {}
        for name, tool in tools.items():
            clone = copy.copy(tool)
            if getattr(clone, "raw_schema", None) is not None:
                clone.raw_schema = copy.deepcopy(clone.raw_schema)
            owned[name] = clone
        # The SDK may annotate nested schemas. Each reader gets its own JSON
        # containers, while the bytes used for the checkpoint stay immutable.
        return cls(MappingProxyType(owned), dialect, _compact(build_tool_definitions(owned, dialect)))

    def __getitem__(self, name: str) -> ToolInfo:
        return self._tools[name]

    def __iter__(self):
        return iter(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def definitions(self, dialect: ToolDialect) -> list[dict]:
        definitions = json.loads(self.wire_json)
        if dialect == self.dialect:
            return definitions
        # A different route still uses the captured schema, including for
        # parameter models whose model_json_schema() changes at runtime.
        for index, definition in enumerate(definitions):
            definition.pop("type")
            function = definition["function"] if self.dialect == "litellm" else definition
            definitions[index] = _wire_function(function, dialect)
        return definitions


def request_tool_definitions(tools: Mapping[str, ToolInfo], dialect: ToolDialect, *,
                             include_noop: bool = False) -> list[dict]:
    """Read the bound wire contract, or build it for a caller supplying live tools."""
    if isinstance(tools, FrozenProviderTools):
        definitions = tools.definitions(dialect)
        if include_noop:
            definitions.insert(0, _noop_definition(dialect))
        return definitions
    return build_tool_definitions(tools, dialect, include_noop=include_noop)


def _definition_id(definition: dict, dialect: ToolDialect) -> str:
    if dialect == "responses":
        return str(definition.get("name", ""))
    return str((definition.get("function") or {}).get("name", ""))


def _function_payload(definition: dict, dialect: ToolDialect) -> dict:
    return definition if dialect == "responses" else definition["function"]


def _serialized_chars(definitions: list[dict]) -> int:
    # An omitted tools field costs zero bytes; an empty JSON array is not sent
    # by either provider adapter.
    return len(_compact(definitions)) if definitions else 0


def measure_tool_definitions(
    tools: Mapping[str, ToolInfo],
    dialect: ToolDialect,
    *,
    direct_ids: frozenset[str] | set[str] | None = None,
    revealed_ids: frozenset[str] | set[str] | None = None,
    sources: Mapping[str, str] | None = None,
    include_noop: bool = False,
) -> ToolPayloadMetrics:
    """Serialize once and report wire, initial-visible, and revealed budgets.

    ``direct_ids=None`` is the legacy-eager baseline: every supplied tool is
    initially visible.  Revealed definitions are a separate delta and default
    to an empty set.
    """

    definitions = request_tool_definitions(tools, dialect, include_noop=include_noop)
    direct = set(tools) if direct_ids is None else set(direct_ids)
    if include_noop:
        direct.add("_noop")
    revealed = set(revealed_ids or ())
    initial_definitions = [
        definition
        for definition in definitions
        if _definition_id(definition, dialect) in direct
    ]
    revealed_definitions = [
        definition
        for definition in definitions
        if _definition_id(definition, dialect) in revealed
    ]

    wire_text = _compact(definitions) if definitions else ""
    initial_text = _compact(initial_definitions) if initial_definitions else ""
    revealed_text = _compact(revealed_definitions) if revealed_definitions else ""
    items = []
    last_index = len(definitions) - 1
    for index, definition in enumerate(definitions):
        function = _function_payload(definition, dialect)
        # Attribute the array delimiters and commas to items so a breakdown
        # sums exactly to the measured wire payload instead of being off by
        # punctuation.  This also makes CI deltas auditable without a hidden
        # global overhead bucket.
        punctuation_chars = 1 + (1 if index == last_index else 0)
        items.append(
            ToolDefinitionSize(
                tool_id=_definition_id(definition, dialect),
                definition_chars=len(_compact(definition)) + punctuation_chars,
                description_chars=len(_compact(function.get("description", ""))),
                schema_chars=len(_compact(function.get("parameters", {}))),
            )
        )

    source_totals: dict[str, int] = {}
    for definition in definitions:
        tool_id = _definition_id(definition, dialect)
        source = "synthetic" if tool_id == "_noop" else (sources or {}).get(tool_id, "unknown")
        source_totals[source] = source_totals.get(source, 0) + 1

    return ToolPayloadMetrics(
        dialect=dialect,
        tool_count=len(definitions),
        catalogue_wire_definition_chars=_serialized_chars(definitions),
        initial_model_visible_definition_chars=_serialized_chars(initial_definitions),
        revealed_model_visible_definition_chars=_serialized_chars(revealed_definitions),
        catalogue_wire_proxy_tokens=proxy_token_count(wire_text),
        initial_model_visible_proxy_tokens=proxy_token_count(initial_text),
        revealed_model_visible_proxy_tokens=proxy_token_count(revealed_text),
        items=tuple(items),
        source_counts=tuple(sorted(source_totals.items())),
    )
