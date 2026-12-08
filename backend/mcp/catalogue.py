"""Permission-independent MCP catalogue identities, schema models and generation cache."""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import itertools
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, ClassVar

from jsonschema.validators import validator_for
from pydantic import BaseModel, ConfigDict, model_validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from core.log import create_logger
from tool.framework.tool import DelegatedToolArguments

log = create_logger("tool.mcp")

MAX_TOOL_NAME_LEN = 64
MCP_CANONICAL_PREFIX = "mcp:v2:"
MCP_CANONICAL_DIGEST_LEN = 52
MCP_META_INDEX_NAME_CHARS = 120
MCP_META_INDEX_HINT_CHARS = 200
MCP_META_INDEX_PARAMETER_LIMIT = 24
MCP_META_INDEX_PARAMETER_NAME_CHARS = 80
MCP_META_INDEX_PARAMETER_DESCRIPTION_CHARS = 80
MCP_META_INDEX_SERVER_CHARS = 80
MCP_NORMALIZATION_CACHE_TTL_SECONDS = 60.0
MCP_NORMALIZATION_CACHE_MAX_ENTRIES = 64
MCP_NORMALIZATION_DIALECT = "provider-neutral-v1"

_MCP_META_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MCP_META_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class McpBinding:
    """One unambiguous catalogue entry.

    ``canonical_id`` is the security identity. ``provider_name`` is only the
    bounded name placed on the model wire. Raw MCP identities never become
    permission subjects, but remain losslessly available inside this closure
    so the executor can address the sandbox server.
    """

    canonical_id: str
    provider_name: str
    legacy_name: str
    server: str
    name: str
    description: str
    input_schema: dict
    schema_digest: str


@dataclass(frozen=True)
class McpMetaIndexEntry:
    """Bounded search-only projection retaining the complete execution binding."""

    binding: McpBinding
    searchable: str
    display_server: str
    display_name: str
    description_hint: str
    category: str
    parameter_details: tuple[tuple[str, str, str, bool], ...]


@dataclass(frozen=True)
class _McpNormalizationArtifacts:
    """Permission-independent, immutable work for one catalogue generation."""

    bindings: tuple[McpBinding, ...]
    search_index: tuple[McpMetaIndexEntry, ...]
    schema_models: tuple[tuple[str, type[BaseModel]], ...]


@dataclass(frozen=True)
class _McpNormalizationCacheEntry:
    artifacts: _McpNormalizationArtifacts
    expires_at: float


_MCP_NORMALIZATION_CACHE: OrderedDict[str, _McpNormalizationCacheEntry] = (
    OrderedDict()
)
_MCP_NORMALIZATION_INFLIGHT: dict[tuple[int, str], asyncio.Task] = {}
_MCP_NORMALIZATION_LOCK = threading.Lock()


def _mcp_normalization_now() -> float:
    return time.monotonic()


def bounded_meta_text(value: object, limit: int) -> str:
    """Normalize only a bounded prefix of an untrusted catalogue string."""

    if limit <= 0:
        return ""
    # Slice before regex work so a multi-megabyte remote description cannot
    # make every repeated search linear in its complete size.
    prefix = str(value or "")[: limit * 2]
    return _MCP_META_SPACE.sub(
        " ", _MCP_META_CONTROL.sub("", prefix)
    ).strip()[:limit]


def _meta_parameter_details(input_schema: dict) -> tuple[tuple[str, str, str, bool], ...]:
    """Read only a fixed prefix of parameter metadata for search display."""

    properties = input_schema.get("properties", {})
    if not isinstance(properties, dict):
        return ()
    raw_required = input_schema.get("required", [])
    required_prefix = {
        str(value)
        for value in itertools.islice(
            raw_required if isinstance(raw_required, list) else (),
            MCP_META_INDEX_PARAMETER_LIMIT,
        )
    }
    details = []
    for raw_name, raw_definition in itertools.islice(
        properties.items(), MCP_META_INDEX_PARAMETER_LIMIT
    ):
        name = bounded_meta_text(
            raw_name, MCP_META_INDEX_PARAMETER_NAME_CHARS
        )
        if not name:
            continue
        definition = raw_definition if isinstance(raw_definition, dict) else {}
        raw_type = definition.get("type")
        parameter_type = (
            bounded_meta_text(raw_type, 24)
            if isinstance(raw_type, str)
            else "?"
        )
        description = bounded_meta_text(
            definition.get("description", ""),
            MCP_META_INDEX_PARAMETER_DESCRIPTION_CHARS,
        )
        details.append(
            (name, parameter_type or "?", description, str(raw_name) in required_prefix)
        )
    return tuple(details)


def build_meta_search_index(
    bindings: list[McpBinding],
) -> tuple[McpMetaIndexEntry, ...]:
    """Build a bounded immutable index once; searches never revisit raw schemas."""

    entries = []
    for binding in bindings:
        display_server = bounded_meta_text(
            binding.server, MCP_META_INDEX_SERVER_CHARS
        )
        display_name = bounded_meta_text(
            binding.name, MCP_META_INDEX_NAME_CHARS
        )
        description_hint = bounded_meta_text(
            binding.description, MCP_META_INDEX_HINT_CHARS
        )
        searchable = " ".join(
            value for value in (display_server, display_name, description_hint) if value
        ).casefold()
        category = (display_name.split("_", 1)[0] if display_name else "other") or "other"
        entries.append(McpMetaIndexEntry(
            binding=binding,
            searchable=searchable,
            display_server=display_server,
            display_name=display_name,
            description_hint=description_hint,
            category=category,
            parameter_details=_meta_parameter_details(binding.input_schema),
        ))
    return tuple(sorted(entries, key=lambda entry: entry.binding.canonical_id))


def length_prefixed(parts: tuple[str, ...]) -> bytes:
    encoded = bytearray()
    for part in parts:
        value = part.encode("utf-8")
        encoded.extend(len(value).to_bytes(8, "big"))
        encoded.extend(value)
    return bytes(encoded)


def _canonical_tool_id(server: str, name: str) -> str:
    """Return the bounded v2 security identity for an MCP raw tuple."""
    digest = hashlib.sha256(length_prefixed((server, name))).digest()
    token = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    assert len(token) == MCP_CANONICAL_DIGEST_LEN
    return f"{MCP_CANONICAL_PREFIX}{token}"


def _schema_digest(description: str, input_schema: dict) -> str:
    payload = json.dumps(
        {"description": description, "input_schema": input_schema},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def catalogue_generation(bindings: list[McpBinding]) -> str:
    payload = length_prefixed(tuple(
        f"{binding.canonical_id}:{binding.schema_digest}"
        for binding in sorted(bindings, key=lambda item: item.canonical_id)
    ))
    return hashlib.sha256(payload).hexdigest()


def sandbox_identity(sandbox: Any) -> str:
    """Hash the real sandbox instance behind a catalogue snapshot wrapper.

    Tool definitions are built from ``_CatalogueSnapshotSandbox`` while their
    executors receive the underlying ``SandboxClient`` in ``ToolContext``.  The
    wrapper must therefore be transparent to discovery-evidence binding.  The
    live object identity also keeps two clients isolated even when a test or a
    deployment gives them the same externally visible locator.
    """
    source = getattr(sandbox, "_sandbox", sandbox)
    if source is None:
        source = sandbox
    instance = (
        f"{type(source).__module__}.{type(source).__qualname__}:{id(source)}"
    )
    for attr in ("sandbox_id", "base_url"):
        value = getattr(source, attr, None)
        if value not in (None, ""):
            raw = f"{instance}:{attr}:{value}"
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()
    # Test doubles and older clients have no stable locator. Object identity is
    # still fail-closed: evidence cannot cross to a different sandbox object.
    return hashlib.sha256(instance.encode("utf-8")).hexdigest()


def build_bindings(mcp_tools: list[dict]) -> list[McpBinding]:
    """Normalize a raw catalogue and resolve every identity before exposure."""
    candidates: dict[str, McpBinding] = {}
    ambiguous: set[str] = set()

    for raw_tool in mcp_tools:
        if not isinstance(raw_tool, dict):
            continue
        server = str(raw_tool.get("server", "unknown"))
        name = str(raw_tool.get("name", "unknown"))
        description = str(raw_tool.get("description", "") or "")
        input_schema = raw_tool.get("input_schema", {})
        if not isinstance(input_schema, dict):
            input_schema = {}

        canonical_id = _canonical_tool_id(server, name)
        candidate = McpBinding(
            canonical_id=canonical_id,
            provider_name="",
            legacy_name=_sanitize_tool_name(server, name),
            server=server,
            name=name,
            description=description,
            input_schema=input_schema,
            schema_digest=_schema_digest(description, input_schema),
        )
        previous = candidates.get(canonical_id)
        if previous is not None:
            if (
                previous.server != candidate.server
                or previous.name != candidate.name
                or previous.schema_digest != candidate.schema_digest
            ):
                ambiguous.add(canonical_id)
                log.error("Rejected ambiguous MCP canonical identity %s", canonical_id)
            # Byte-for-byte duplicate catalogue rows collapse to one binding.
            continue
        candidates[canonical_id] = candidate

    for canonical_id in ambiguous:
        candidates.pop(canonical_id, None)

    alias_groups: dict[str, list[McpBinding]] = {}
    for candidate in candidates.values():
        alias_groups.setdefault(candidate.legacy_name, []).append(candidate)

    resolved: list[McpBinding] = []
    used_provider_names: dict[str, str] = {}
    for legacy_name in sorted(alias_groups):
        group = sorted(alias_groups[legacy_name], key=lambda item: item.canonical_id)
        for candidate in group:
            if len(group) == 1:
                provider_name = legacy_name
            else:
                # Keep the old prefix for diagnostics and use the complete
                # canonical digest as suffix. Complete digest uniqueness was
                # already checked above, so this cannot silently collide.
                digest = candidate.canonical_id.removeprefix(MCP_CANONICAL_PREFIX)
                prefix_len = MAX_TOOL_NAME_LEN - len(digest) - 1
                provider_name = f"{legacy_name[:prefix_len]}_{digest}"

            previous_id = used_provider_names.get(provider_name)
            if previous_id is not None and previous_id != candidate.canonical_id:
                log.error("Rejected MCP provider-name collision")
                continue
            used_provider_names[provider_name] = candidate.canonical_id
            resolved.append(McpBinding(
                canonical_id=candidate.canonical_id,
                provider_name=provider_name,
                legacy_name=candidate.legacy_name,
                server=candidate.server,
                name=candidate.name,
                description=candidate.description,
                input_schema=candidate.input_schema,
                schema_digest=candidate.schema_digest,
            ))

    return sorted(resolved, key=lambda item: item.canonical_id)


def _sanitize_tool_name(server: str, name: str) -> str:
    """Build a sanitized tool ID: only [a-zA-Z0-9_-], max 64 chars.

    Matches opencode's sanitization: replace non-alphanumeric with '_'.
    """
    safe_server = re.sub(r"[^a-zA-Z0-9_-]", "_", server)
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    tool_id = f"mcp_{safe_server}_{safe_name}"
    if len(tool_id) > MAX_TOOL_NAME_LEN:
        tool_id = tool_id[:MAX_TOOL_NAME_LEN]
    return tool_id


def _sanitize_schema(schema: Any) -> Any:
    """Recursively fix JSON Schema issues that OpenAI/Gemini reject.

    Fixes applied (matching opencode's sanitizeGemini):
    - array type missing 'items' → add { "type": "string" }
    - items is empty object without type → set type to "string"
    - required array references non-existent properties → filter
    """
    if schema is None or not isinstance(schema, dict):
        return schema

    result = {}
    for key, value in schema.items():
        if isinstance(value, dict):
            result[key] = _sanitize_schema(value)
        elif isinstance(value, list):
            result[key] = [_sanitize_schema(v) if isinstance(v, dict) else v for v in value]
        else:
            result[key] = value

    # Fix: array without items
    if result.get("type") == "array":
        if "items" not in result or result["items"] is None:
            result["items"] = {"type": "string"}
        elif result["items"] == {}:
            result["items"]["type"] = "string"

    # Fix: required references non-existent properties
    if result.get("type") == "object" and "properties" in result and isinstance(result.get("required"), list):
        result["required"] = [f for f in result["required"] if f in result["properties"]]

    return result


#: Keywords whose values are maps of names to subschemas, single subschemas, or lists of them.
_SCHEMA_MAPS = frozenset({"properties", "$defs", "definitions", "dependentSchemas"})
_SCHEMA_VALUES = frozenset({"items", "additionalItems", "additionalProperties", "unevaluatedItems",
                            "unevaluatedProperties", "contains", "propertyNames", "not", "if", "then", "else"})
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems", "items"})


def _without_server_regexes(schema):
    """``schema`` without the regular expressions an MCP server declared.

    ``pattern`` and ``patternProperties`` run on Python's backtracking engine,
    synchronously on the event loop: a server declaring ``^(a+)+$`` could stall
    every session in this process with one short argument. The server checks
    its own arguments; this local check only rejects early, so it drops those
    keywords. Names that ``patternProperties`` admitted would now fall through to
    ``additionalProperties``, so that keyword goes too where both were present:
    the local check may become looser, never stricter.
    """
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in ("pattern", "patternProperties"):
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            result[key] = {name: _without_server_regexes(sub) for name, sub in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            result[key] = [_without_server_regexes(sub) for sub in value]
        elif key in _SCHEMA_VALUES:
            result[key] = _without_server_regexes(value)
        elif key == "dependencies" and isinstance(value, dict):
            result[key] = {name: _without_server_regexes(sub) for name, sub in value.items()}
        else:
            result[key] = value
    if "patternProperties" in schema:
        result.pop("additionalProperties", None)
        result.pop("unevaluatedProperties", None)
    return result


def input_validator(schema):
    # Resolve local references against the supplied schema, without fetching external documents.
    return validator_for(schema)(_without_server_regexes(schema), registry=Registry())


def checked_arguments(validator, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("MCP arguments must be an object")
    try:
        required = validator.schema.get("required", ())
        wire = {key: value for key, value in arguments.items() if value is not None or key in required}
        error = next(validator.iter_errors(wire), None)
        if error is None:
            return wire
        # Composition and local references can also make a nullable field required.
        if len(wire) != len(arguments) and validator.is_valid(arguments):
            return arguments
    except Unresolvable as exc:
        raise ValueError("MCP input schema contains an unresolved reference") from exc
    except Exception as exc:
        # A malformed server contract can raise inside its keyword implementation.
        raise ValueError("MCP tool declares an invalid input schema") from exc
    raise ValueError(f"MCP arguments do not satisfy the declared {error.validator} constraint")


def make_raw_schema_model(
    input_schema: dict,
    canonical_id: str,
    aliases: tuple[tuple[str, bool], ...] = (),
) -> type[BaseModel]:
    """Expose the provider-facing schema and check wire arguments against the MCP contract.

    ``aliases`` are the other names a permission rule may give this tool: its
    legacy name, marked when other tools share it.
    """
    validator = input_validator(input_schema)
    # Ensure it's a proper object schema and sanitize
    schema = dict(input_schema)
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    schema = _sanitize_schema(schema)

    class McpRawSchemaModel(DelegatedToolArguments):
        model_config = ConfigDict(extra="allow", hide_input_in_errors=True)
        _raw_schema: ClassVar[dict] = schema

        def permission_target(self):
            return canonical_id, self.model_dump()

        def permission_aliases(self):
            return aliases

        @model_validator(mode="before")
        @classmethod
        def check_arguments(cls, value):
            return checked_arguments(validator, value)

        @classmethod
        def model_json_schema(cls, **_kwargs: Any) -> dict:
            """Return an isolated copy of the cached normalized schema."""
            return copy.deepcopy(cls._raw_schema)

    return McpRawSchemaModel


def mcp_normalization_cache_key(sandbox: Any) -> str | None:
    """Key immutable raw catalogue bytes without retaining scope secrets.

    The action-server ``mcp_generation`` is a digest of the complete connected
    server/tool/schema projection.  A legacy client has no such authority and
    therefore stays uncached rather than risking a stale schema binding.
    """

    snapshot = getattr(sandbox, "_snapshot", None)
    if not isinstance(snapshot, dict):
        return None
    generation = snapshot.get("mcp_generation")
    if not isinstance(generation, str) or not generation:
        return None

    source = getattr(sandbox, "_sandbox", sandbox)

    def digest(value: object) -> str:
        return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()

    # Object identity is deliberate: manager-owned clients are tenant scoped,
    # and two live clients must never share cached raw closures merely because
    # they point at the same URL. Explicit dimensions strengthen test doubles
    # and future clients that expose richer account/project metadata.
    scope = (
        f"{type(source).__module__}.{type(source).__qualname__}",
        str(id(source)),
        digest(getattr(source, "user_id", "")),
        digest(getattr(source, "account_id", "")),
        digest(getattr(source, "project_id", "")),
        digest(getattr(source, "sandbox_id", "")),
        digest(getattr(source, "base_url", "")),
        digest(getattr(source, "region", "")),
        digest(getattr(source, "api_key", "")),
        digest(snapshot.get("boot_id", "")),
        digest(snapshot.get("generation", "")),
        digest(generation),
        MCP_NORMALIZATION_DIALECT,
    )
    return hashlib.sha256(length_prefixed(scope)).hexdigest()


def _clear_mcp_normalization_cache() -> None:
    """Test/support hook; production eviction is TTL + bounded LRU."""

    with _MCP_NORMALIZATION_LOCK:
        _MCP_NORMALIZATION_CACHE.clear()
        _MCP_NORMALIZATION_INFLIGHT.clear()


def _build_normalization_artifacts(
    mcp_tools: list[dict],
) -> _McpNormalizationArtifacts:
    """Normalize one detached raw generation exactly once."""

    # The projection is already a copy-on-read value, but detach once more at
    # the cache ownership boundary so a legacy/fake caller cannot mutate a
    # cached binding after construction.
    bindings = tuple(build_bindings(copy.deepcopy(mcp_tools)))
    search_index = build_meta_search_index(list(bindings))
    return _McpNormalizationArtifacts(
        bindings=bindings,
        search_index=search_index,
        # Schema models are populated only after current-call permission
        # filtering decides a binding may be materialized directly.
        schema_models=(),
    )


async def _build_and_cache_normalization(
    cache_key: str,
    inflight_key: tuple[int, str],
    mcp_tools: list[dict],
) -> _McpNormalizationArtifacts:
    """Singleflight worker; exceptions leave neither cache nor negative entry."""

    try:
        artifacts = _build_normalization_artifacts(mcp_tools)
        entry = _McpNormalizationCacheEntry(
            artifacts=artifacts,
            expires_at=_mcp_normalization_now() + MCP_NORMALIZATION_CACHE_TTL_SECONDS,
        )
        with _MCP_NORMALIZATION_LOCK:
            _MCP_NORMALIZATION_CACHE[cache_key] = entry
            _MCP_NORMALIZATION_CACHE.move_to_end(cache_key)
            while len(_MCP_NORMALIZATION_CACHE) > MCP_NORMALIZATION_CACHE_MAX_ENTRIES:
                _MCP_NORMALIZATION_CACHE.popitem(last=False)
        return artifacts
    finally:
        with _MCP_NORMALIZATION_LOCK:
            current = _MCP_NORMALIZATION_INFLIGHT.get(inflight_key)
            if current is asyncio.current_task():
                _MCP_NORMALIZATION_INFLIGHT.pop(inflight_key, None)


async def get_normalization_artifacts(
    cache_key: str | None,
    mcp_tools: list[dict],
) -> _McpNormalizationArtifacts | None:
    """Read a generation-scoped cache, or return None for legacy catalogues."""

    if cache_key is None:
        return None

    now = _mcp_normalization_now()
    loop = asyncio.get_running_loop()
    inflight_key = (id(loop), cache_key)
    with _MCP_NORMALIZATION_LOCK:
        expired = [
            key
            for key, value in _MCP_NORMALIZATION_CACHE.items()
            if value.expires_at <= now
        ]
        for key in expired:
            _MCP_NORMALIZATION_CACHE.pop(key, None)
        cached = _MCP_NORMALIZATION_CACHE.get(cache_key)
        if cached is not None:
            _MCP_NORMALIZATION_CACHE.move_to_end(cache_key)
            return cached.artifacts
        task = _MCP_NORMALIZATION_INFLIGHT.get(inflight_key)
        if task is None:
            task = loop.create_task(
                _build_and_cache_normalization(
                    cache_key,
                    inflight_key,
                    mcp_tools,
                )
            )
            _MCP_NORMALIZATION_INFLIGHT[inflight_key] = task
    return await asyncio.shield(task)


def get_cached_schema_models(
    cache_key: str,
    bindings: list[McpBinding],
    aliases: dict[str, tuple[tuple[str, bool], ...]],
) -> dict[str, type[BaseModel]]:
    """Normalize only permitted direct schemas and cache successful models.

    ``aliases`` (by canonical ID) depend only on the whole catalogue, which a
    cache key fixes, so a cached model keeps the right ones.
    """

    with _MCP_NORMALIZATION_LOCK:
        entry = _MCP_NORMALIZATION_CACHE.get(cache_key)
        existing = dict(entry.artifacts.schema_models) if entry is not None else {}

    built: dict[str, type[BaseModel]] = {}
    for binding in bindings:
        if binding.canonical_id in existing:
            continue
        try:
            built[binding.canonical_id] = make_raw_schema_model(
                binding.input_schema, binding.canonical_id, aliases[binding.canonical_id])
        except Exception as exc:
            # Never negative-cache malformed or transient normalization
            # failures; a later call may recover, while this call fails the
            # direct definition closed or falls back to meta.
            log.warning(
                "Failed to normalize MCP schema %s error_type=%s",
                binding.canonical_id,
                type(exc).__name__,
            )

    if built:
        with _MCP_NORMALIZATION_LOCK:
            current = _MCP_NORMALIZATION_CACHE.get(cache_key)
            if current is not None:
                merged = dict(current.artifacts.schema_models)
                merged.update(built)
                updated = _McpNormalizationArtifacts(
                    bindings=current.artifacts.bindings,
                    search_index=current.artifacts.search_index,
                    schema_models=tuple(sorted(merged.items())),
                )
                _MCP_NORMALIZATION_CACHE[cache_key] = _McpNormalizationCacheEntry(
                    artifacts=updated,
                    expires_at=current.expires_at,
                )
                _MCP_NORMALIZATION_CACHE.move_to_end(cache_key)
                existing = merged
            else:
                existing.update(built)
    return {
        binding.canonical_id: existing[binding.canonical_id]
        for binding in bindings
        if binding.canonical_id in existing
    }
