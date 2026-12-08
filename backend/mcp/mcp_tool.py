"""MCP discovery evidence, authorization and tool execution."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.log import create_logger
from tool.framework.permission_subjects import PermissionSubjects
from tool.framework.tool import DelegatedToolArguments, ToolInfo, ToolResult, ToolContext, define_tool

from mcp.catalogue import (
    MCP_CANONICAL_DIGEST_LEN, McpBinding, McpMetaIndexEntry, bounded_meta_text, build_bindings,
    build_meta_search_index, catalogue_generation, checked_arguments, get_cached_schema_models,
    get_normalization_artifacts, input_validator, length_prefixed, make_raw_schema_model,
    mcp_normalization_cache_key, sandbox_identity,
)

# Public catalogue constants also remain importable from the tool entry point.
from mcp.catalogue import (  # noqa: F401
    MAX_TOOL_NAME_LEN, MCP_CANONICAL_PREFIX, MCP_META_INDEX_NAME_CHARS, MCP_META_INDEX_HINT_CHARS,
    MCP_META_INDEX_PARAMETER_LIMIT, MCP_META_INDEX_PARAMETER_NAME_CHARS,
    MCP_META_INDEX_PARAMETER_DESCRIPTION_CHARS, MCP_META_INDEX_SERVER_CHARS,
    MCP_NORMALIZATION_CACHE_TTL_SECONDS, MCP_NORMALIZATION_CACHE_MAX_ENTRIES, MCP_NORMALIZATION_DIALECT,
)

log = create_logger("tool.mcp")

MCP_EVIDENCE_TTL_SECONDS = 300.0
MCP_EVIDENCE_MAX_ENTRIES = 4096
MCP_DIRECT_SINGLE_HARD_CHARS = 5_000
MCP_DIRECT_TOTAL_HARD_CHARS = 32_000
MCP_META_INDEX_SERVER_LIMIT = 20
MCP_RESOURCE_CANONICAL_PREFIX = "mcp-resource:v1:"
MCP_RESOURCE_TITLE_CHARS = 160
MCP_FAILURE_IDENTITY_CHARS = 128
MCP_FAILURE_DETAIL_CHARS = 500
MCP_FAILURE_MAX_BYTES = 2_000


# Discovery evidence is deliberately server-side state. The model receives a
# canonical ID, never a bearer token it could replay in a different scope.
# Values are monotonic expirations; every key also carries all relevant scope
# and catalogue fields (see _evidence_key).
_DISCOVERY_EVIDENCE: dict[tuple[str, ...], float] = {}


def _canonical_resource_id(server: object, uri: object) -> str:
    """Return a fixed-size permission subject for one exact MCP resource."""

    digest = hashlib.sha256(
        length_prefixed((str(server or ""), str(uri or "")))
    ).digest()
    token = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    assert len(token) == MCP_CANONICAL_DIGEST_LEN
    return f"{MCP_RESOURCE_CANONICAL_PREFIX}{token}"


def _resource_text(contents: object) -> str:
    """Render only an MCP resource's body fields: each text, and a placeholder for each binary.

    Unknown remote fields (including a generic ``content``) are not a resource
    body contract and are never reflected. The dispatcher bounds the length of
    this text like any tool output (``bound_tool_output``).
    """
    if not isinstance(contents, list):
        return "(empty)"
    chunks: list[str] = []
    for item in contents:
        if not isinstance(item, dict):
            continue
        if "text" in item:
            chunks.append(str(item.get("text") or ""))
        elif "blob" in item:
            mime = bounded_meta_text(item.get("mimeType", "unknown"), 120)
            chunks.append(f"[Binary data: {mime or 'unknown'}]")
    return "\n".join(chunks) or "(empty)"


def _legacy_aliases(bindings: list[McpBinding]) -> dict[str, tuple[tuple[str, bool], ...]]:
    """Each binding's legacy name as a permission alias, marked shared when other bindings have it too.

    Keyed by canonical ID. Count over the whole catalogue, before permission
    filtering: whether a name is shared must not depend on which rules apply.
    """
    counts: dict[str, int] = {}
    for binding in bindings:
        counts[binding.legacy_name] = counts.get(binding.legacy_name, 0) + 1
    return {
        binding.canonical_id: ((binding.legacy_name, counts[binding.legacy_name] > 1),)
        for binding in bindings
    }


def _binding_rule_action(
    binding: McpBinding,
    ruleset: list | None,
    aliases: tuple[tuple[str, bool], ...],
) -> str:
    """Compile canonical and legacy whole-tool rules with last-match-wins.

    A unique legacy alias keeps its old meaning. For a colliding exact alias,
    deny applies to every candidate but allow/ask cannot pick an arbitrary
    winner. Wildcard rules retain their intentionally broad meaning. The
    dispatcher applies the same rule (``aliased_rules``) when it authorizes a
    call, so an ``ask`` that keeps a tool in this catalogue also asks then.
    """
    from agent.tools.permission import aliased_rules
    from core.wildcard import match as wildcard_match

    whole_tool = [rule for rule in ruleset or [] if getattr(rule, "pattern", None) == "*"]
    action = "ask"
    for rule in aliased_rules(whole_tool, binding.canonical_id, aliases):
        if wildcard_match(binding.canonical_id, rule.permission):
            action = rule.action
    return action


def _filter_permitted_bindings(
    bindings: list[McpBinding],
    ruleset: list | None,
    aliases: dict[str, tuple[tuple[str, bool], ...]],
) -> list[McpBinding]:
    return [
        binding
        for binding in bindings
        if _binding_rule_action(binding, ruleset, aliases[binding.canonical_id]) != "deny"
    ]


def _evidence_key(
    ctx: ToolContext,
    *,
    agent_id: str,
    sandbox_id: str,
    generation: str,
    binding: McpBinding,
) -> tuple[str, ...] | None:
    actual_sandbox_id = sandbox_identity(ctx.sandbox) if ctx.sandbox is not None else ""
    context_agent_id = str(getattr(ctx, "agent_id", "") or agent_id)
    # These are populated by the production loop. Missing scope is not a
    # wildcard: fail closed rather than creating replayable global evidence.
    if not all((ctx.user_id, ctx.session_id, ctx.run_id, context_agent_id, actual_sandbox_id)):
        return None
    if actual_sandbox_id != sandbox_id or context_agent_id != agent_id:
        return None
    return (
        ctx.user_id,
        ctx.project_id or "",
        ctx.session_id,
        ctx.run_id,
        context_agent_id,
        sandbox_id,
        generation,
        binding.canonical_id,
        binding.schema_digest,
    )


def _prune_evidence(now: float) -> None:
    expired = [key for key, deadline in _DISCOVERY_EVIDENCE.items() if deadline <= now]
    for key in expired:
        _DISCOVERY_EVIDENCE.pop(key, None)
    if len(_DISCOVERY_EVIDENCE) <= MCP_EVIDENCE_MAX_ENTRIES:
        return
    oldest = sorted(_DISCOVERY_EVIDENCE.items(), key=lambda item: item[1])
    for key, _deadline in oldest[:len(_DISCOVERY_EVIDENCE) - MCP_EVIDENCE_MAX_ENTRIES]:
        _DISCOVERY_EVIDENCE.pop(key, None)


def _record_evidence(
    ctx: ToolContext,
    *,
    agent_id: str,
    sandbox_id: str,
    generation: str,
    binding: McpBinding,
) -> None:
    now = time.monotonic()
    _prune_evidence(now)
    key = _evidence_key(
        ctx,
        agent_id=agent_id,
        sandbox_id=sandbox_id,
        generation=generation,
        binding=binding,
    )
    if key is not None:
        _DISCOVERY_EVIDENCE[key] = now + MCP_EVIDENCE_TTL_SECONDS
        _prune_evidence(now)


def _has_evidence(
    ctx: ToolContext,
    *,
    agent_id: str,
    sandbox_id: str,
    generation: str,
    binding: McpBinding,
) -> bool:
    now = time.monotonic()
    _prune_evidence(now)
    key = _evidence_key(
        ctx,
        agent_id=agent_id,
        sandbox_id=sandbox_id,
        generation=generation,
        binding=binding,
    )
    return key is not None and _DISCOVERY_EVIDENCE.get(key, 0.0) > now


def _bounded_utf8_text(value: object, max_bytes: int) -> tuple[str, bool]:
    """Return a UTF-8-safe prefix without encoding an unbounded input."""

    raw = str(value or "")
    prefix = raw[:max_bytes]
    encoded = prefix.encode("utf-8")
    if len(encoded) > max_bytes:
        prefix = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return prefix, len(prefix) < len(raw)


def _describe_failure(
    e: Exception,
    server_or_canonical: str,
    tool: str | None = None,
) -> str:
    """Explain a failed MCP call to the model in terms it can act on.

    Several of the exceptions this path sees stringify to nothing at all —
    httpx.ReadTimeout is the common one — so interpolating str(e) produced
    "Failed to call MCP tool:" and stopped. That tells the model no more than
    silence would, and it is exactly the case where the model most needs to
    know whether to retry, use a different tool, or give up.
    """
    import httpx

    if tool is None:
        subject = bounded_meta_text(
            server_or_canonical,
            MCP_FAILURE_IDENTITY_CHARS,
        ) or "unknown MCP capability"
    else:
        server_hint = bounded_meta_text(
            server_or_canonical,
            MCP_FAILURE_IDENTITY_CHARS // 2,
        )
        tool_hint = bounded_meta_text(
            tool,
            MCP_FAILURE_IDENTITY_CHARS // 2,
        )
        subject = f"{server_hint or '?'}/{tool_hint or '?'}"

    if isinstance(e, (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.PoolTimeout,
                      asyncio.TimeoutError)):
        message = (
            f"MCP tool {subject} timed out. The server did not answer in time.\n"
            f"This tool may be too slow for a single call — try a narrower request, "
            f"or a different tool that returns less."
        )
    elif isinstance(e, httpx.ConnectError):
        message = (
            f"Could not reach the MCP server for '{subject}'. It may be disconnected — "
            f"check the skill centre, or reconnect it and retry."
        )
    else:
        detail = bounded_meta_text(str(e).strip(), MCP_FAILURE_DETAIL_CHARS)
        # Fall back to the type when the message is empty, so the reader always
        # has a name to search for.
        message = f"MCP tool {subject} failed: {detail or type(e).__name__}"
    return _bounded_utf8_text(message, MCP_FAILURE_MAX_BYTES)[0]


def _mcp_failure_result(
    e: Exception,
    *,
    canonical_id: str,
    raw_server: str,
    raw_tool: str,
    title_prefix: str,
) -> ToolResult:
    """Build one bounded error result without reflecting raw MCP identities."""

    detail = str(e).strip()
    identity_was_oversized = (
        len(raw_server) > MCP_FAILURE_IDENTITY_CHARS
        or len(raw_tool) > MCP_FAILURE_IDENTITY_CHARS
    )
    detail_was_oversized = len(detail) > MCP_FAILURE_DETAIL_CHARS
    title, title_truncated = _bounded_utf8_text(
        f"{title_prefix}: {canonical_id}",
        MCP_FAILURE_IDENTITY_CHARS + 40,
    )
    output, output_truncated = _bounded_utf8_text(
        _describe_failure(e, canonical_id),
        MCP_FAILURE_MAX_BYTES,
    )
    return ToolResult(
        title=title,
        output=output,
        metadata={
            "truncated": bool(
                identity_was_oversized
                or detail_was_oversized
                or title_truncated
                or output_truncated
            ),
            "identity_redacted": True,
            "error": True,
        },
    )


def _mcp_result_title(canonical_id: str, *, is_error: bool) -> str:
    """Return a bounded display title without reflecting sandbox identity."""

    return f"{'Error: ' if is_error else ''}{canonical_id}"


def _render_mcp_result(result: dict, canonical_id: str) -> ToolResult:
    """The MCP result as the model reads it: its wire JSON, unchanged.

    The dispatcher bounds its length like any tool output and, with the
    overflow switch on, saves the whole text in the sandbox
    (``bound_tool_output``).
    """
    is_error = bool(result.get("isError"))
    return ToolResult(
        title=_mcp_result_title(canonical_id, is_error=is_error),
        output=json.dumps(result, ensure_ascii=False, default=str),
        metadata={"error": is_error},
    )


def _stops_run(error: Exception) -> bool:
    """Whether ``error`` stops the run rather than failing this MCP call (as in bash and read)."""
    from agent.driver import LeaseLostError
    from agent.extensions import stops_tool_call
    from question.question import QuestionSuspended
    from question.runtime import RunRevoked

    return isinstance(error, (LeaseLostError, QuestionSuspended, RunRevoked)) or stops_tool_call(error)


async def _call_mcp(
    ctx: ToolContext,
    binding: McpBinding,
    arguments: dict,
    *,
    title_prefix: str,
) -> ToolResult:
    """Send arguments the dispatcher validated and authorized, and render the result as text."""
    canonical_id = binding.canonical_id
    if not ctx.sandbox:
        return ToolResult(
            title=f"{title_prefix}: {canonical_id}",
            output="No sandbox available for MCP tool execution.",
            metadata={"error": True, "identity_redacted": True},
        )
    try:
        log.info(
            "Calling MCP tool %s argument_count=%s",
            canonical_id,
            len(arguments),
        )
        result = await ctx.sandbox.call_mcp_tool(binding.server, binding.name, arguments)
        log.info(
            "MCP tool %s returned is_error=%s",
            canonical_id,
            bool(result.get("isError")),
        )
        return _render_mcp_result(result, canonical_id)
    except Exception as e:
        # A revoked run or lost lease stops the run now, not at its next fence.
        if _stops_run(e):
            raise
        # Exception messages from remote clients can embed full URLs or
        # rejected argument values. The model receives a bounded actionable
        # error below; shared logs keep only the exception class.
        log.error(
            "MCP tool %s failed: %s",
            canonical_id,
            type(e).__name__,
        )
        return _mcp_failure_result(
            e,
            canonical_id=canonical_id,
            raw_server=binding.server,
            raw_tool=binding.name,
            title_prefix=title_prefix,
        )


def _direct_tool(binding: McpBinding, parameter_model: type[BaseModel]) -> ToolInfo:
    """One advertised MCP tool: its schema model (also its permission target) and the sandbox call."""

    async def call(arguments: BaseModel, ctx: ToolContext) -> ToolResult:
        return await _call_mcp(ctx, binding, arguments.model_dump(), title_prefix="MCP tool error")

    tool = define_tool(
        binding.provider_name,
        description=f"[MCP:{binding.server}] {binding.description}",
        parameters=parameter_model,
        execute=call,
        sandbox_required=True,
        source="mcp",
        plane="sandbox",
        canonical_id=binding.canonical_id,
        provider_name=binding.provider_name,
        pack=None,
        same_response_safe=False,
    )
    # Internal-only identity metadata used by catalogue/wire contract tests and
    # collision-safe merge code; it is never serialized to the provider.
    tool.execute._mcp_canonical_id = binding.canonical_id
    tool.execute._mcp_raw_identity = (binding.server, binding.name)
    return tool


# When MCP tools exceed this threshold, switch to the two meta-tool pattern
# (mcp_find_tool + mcp_call_tool) instead of registering each tool individually.
# This reduces token usage by ~95% (2 tools vs hundreds).
# Reference: https://docs.litellm.ai/docs/mcp_semantic_filter
#            https://dev.to/stacklok/cut-token-waste-from-your-ai-workflow-with-the-toolhive-mcp-optimizer-3oo6
MCP_META_TOOL_THRESHOLD = 40


def _create_direct_tools(
    bindings: list[McpBinding],
    schema_models: dict[str, type[BaseModel]] | None,
    aliases: dict[str, tuple[tuple[str, bool], ...]],
) -> dict[str, ToolInfo]:
    """Materialize permission-filtered bindings without editing their schemas."""
    tools: dict[str, ToolInfo] = {}
    for binding in bindings:
        try:
            param_model = (schema_models or {}).get(binding.canonical_id)
            if param_model is None:
                param_model = make_raw_schema_model(
                    binding.input_schema, binding.canonical_id, aliases[binding.canonical_id])
        except Exception as exc:
            log.warning(
                "Failed to create MCP schema %s error_type=%s",
                binding.canonical_id,
                type(exc).__name__,
            )
            continue

        tools[binding.provider_name] = _direct_tool(binding, param_model)
    return tools


def _direct_payload_requires_meta(tools: dict[str, ToolInfo]) -> tuple[bool, str]:
    """Apply the same serialized definition budgets used by provider payloads.

    A recursive or otherwise unsupported schema also takes the meta path: the
    MCP server remains the schema validator, while OpenBox avoids crashing the
    provider serializer or silently cutting the schema.
    """
    try:
        from agent.model.tool_payload import measure_tool_definitions

        metrics = measure_tool_definitions(tools, "responses")
    except Exception as exc:
        log.warning(
            "MCP direct schema measurement failed error_type=%s; using meta tools",
            type(exc).__name__,
        )
        return True, "schema_not_directly_serializable"

    if any(
        item.definition_chars > MCP_DIRECT_SINGLE_HARD_CHARS
        for item in metrics.items
    ):
        return True, "single_definition_hard_limit"
    if metrics.catalogue_wire_definition_chars > MCP_DIRECT_TOTAL_HARD_CHARS:
        return True, "catalogue_definition_hard_limit"
    return False, ""


def _create_meta_tools(
    bindings: list[McpBinding],
    sandbox_ref,
    *,
    agent_id: str,
    generation: str,
    aliases: dict[str, tuple[tuple[str, bool], ...]],
    search_index: tuple[McpMetaIndexEntry, ...] | None = None,
) -> dict[str, ToolInfo]:
    """Create two meta-tools (find + call) that replace hundreds of individual tools.

    Pattern from ToolHive MCP Optimizer / Speakeasy Dynamic Toolsets:
    - mcp_find_tool: Search tools by keyword, returns matching tool names + schemas
    - mcp_call_tool: Call an evidenced exact canonical ID with arguments
    """
    # The index is permission-filtered before construction and keyed solely by
    # the security identity. Raw provider names are never accepted as lookup
    # keys by the call tool.
    tool_index = {binding.canonical_id: binding for binding in bindings}
    if search_index is None:
        search_index = build_meta_search_index(bindings)
    sandbox_id = sandbox_identity(sandbox_ref)
    server_hints = sorted({
        entry.display_server for entry in search_index if entry.display_server
    })[:MCP_META_INDEX_SERVER_LIMIT]
    server_summary = ", ".join(
        json.dumps(server, ensure_ascii=False) for server in server_hints
    )

    # --- mcp_find_tool ---
    class FindToolParams(BaseModel):
        query: str = Field(
            max_length=500,
            description="Search keyword to find relevant MCP tools",
        )
        server: str = Field(
            default="",
            max_length=500,
            description=(
                "Optional exact server filter. Bounded server hints: "
                f"{server_summary or '(none)'}"
            ),
        )

    async def find_executor(args: FindToolParams, ctx: ToolContext) -> ToolResult:
        query = args.query.casefold().strip()
        server_filter = args.server

        max_calls = max(1, int(ctx._capability_max_search_calls))
        max_reveals = max(1, int(ctx._capability_max_reveals))
        max_result_chars = max(100, int(ctx._capability_max_result_chars))
        if ctx._capability_search_calls >= max_calls:
            return ToolResult(
                title="MCP search limit reached",
                output="This step already used the bounded capability-search limit.",
                metadata={"blocked": True},
            )
        ctx._capability_search_calls += 1
        remaining_ids = max_reveals - len(ctx._capability_revealed_ids)
        remaining_chars = max_result_chars - ctx._capability_result_chars
        if remaining_ids <= 0 or remaining_chars <= 0:
            return ToolResult(
                title="MCP reveal limit reached",
                output="The bounded capability-result budget for this step is exhausted.",
                metadata={"blocked": True},
            )

        # Split query into keywords for OR matching
        # "tiktok video search" → matches tools containing "tiktok" OR "video" OR "search"
        keywords = [k for k in query.split() if len(k) >= 2]

        # Special: empty/generic queries like "list tools", "all", "help" → show categories
        if not keywords or query in ("list tools", "list", "all", "help", "tools"):
            # Return category summary
            categories: dict[str, int] = {}
            for entry in search_index:
                if server_filter and entry.binding.server != server_filter:
                    continue
                categories[entry.category] = categories.get(entry.category, 0) + 1
            sorted_cats = sorted(categories.items(), key=lambda x: -x[1])
            lines = [
                f"  {json.dumps(cat, ensure_ascii=False)}: {count} tools"
                for cat, count in sorted_cats[:30]
            ]
            output = (
                f"{len(tool_index)} tools available across {len(categories)} categories.\n"
                f"Search with specific keywords like 'tiktok', 'youtube', 'download', 'search', etc.\n\n"
                f"Top categories:\n" + "\n".join(lines)
            )
            output = output[:remaining_chars]
            ctx._capability_result_chars += len(output)
            return ToolResult(title=f"{len(tool_index)} MCP tools available", output=output)

        matches = []
        for entry in search_index:
            if server_filter and entry.binding.server != server_filter:
                continue
            # Score: how many keywords match
            score = sum(1 for k in keywords if k in entry.searchable)
            if score > 0:
                matches.append((score, entry))

        # Stable ordering prevents a reconnect or provider order change from
        # changing which bounded subset receives discovery evidence.
        matches.sort(key=lambda item: (-item[0], item[1].binding.canonical_id))

        if not matches:
            return ToolResult(
                title="No tools found",
                output="No permitted MCP tools matched. Try narrower capability keywords.",
            )

        # Only entries actually returned receive evidence. Keeping this local
        # and bounded also removes the old secondary-LLM path, whose free-form
        # output could not be bound unambiguously to server/tool identities.
        selected: list[McpBinding] = []
        results: list[str] = []
        header = f"Found {len(matches)} tools. Use mcp_call_tool with an EXACT canonical_id returned below:\n"
        used_chars = len(header)
        for _score, entry in matches:
            binding = entry.binding
            block = (
                f"  canonical_id: \"{binding.canonical_id}\"\n"
                f"  server: {json.dumps(entry.display_server, ensure_ascii=False)}\n"
                f"  tool: {json.dumps(entry.display_name, ensure_ascii=False)}\n"
                f"  description: {json.dumps(entry.description_hint, ensure_ascii=False)}"
            )
            separator_chars = 5 if results else 0
            available_chars = remaining_chars - used_chars - separator_chars
            if len(block) > available_chars:
                continue

            if not entry.parameter_details:
                no_parameters = "\n  (no parameters)"
                if len(block) + len(no_parameters) <= available_chars:
                    block += no_parameters
            else:
                parameter_header = "\n  parameters:"
                if len(block) + len(parameter_header) <= available_chars:
                    block += parameter_header
                    rendered_parameters = 0
                    for pname, ptype, pdesc, required in entry.parameter_details:
                        req = " (required)" if required else ""
                        detail = (
                            f"\n    {json.dumps(pname, ensure_ascii=False)}: {ptype}{req}"
                            + (
                                f" - {json.dumps(pdesc, ensure_ascii=False)}"
                                if pdesc else ""
                            )
                        )
                        if len(block) + len(detail) > available_chars:
                            break
                        block += detail
                        rendered_parameters += 1
                    if rendered_parameters < len(entry.parameter_details):
                        omitted = "\n    ... bounded parameter hint truncated"
                        if len(block) + len(omitted) <= available_chars:
                            block += omitted

            selected.append(binding)
            results.append(block)
            used_chars += separator_chars + len(block)
            if len(selected) >= remaining_ids:
                break

        if not selected:
            output = "Matching MCP tools exceeded the remaining bounded result budget. Use a narrower query."
            output = output[:remaining_chars]
            ctx._capability_result_chars += len(output)
            return ToolResult(title="MCP result budget exhausted", output=output)

        for binding in selected:
            _record_evidence(
                ctx,
                agent_id=agent_id,
                sandbox_id=sandbox_id,
                generation=generation,
                binding=binding,
            )
        output = header + "\n---\n".join(results)
        ctx._capability_revealed_ids.update(
            binding.canonical_id for binding in selected
        )
        ctx._capability_result_chars += len(output)

        return ToolResult(title=f"Found {len(matches)} MCP tools", output=output)

    find_tool = define_tool(
        "mcp_find_tool",
        description=(
            f"Search {len(bindings)} available MCP tools by keyword. Returns canonical IDs, descriptions, and parameter schemas. "
            f"Bounded server hints: {server_summary or '(none)'}. Use this FIRST to find the right tool, then use mcp_call_tool to execute it."
        ),
        parameters=FindToolParams,
        execute=find_executor,
        sandbox_required=True,
        never_prune=True,
        source="mcp",
        plane="sandbox",
        canonical_id="mcp_find_tool",
        provider_name="mcp_find_tool",
        pack=None,
        same_response_safe=False,
    )

    # Compile a discovered tool's schema on first use, scoped to this catalogue generation.
    validators = {}

    def is_discovered(binding, ctx):
        return _has_evidence(ctx, agent_id=agent_id, sandbox_id=sandbox_id, generation=generation, binding=binding)

    def checked_meta_arguments(canonical_id, arguments):
        binding = tool_index.get(canonical_id)
        if binding is None:
            raise ValueError("MCP tool is unavailable")
        if canonical_id not in validators:
            validators[canonical_id] = input_validator(binding.input_schema)
        return checked_arguments(validators[canonical_id], arguments)

    class CallToolParams(DelegatedToolArguments):
        model_config = ConfigDict(hide_input_in_errors=True)

        canonical_id: str = Field(description="Exact canonical_id returned by mcp_find_tool")
        arguments: dict = Field(default_factory=dict, description="Tool arguments as JSON object")

        def permission_target(self):
            return self.canonical_id, self.arguments

        def permission_aliases(self):
            return aliases.get(self.canonical_id, ())

        @model_validator(mode="after")
        def validate_discovered_arguments(self):
            from agent.hooks import current_tool_context

            ctx = current_tool_context()
            if ctx is not None:
                binding = tool_index.get(self.canonical_id)
                if binding is None or not is_discovered(binding, ctx):
                    raise ValueError("Use mcp_find_tool first to discover this tool")
            self.arguments = checked_meta_arguments(self.canonical_id, self.arguments)
            return self

    async def call_executor(args: CallToolParams, ctx: ToolContext) -> ToolResult:
        binding = tool_index.get(args.canonical_id)
        if binding is None:
            return ToolResult(
                title="MCP tool unavailable",
                output="That exact MCP canonical_id is not available. Use mcp_find_tool again.",
                metadata={"blocked": True},
            )
        # Validation checked the evidence too; it may have expired since.
        if not is_discovered(binding, ctx):
            return ToolResult(
                title="MCP discovery required",
                output="This MCP tool is not authorized by current discovery evidence. Use mcp_find_tool first.",
                metadata={"blocked": True},
            )
        return await _call_mcp(ctx, binding, args.arguments, title_prefix="MCP call failed")

    call_tool = define_tool(
        "mcp_call_tool",
        description=(
            "Call an MCP tool by the exact canonical_id returned by mcp_find_tool. "
            "Pass arguments as a JSON object matching the discovered parameter schema."
        ),
        parameters=CallToolParams,
        execute=call_executor,
        sandbox_required=True,
        source="mcp",
        plane="sandbox",
        canonical_id="mcp_call_tool",
        provider_name="mcp_call_tool",
        pack=None,
        same_response_safe=False,
    )

    return {"mcp_find_tool": find_tool, "mcp_call_tool": call_tool}


async def create_mcp_tools(
    sandbox,
    ruleset: list | None = None,
    *,
    agent_id: str = "",
) -> dict[str, ToolInfo]:
    """Fetch MCP tools from the container and create ToolInfo wrappers.

    Two modes based on tool count:
    - <= MCP_META_TOOL_THRESHOLD: Register each tool individually (full schema)
    - > MCP_META_TOOL_THRESHOLD: Register 2 meta-tools (find + call) to avoid
      token explosion. This reduces token usage by ~95%.
    """
    tools: dict[str, ToolInfo] = {}
    try:
        mcp_tools = await sandbox.list_mcp_tools()
    except Exception as e:
        log.debug(
            "Failed to list MCP tools from container error_type=%s",
            type(e).__name__,
        )
        return tools

    if not isinstance(mcp_tools, list):
        log.warning("Rejected malformed MCP tool catalogue")
        return tools

    cache_key = mcp_normalization_cache_key(sandbox)
    try:
        artifacts = await get_normalization_artifacts(cache_key, mcp_tools)
    except Exception as exc:
        # A failed normalization is not a durable empty catalogue. Fail this
        # step closed and let the next step retry the same generation.
        log.warning(
            "Failed to normalize MCP catalogue error_type=%s",
            type(exc).__name__,
        )
        return tools

    if artifacts is None:
        # Legacy projections have no authoritative raw-schema generation and
        # therefore retain the safe uncached path.
        all_bindings = build_bindings(mcp_tools)
        cached_search_index = None
        cached_schema_models: dict[str, type[BaseModel]] = {}
    else:
        all_bindings = list(artifacts.bindings)
        cached_search_index = artifacts.search_index
        cached_schema_models = dict(artifacts.schema_models)

    # Permission conclusions are deliberately absent from the cache. Resolve
    # policy for every call, then select only permitted normalized artifacts.
    aliases = _legacy_aliases(all_bindings)
    bindings = _filter_permitted_bindings(all_bindings, ruleset, aliases)
    permitted_ids = {binding.canonical_id for binding in bindings}
    search_index = (
        tuple(
            entry
            for entry in cached_search_index
            if entry.binding.canonical_id in permitted_ids
        )
        if cached_search_index is not None
        else None
    )
    total = len(bindings)
    generation = catalogue_generation(bindings)

    # Large tool sets: use meta-tool pattern (2 tools instead of hundreds).
    # Count is not sufficient: one huge schema or a smaller catalogue whose
    # serialized definitions exceed the hard budget must remain discoverable
    # through the same meta path rather than be truncated or disappear.
    if total > MCP_META_TOOL_THRESHOLD:
        log.info(
            "MCP has %s permitted tools (>%s), using meta-tool pattern",
            total,
            MCP_META_TOOL_THRESHOLD,
        )
        return _create_meta_tools(
            bindings,
            sandbox,
            agent_id=agent_id,
            generation=generation,
            aliases=aliases,
            search_index=search_index,
        )

    # Small tool sets are direct only while their exact provider serialization
    # is within the same immutable schema budgets as built-ins.
    if cache_key is not None:
        cached_schema_models = get_cached_schema_models(cache_key, bindings, aliases)
    tools = _create_direct_tools(bindings, cached_schema_models, aliases)
    requires_meta, reason = _direct_payload_requires_meta(tools)
    if requires_meta:
        log.info(
            "MCP direct catalogue uses meta-tool pattern reason=%s permitted_count=%s",
            reason,
            total,
        )
        return _create_meta_tools(
            bindings,
            sandbox,
            agent_id=agent_id,
            generation=generation,
            aliases=aliases,
            search_index=search_index,
        )

    if tools:
        log.info(f"Loaded {len(tools)} MCP tools (direct mode)")

    return tools


def create_mcp_resource_tool() -> ToolInfo:
    """Create a generic tool for reading MCP resources."""

    class ReadResourceParams(BaseModel):
        server: str = Field(description="MCP server name that owns the resource")
        uri: str = Field(description="Resource URI to read")

    async def executor(args: ReadResourceParams, ctx: ToolContext) -> ToolResult:
        if not ctx.sandbox:
            return ToolResult(title="Error", output="No sandbox available", metadata={"error": True})
        try:
            result = await ctx.sandbox.read_mcp_resource(args.server, args.uri)
        except Exception as e:
            if _stops_run(e):
                raise
            log.error("MCP resource read failed error_type=%s", type(e).__name__)
            return ToolResult(
                title="Resource read error",
                output="The MCP resource could not be read safely.",
                metadata={"error": True},
            )
        contents = result.get("contents", []) if isinstance(result, dict) else []
        return ToolResult(
            title=f"Resource: {bounded_meta_text(args.uri, MCP_RESOURCE_TITLE_CHARS)}",
            output=_resource_text(contents),
        )

    return define_tool(
        "mcp_read_resource",
        description="Read a resource from a connected MCP server by URI. Use this to fetch context from MCP resources.",
        parameters=ReadResourceParams,
        execute=executor,
        sandbox_required=True,
        source="mcp",
        plane="sandbox",
        canonical_id="mcp_read_resource",
        provider_name="mcp_read_resource",
        pack=None,
        same_response_safe=False,
        # Resource bodies are not catalogue data: the exact raw server/URI pair is
        # authorized through a fixed-size, unambiguous subject before any body is read.
        permission_subjects=PermissionSubjects(
            targets=lambda args, workdir: [_canonical_resource_id(args.get("server"), args.get("uri"))]),
    )
