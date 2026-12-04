"""MCP discovery evidence, authorization and tool execution."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from core.log import create_logger
from tool.framework.tool import DelegatedToolArguments, ToolInfo, ToolResult, ToolContext, permission_arguments_key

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


def _bounded_resource_contents(contents: object) -> tuple[str, bool]:
    """Render only MCP resource body fields, within the shared output cap.

    This renderer creates the bounded model preview. Enabled trajectory
    recording retains the public body through its credential-redacted,
    authorized payload store, never an ungoverned host output file.
    """

    from tool.framework.truncation import MAX_BYTES, MAX_LINES

    notice = "\n\n... MCP resource output truncated at the safe context limit ..."
    notice_bytes = len(notice.encode("utf-8"))
    payload_byte_limit = max(0, MAX_BYTES - notice_bytes)
    payload_line_limit = max(1, MAX_LINES - notice.count("\n"))
    if not isinstance(contents, list):
        return "(empty)", False

    chunks: list[str] = []
    used_bytes = 0
    used_lines = 0
    truncated = False
    for item in contents:
        if not isinstance(item, dict):
            continue
        if "text" in item:
            raw = str(item.get("text") or "")
        elif "blob" in item:
            mime = bounded_meta_text(item.get("mimeType", "unknown"), 120)
            raw = f"[Binary data: {mime or 'unknown'}]"
        else:
            # Unknown remote fields (including a generic `content`) are not a
            # resource body contract and must not be reflected accidentally.
            continue

        separator = "\n" if chunks else ""
        remaining_bytes = payload_byte_limit - used_bytes
        remaining_lines = payload_line_limit - used_lines
        separator_bytes = len(separator.encode("utf-8"))
        if remaining_bytes <= separator_bytes or remaining_lines <= 0:
            truncated = True
            break
        content_byte_limit = remaining_bytes - separator_bytes

        # Slice before UTF-8 encoding or line splitting. At most MAX_BYTES
        # characters from any untrusted field are copied for this preview.
        char_prefix = raw[:content_byte_limit]
        encoded = char_prefix.encode("utf-8")
        if len(encoded) > content_byte_limit:
            char_prefix = encoded[:content_byte_limit].decode("utf-8", errors="ignore")
        line_prefix = "\n".join(char_prefix.split("\n")[:remaining_lines])
        candidate = separator + line_prefix
        candidate_bytes = len(candidate.encode("utf-8"))
        chunks.append(candidate)
        used_bytes += candidate_bytes
        used_lines += line_prefix.count("\n") + 1

        if len(line_prefix) < len(raw):
            truncated = True
            break

    rendered = "".join(chunks) or "(empty)"
    if truncated:
        rendered += notice
    # Keep this assertion beside the renderer: future notice edits must not
    # silently turn the documented hard limit into a soft target.
    assert len(rendered.encode("utf-8")) <= MAX_BYTES
    assert rendered.count("\n") + 1 <= MAX_LINES
    return rendered, truncated


def _binding_rule_action(
    binding: McpBinding,
    ruleset: list | None,
    legacy_name_count: int,
) -> str:
    """Compile canonical and legacy whole-tool rules with last-match-wins.

    A unique legacy alias keeps its old meaning. For a colliding exact alias,
    deny applies to every candidate but allow/ask cannot pick an arbitrary
    winner. Wildcard rules retain their intentionally broad meaning.
    """
    from core.wildcard import match as wildcard_match

    action = "ask"
    for rule in ruleset or []:
        if getattr(rule, "pattern", None) != "*":
            continue
        permission = str(getattr(rule, "permission", ""))
        rule_action = str(getattr(rule, "action", "ask"))
        if wildcard_match(binding.canonical_id, permission):
            action = rule_action
            continue
        if not wildcard_match(binding.legacy_name, permission):
            continue
        is_broad = "*" in permission
        if legacy_name_count > 1 and not is_broad and rule_action != "deny":
            continue
        action = rule_action
    return action


def _filter_permitted_bindings(
    bindings: list[McpBinding], ruleset: list | None
) -> list[McpBinding]:
    alias_counts: dict[str, int] = {}
    for binding in bindings:
        alias_counts[binding.legacy_name] = alias_counts.get(binding.legacy_name, 0) + 1
    return [
        binding
        for binding in bindings
        if _binding_rule_action(binding, ruleset, alias_counts[binding.legacy_name]) != "deny"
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


async def _authorize_underlying(
    ctx: ToolContext, canonical_id: str, arguments: dict
) -> ToolResult | None:
    # Reuse the call-local grant only for the exact canonical operation and wire arguments.
    arguments_key = permission_arguments_key(arguments)
    if (
        ctx._authorized_tool_id == canonical_id
        and ctx._authorized_tool_args_key == arguments_key
    ):
        return None
    authorize = ctx._authorize_tool
    if authorize is None:
        return ToolResult(
            title="Permission unavailable",
            output="MCP execution was blocked because its underlying permission could not be checked.",
            metadata={"blocked": True},
        )
    return await authorize(canonical_id, arguments)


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
        },
    )


def _mcp_result_title(canonical_id: str, *, is_error: bool) -> str:
    """Return a bounded display title without reflecting sandbox identity."""

    return f"{'Error: ' if is_error else ''}{canonical_id}"


async def _render_mcp_result(result: dict, canonical_id: str, ctx: ToolContext) -> ToolResult:
    """Keep the original wire JSON and put any model-readable copy in this call's file system."""
    from agent.recording import retain_full_output
    from core.identifier import ascending
    from tool.framework.truncation import MAX_BYTES, MAX_LINES, SANDBOX_WRITE_TIMEOUT_S, head_within, overflow_dir

    raw = json.dumps(result, ensure_ascii=False, default=str)
    retain_full_output(ctx, raw)
    is_error = bool(result.get("isError"))
    title = _mcp_result_title(canonical_id, is_error=is_error)
    if len(raw.encode("utf-8")) <= MAX_BYTES and raw.count("\n") < MAX_LINES:
        return ToolResult(title=title, output=raw, metadata={"error": is_error})

    hint = "Full output could not be saved in this execution space."
    directory = overflow_dir(ctx.session_id)
    if directory is not None:
        stem = f"{directory}/{ascending('tool')}"
        raw_path = f"{stem}.json"
        try:
            files = ctx.files
            await asyncio.wait_for(files.write_file(raw_path, raw), timeout=SANDBOX_WRITE_TIMEOUT_S)
            hint = f"Full output saved to: {raw_path}"
            # Deployed Action Servers clip each physical line of a read at 2,000
            # characters. The compact JSON is a single line, so also paginate a
            # lossless view without changing the file that JSON consumers open.
            if len(raw) > 2000:
                view_path = f"{stem}.txt"
                view = "\n".join(raw[i:i + 2000] for i in range(0, len(raw), 2000))
                await asyncio.wait_for(files.write_file(view_path, view), timeout=SANDBOX_WRITE_TIMEOUT_S)
                hint += (f"\nUse read with offset/limit on {view_path}. "
                         "Remove the line-number prefixes and join the lines without separators to recover the original JSON.")
        except Exception as exc:
            log.warning("MCP output write failed: %s", type(exc).__name__)
    note = "\n\n" + hint
    preview = head_within(raw, MAX_LINES - note.count("\n"), MAX_BYTES - len(note.encode("utf-8")))
    return ToolResult(title=title, output=preview + note, metadata={"truncated": True, "error": is_error})


def _make_mcp_executor(server_name: str, tool_name: str, canonical_id: str, parameter_model: type[BaseModel]):
    """Authorize and dispatch the exact arguments accepted by the advertised tool."""

    async def executor(args, ctx: ToolContext) -> ToolResult:
        if not ctx.sandbox:
            return ToolResult(
                title=f"MCP tool error: {canonical_id}",
                output="No sandbox available for MCP tool execution.",
                metadata={"identity_redacted": True},
            )
        try:
            try:
                if isinstance(args, parameter_model):
                    arguments = args.model_dump()
                else:
                    raw = args.model_dump() if isinstance(args, BaseModel) else args
                    arguments = parameter_model.model_validate(raw).model_dump()
            except ValidationError as exc:
                return ToolResult(title="Invalid MCP arguments", output=str(exc),
                                  metadata={"error": True, "error_code": "invalid_arguments"})

            blocked = await _authorize_underlying(ctx, canonical_id, arguments)
            if blocked is not None:
                return blocked

            log.info(
                "Calling MCP tool %s argument_count=%s",
                canonical_id,
                len(arguments),
            )
            result = await ctx.sandbox.call_mcp_tool(
                server_name, tool_name, arguments,
            )
            log.info(
                "MCP tool %s returned is_error=%s",
                canonical_id,
                bool(result.get("isError")),
            )

            return await _render_mcp_result(result, canonical_id, ctx)
        except Exception as e:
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
                raw_server=server_name,
                raw_tool=tool_name,
                title_prefix="MCP tool error",
            )

    # Internal-only identity metadata used by catalogue/wire contract tests and
    # collision-safe merge code; it is never serialized to the provider.
    executor._mcp_canonical_id = canonical_id
    executor._mcp_raw_identity = (server_name, tool_name)
    return executor


# When MCP tools exceed this threshold, switch to the two meta-tool pattern
# (mcp_find_tool + mcp_call_tool) instead of registering each tool individually.
# This reduces token usage by ~95% (2 tools vs hundreds).
# Reference: https://docs.litellm.ai/docs/mcp_semantic_filter
#            https://dev.to/stacklok/cut-token-waste-from-your-ai-workflow-with-the-toolhive-mcp-optimizer-3oo6
MCP_META_TOOL_THRESHOLD = 40


def _create_direct_tools(
    bindings: list[McpBinding],
    schema_models: dict[str, type[BaseModel]] | None = None,
) -> dict[str, ToolInfo]:
    """Materialize permission-filtered bindings without editing their schemas."""
    tools: dict[str, ToolInfo] = {}
    for binding in bindings:
        try:
            param_model = (schema_models or {}).get(binding.canonical_id)
            if param_model is None:
                param_model = make_raw_schema_model(binding.input_schema, binding.canonical_id)
        except Exception as exc:
            log.warning(
                "Failed to create MCP schema %s error_type=%s",
                binding.canonical_id,
                type(exc).__name__,
            )
            continue

        executor = _make_mcp_executor(binding.server, binding.name, binding.canonical_id, param_model)
        tools[binding.provider_name] = ToolInfo(
            id=binding.provider_name,
            description=f"[MCP:{binding.server}] {binding.description}",
            parameters=param_model,
            execute=executor,
            sandbox_required=True,
            source="mcp",
            plane="sandbox",
            canonical_id=binding.canonical_id,
            provider_name=binding.provider_name,
            pack=None,
            same_response_safe=False,
        )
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

    async def find_executor(args, ctx: ToolContext) -> ToolResult:
        params = args.model_dump() if hasattr(args, "model_dump") else dict(args)
        query = params.get("query", "").casefold().strip()
        server_filter = params.get("server", "")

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

    find_tool = ToolInfo(
        id="mcp_find_tool",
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

    async def call_executor(args, ctx: ToolContext) -> ToolResult:
        if not ctx.sandbox:
            return ToolResult(title="Error", output="No sandbox available")
        params = args.model_dump() if hasattr(args, "model_dump") else dict(args)
        canonical_id = params.get("canonical_id", "")
        arguments = params.get("arguments", {})

        binding = tool_index.get(canonical_id)
        if binding is None:
            return ToolResult(
                title="MCP tool unavailable",
                output="That exact MCP canonical_id is not available. Use mcp_find_tool again.",
                metadata={"blocked": True},
            )
        if not is_discovered(binding, ctx):
            return ToolResult(
                title="MCP discovery required",
                output="This MCP tool is not authorized by current discovery evidence. Use mcp_find_tool first.",
                metadata={"blocked": True},
            )

        try:
            if not isinstance(args, CallToolParams):
                from tool.framework.argument_repair import validate
                arguments = validate(CallToolParams, params, tool_id="mcp_call_tool").arguments
        except ValueError as exc:
            return ToolResult(title="Invalid MCP arguments", output=str(exc),
                              metadata={"error": True, "error_code": "invalid_arguments"})
        blocked = await _authorize_underlying(ctx, binding.canonical_id, arguments)
        if blocked is not None:
            return blocked

        try:
            log.info(
                "Calling MCP tool %s argument_count=%s",
                binding.canonical_id,
                len(arguments),
            )
            result = await ctx.sandbox.call_mcp_tool(
                binding.server, binding.name, arguments
            )
            return await _render_mcp_result(result, binding.canonical_id, ctx)
        except Exception as e:
            log.error(
                "MCP tool %s failed: %s",
                binding.canonical_id,
                type(e).__name__,
            )
            return _mcp_failure_result(
                e,
                canonical_id=binding.canonical_id,
                raw_server=binding.server,
                raw_tool=binding.name,
                title_prefix="MCP call failed",
            )

    call_tool = ToolInfo(
        id="mcp_call_tool",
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
    bindings = _filter_permitted_bindings(all_bindings, ruleset)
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
            search_index=search_index,
        )

    # Small tool sets are direct only while their exact provider serialization
    # is within the same immutable schema budgets as built-ins.
    if cache_key is not None:
        cached_schema_models = get_cached_schema_models(cache_key, bindings)
    tools = _create_direct_tools(bindings, cached_schema_models)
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

    async def executor(args, ctx: ToolContext) -> ToolResult:
        if not ctx.sandbox:
            return ToolResult(title="Error", output="No sandbox available")
        try:
            params = ReadResourceParams.model_validate(
                args.model_dump() if hasattr(args, "model_dump") else args
            ).model_dump()
            result = await ctx.sandbox.read_mcp_resource(params["server"], params["uri"])
            contents = result.get("contents", []) if isinstance(result, dict) else []
            from agent.recording import enabled, retain_full_output
            if enabled(getattr(ctx, "user_id", None)) and isinstance(contents, list):
                retain_full_output(ctx, json.dumps([
                    {key: value for key, value in item.items() if key in {"text", "blob", "mimeType", "uri"}}
                    for item in contents if isinstance(item, dict) and ("text" in item or "blob" in item)
                ], ensure_ascii=False, default=str))
            output, truncated = _bounded_resource_contents(contents)
            return ToolResult(
                title=f"Resource: {bounded_meta_text(params['uri'], MCP_RESOURCE_TITLE_CHARS)}",
                output=output,
                metadata={"truncated": truncated},
            )
        except Exception as e:
            log.error("MCP resource read failed error_type=%s", type(e).__name__)
            return ToolResult(
                title="Resource read error",
                output="The MCP resource could not be read safely.",
                metadata={"error": True},
            )

    return ToolInfo(
        id="mcp_read_resource",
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
    )
