"""Structured output: making the model answer in a caller-supplied JSON shape.

Implemented as a synthetic tool rather than a provider `response_format`,
following opencode. The reason is reach: every provider that supports tool
calling supports this, while native JSON-schema response formats are supported
by a much smaller set and behave inconsistently across the OpenAI-compatible
gateways people actually deploy behind.

The model is told it must call the tool; the arguments it passes *are* the
answer. Nothing needs parsing out of prose.
"""
from __future__ import annotations

from typing import Any, Callable

from pydantic import BaseModel, ConfigDict

from core.log import create_logger
from tool.framework.tool import ToolInfo, ToolResult, define_tool

log = create_logger("agent.structured_output")

TOOL_NAME = "StructuredOutput"

DESCRIPTION = (
    "Use this tool to return your final response in the requested structured "
    "format. Call it once, with your complete answer as the arguments."
)

SYSTEM_PROMPT = (
    "IMPORTANT: The user has requested structured output. You MUST use the "
    f"{TOOL_NAME} tool to provide your final response. Do NOT respond with "
    f"plain text — you MUST call the {TOOL_NAME} tool with your answer "
    "formatted according to the schema."
)


class _Passthrough(BaseModel):
    """Carrier for whatever the caller's schema declares.

    define_tool validates arguments against this before handing them to
    execute(), so it must accept unknown fields — the real shape is only known
    at runtime and is advertised separately via raw_schema. A plain BaseModel
    here would validate cleanly and silently discard the entire answer.
    """

    model_config = ConfigDict(extra="allow")


def requested_schema(message) -> dict | None:
    """The JSON schema a user message is asking for, if any.

    Accepts opencode's shape — {"type": "json_schema", "schema": {...}} — and
    tolerates a bare schema dict, since that is the obvious thing for an API
    client to send.
    """
    fmt = getattr(message, "format", None)
    if not isinstance(fmt, dict):
        return None
    if fmt.get("type") == "json_schema":
        schema = fmt.get("schema")
        return schema if isinstance(schema, dict) else None
    # A bare schema, e.g. {"type": "object", "properties": {...}}
    if fmt.get("type") == "object" and "properties" in fmt:
        return fmt
    return None


#: Keywords whose evaluation runs a regular expression from the caller's schema.
#: Python's ``re`` has no time limit and validation runs on the event loop, so one
#: pattern with a nested quantifier (``^(a+)+$``) against a crafted answer would
#: stall the whole process.
_REGEX_KEYWORDS = ("pattern", "patternProperties")
#: Keywords that can name another document. Only a fragment of this schema
#: (``#...``) stays local; anything else would be retrieved from wherever it points.
_REFERENCE_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")


def _not_validated_locally(schema: dict) -> str | None:
    """Why the caller's schema is not checked here, else None.

    The walk is deliberately coarse: a matching key anywhere, even in an
    ``enum`` value or a property named like a keyword, counts. Its only cost is
    an answer captured unvalidated, which is what happened before validation
    existed.
    """
    stack: list[Any] = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("pattern"), str) or "patternProperties" in node:
                return "the schema uses regular expressions"
            for keyword in _REFERENCE_KEYWORDS:
                target = node.get(keyword)
                if target is not None and not (isinstance(target, str) and target.startswith("#")):
                    return "the schema refers to a document outside itself"
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _validator(schema: dict) -> dict | None:
    """The caller's schema in the subtask path's canonical, bounded form.

    None when the schema is outside those bounds (not an object schema with
    properties, too large, or not valid JSON Schema), or when checking it here
    would run the caller's regular expressions or fetch another document: the
    answer is then captured unvalidated, as before, rather than made
    impossible to give.
    """
    from agent.subagent_composition import SubagentCompositionError, validate_output_schema

    try:
        canonical = validate_output_schema(schema)
    except SubagentCompositionError as exc:
        log.warning("Structured output schema not validated: %s", exc)
        return None
    reason = _not_validated_locally(canonical) if canonical is not None else None
    if reason is not None:
        log.warning("Structured output schema not validated: %s", reason)
        return None
    return canonical


def create_structured_output_tool(schema: dict, on_success: Callable[[Any], None]) -> ToolInfo:
    """A tool whose parameters are the caller's schema.

    define_tool only checks the arguments against a pass-through model, so
    execute() validates them against the caller's schema with the subtask
    path's validator. A violation goes back to the model as a tool error and
    nothing is captured; a valid answer is captured.
    """
    # $schema is a document-level annotation; providers reject it inside a
    # tool's parameter schema.
    advertised = {k: v for k, v in schema.items() if k != "$schema"}
    canonical = _validator(advertised)

    async def execute(args, ctx) -> ToolResult:
        payload = args.model_dump() if hasattr(args, "model_dump") else args
        if canonical is not None:
            from agent.subagent_composition import SubagentCompositionError, validate_structured_result

            try:
                payload = validate_structured_result(canonical, payload)
            except SubagentCompositionError as exc:
                reason = str(exc).removeprefix("subagent ")
                return ToolResult(
                    title="Structured Output rejected",
                    output=(f"The arguments do not match the requested schema: {reason}. "
                            f"Call {TOOL_NAME} again with arguments that match the schema."),
                    metadata={"structured": False, "error": True},
                )
        on_success(payload)
        return ToolResult(
            title="Structured Output",
            output="Structured output captured.",
            metadata={"structured": True},
        )

    return define_tool(
        TOOL_NAME,
        description=DESCRIPTION,
        parameters=_Passthrough,
        execute=execute,
        sandbox_required=False,
        never_prune=True,
        raw_schema=advertised,
    )
