"""Model calls: the facade over the model adapters.

``stream_llm`` is the entry point, and ``complete`` reads one reply of it
whole. It holds what is not a provider's business: the run checks before a
request, metering (the registered model meter, ``agent.extensions.ModelMeter``,
admits the call and the facade settles it exactly once) and its capture.
``_stream_litellm_direct`` and ``_stream_responses_api`` resolve one request
(credentials, the model's profile, reasoning parameters, the output
allowance) into a ``ModelRequest`` and hand it to the adapter of the profile's
``channel``: one registered with ``KernelExtensions.add_model_adapter``, else
the built-in ``agent.model.chat`` (``litellm``: Chat Completions via LiteLLM)
or ``agent.model.responses`` (``responses``: the OpenAI Responses API). The
interface and the logic both adapters share are in ``agent.model.adapter``;
what a model can do is its profile (``agent.model.profile``).

Also here: provider configuration (credentials, readiness, the tool-binding
identity) and the tool-schema normalisation both dialects send.

The profile and reasoning names below stay importable from here, and the
facade resolves a request through this module's names, so a caller or test
that replaces ``agent.model.llm.provider_kwargs`` (or ``model_profile``,
``_get_variant_kwargs``, ``request_timeout``) still changes what is sent.
"""
from __future__ import annotations

import asyncio
import copy as _copy
import hashlib as _hashlib
import hmac as _hmac
import json as _json
from collections.abc import Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.parse import parse_qs as _parse_qs, urlsplit as _urlsplit

from agent.agent import AgentDef
from agent.model.adapter import (
    TRUNCATED_REPLY_NOTE,  # noqa: F401 - re-exported
    ChannelDeps,
    ChannelRun,
    ModelRequest,
    NativeToolSearch,
    OutputLimitReached,  # noqa: F401 - re-exported
)
from agent.model.capabilities import (  # noqa: F401 - the seed's names stay importable here
    OUTPUT_TOKEN_MAX,
    THINKING_OUTPUT_RESERVE,
    _detect_provider,
    _model_family,
)
from agent.model.profile import (  # noqa: F401 - the profile's names stay importable here
    ModelProfile,
    ReasoningProfile,
    _get_variant_kwargs,
    model_profile,
    reasoning_profile,
    vision_reasoning_variant,
    validate_reasoning_variant,
)
from agent.model.stream_deadline import ModelResponseDeadline, StreamLimits
from agent.model.chat import CHAT_COMPLETIONS, build_litellm_messages, history_has_tool_calls  # noqa: F401
from agent.model.responses import (  # noqa: F401 - re-exported
    _FC_ID_OK,
    RESPONSES,
    RESPONSES_API_VERSION,
    _wire_capability_headers,
    build_responses_input,
    ensure_fc_id,
    responses_event_error,
    unified_channel_rules_for,
)
from agent.extensions import model_adapter, start_model_meter
from agent.model.usage import normalize_usage
from agent.recording import active_request, bind_model_billing, capture_billing
from tool.framework.tool import ToolContext, ToolInfo
from core.log import create_logger

log = create_logger("agent.llm")

OPENAI_DEFAULT_API_BASE = "https://api.openai.com/v1"


def request_timeout(*, read_seconds: float = 60):
    """Bound stalled transport phases; streaming progress may continue normally.

    LiteLLM otherwise defaults to ten minutes, longer than an entire assistant
    turn. The durable loop owns retries, so adapters must not retry invisibly.
    """
    import httpx
    return httpx.Timeout(connect=10.0, write=30.0, read=read_seconds, pool=10.0)


def request_output_tokens(model_id: str, variant: str | None = None,
                          max_output_tokens: int | None = None) -> int:
    """One output allowance shared by request sizing and both adapters.

    The profile's ``max_output`` is the model's allowance. A caller's own
    allowance (compaction's summary size, the example cards' 12,000) is capped
    by it when configuration declares it. The thinking-budget rule below still
    wins.
    """
    profile = model_profile(model_id)
    if max_output_tokens:
        cap = profile.max_output if "max_output" in profile.declared else None
        limit = min(max_output_tokens, cap) if cap else max_output_tokens
    else:
        limit = profile.max_output
    params = _get_variant_kwargs(model_id, variant)
    budget = (params.get("thinking") or {}).get("budget_tokens", 0)
    return max(limit, budget + THINKING_OUTPUT_RESERVE) if budget else limit


def provider_api_base(model_id: str, *, config: Any | None = None) -> str:
    """Resolve the exact provider base URL used by the wire adapter.

    This is shared by the request builder, provider binding and native gate so
    an omitted official OpenAI URL cannot produce three different identities.
    Unknown/custom provider slots deliberately have no inferred endpoint.
    """

    if config is None:
        try:
            from core.config import get_config

            config = get_config()
        except Exception:
            return ""
    provider_slot, payload = _provider_config_payload(model_id, config)
    if payload is None:
        return ""
    endpoint = _configured_provider_api_base(payload)
    if endpoint:
        return endpoint
    if provider_slot == "openai":
        return OPENAI_DEFAULT_API_BASE
    return ""


def provider_configuration_slot(model_id: str, config: Any) -> str:
    """The credential slot of ``model_id``: its declared provider, else the model-id prefix.

    ``ModelConfig.provider`` is the binding authority.  The model-id prefix is
    only the documented legacy default when the catalogue entry omits it.
    """

    model_config = next(
        (
            item for item in (getattr(config, "models", None) or [])
            if str(getattr(item, "id", "") or "") == model_id
        ),
        None,
    )
    declared_provider = str(
        getattr(model_config, "provider", "") or ""
    ).strip()
    return declared_provider or model_id.split("/", 1)[0]


def _provider_config_payload(model_id: str, config: Any) -> tuple[str, dict[str, Any] | None]:
    """Resolve a copy of the credential configuration used by the wire adapters.

    The copied model dump keeps readiness inspection from mutating live configuration.
    """
    provider_slot = provider_configuration_slot(model_id, config)
    providers = getattr(config, "provider", {})
    provider_cfg = providers.get(provider_slot) if isinstance(providers, dict) else None
    if provider_cfg is None:
        return provider_slot, None
    if hasattr(provider_cfg, "model_dump"):
        return provider_slot, provider_cfg.model_dump(mode="json")
    if isinstance(provider_cfg, dict):
        return provider_slot, dict(provider_cfg)
    return provider_slot, None


def _configured_provider_api_base(payload: Mapping[str, Any]) -> str:
    """Return only an explicitly configured endpoint, without defaults."""

    options = payload.get("options") or {}
    if not isinstance(options, dict):
        options = {}
    return str(
        options.get("api_base")
        or options.get("base_url")
        or options.get("endpoint")
        or payload.get("base_url")
        or ""
    ).strip()


def _provider_kwargs_from_config(model_id: str, config: Any) -> dict[str, Any]:
    """Build the exact secret-bearing kwargs used by the provider request.

    This private value must never be logged or returned by a health endpoint.
    Keeping construction here lets the public readiness projection validate
    the real request inputs instead of maintaining a second approximation.
    """

    _provider_slot, payload = _provider_config_payload(model_id, config)
    if payload is None:
        return {}

    kwargs: dict[str, Any] = {}
    if payload.get("api_key"):
        kwargs["api_key"] = payload["api_key"]
    options = payload.get("options") or {}
    if isinstance(options, dict):
        kwargs.update(options)
    api_base = provider_api_base(model_id, config=config)
    if api_base:
        # Canonicalize aliases such as options.base_url/endpoint to the key the
        # direct Responses adapter actually consumes.
        kwargs["api_base"] = api_base
    return kwargs


def provider_configuration_readiness(model_id: str, config: Any) -> dict[str, bool | str]:
    """Return a secret-free configuration gate for one model provider.

    No provider call is made.  The result deliberately contains only the
    stable readiness contract; model ids, endpoint URLs and credentials are
    excluded.  Provider requirements are protocol-specific and can be
    extended here without changing the server readiness endpoint.
    """

    provider_slot, payload = _provider_config_payload(model_id, config)
    if payload is None:
        return {
            "configured": False,
            "ready": False,
            "reason": "provider_missing",
        }

    kwargs = _provider_kwargs_from_config(model_id, config)
    if not str(kwargs.get("api_key") or "").strip():
        return {
            "configured": True,
            "ready": False,
            "reason": "api_key_missing",
        }

    # OpenAI-compatible gateway deployments need an explicit route.  The
    # request helper still supports the official OpenAI default for generic
    # library use, but OpenBox's configured model catalogue includes gateway-
    # hosted model names that the public endpoint does not provide.  Treating
    # an omitted route as ready would therefore accept work that cannot run.
    required_explicit_api_base = provider_slot in {"openai", "azure"}
    if required_explicit_api_base and not _configured_provider_api_base(payload):
        return {
            "configured": True,
            "ready": False,
            "reason": "base_url_missing",
        }

    return {
        "configured": True,
        "ready": True,
        "reason": "configured",
    }


def resolved_subagent_provider_binding(model_id: str, config: Any) -> dict[str, Any]:
    """Return the explicit, secret-free Task-composition binding.

    Capability acceptance must not reuse LiteLLM's provider/model-name
    heuristics: those are request-routing conveniences, not durable promises.
    The credential slot comes from ``ModelConfig.provider`` (with its documented
    prefix fallback), and optional features come only from explicit model or
    provider configuration.
    """

    model_config = next(
        (
            item for item in (getattr(config, "models", None) or [])
            if str(getattr(item, "id", "") or "") == model_id
        ),
        None,
    )
    provider_slot, payload = _provider_config_payload(model_id, config)
    providers = getattr(config, "provider", {})
    provider_config = (
        providers.get(provider_slot) if isinstance(providers, dict) else None
    )

    def declared_value(source: Any, field: str) -> Any:
        if isinstance(source, Mapping):
            return source.get(field)
        return getattr(source, field, None)

    provider_capabilities = (
        declared_value(provider_config, "subagent_capabilities")
        if provider_config is not None else None
    )
    provider_variants = (
        declared_value(provider_config, "subagent_reasoning_variants")
        if provider_config is not None else None
    )
    model_capabilities = (
        declared_value(model_config, "subagent_capabilities")
        if model_config is not None else None
    )
    model_variants = (
        declared_value(model_config, "subagent_reasoning_variants")
        if model_config is not None else None
    )
    provider_capability_set = set(provider_capabilities or [])
    provider_variant_set = set(provider_variants or [])
    declaration_consistent = not (
        model_capabilities is not None
        and not set(model_capabilities).issubset(provider_capability_set)
    ) and not (
        model_variants is not None
        and not set(model_variants).issubset(provider_variant_set)
    )
    capabilities = (
        model_capabilities
        if model_capabilities is not None
        else (provider_capabilities or [])
    )
    variants = (
        model_variants
        if model_variants is not None
        else (provider_variants or [])
    )
    return {
        "model_id": model_id,
        "provider_id": provider_slot,
        "api_base": provider_api_base(model_id, config=config),
        "configured_provider": payload is not None,
        "readiness": provider_configuration_readiness(model_id, config),
        "declaration_consistent": declaration_consistent,
        "capabilities": list(capabilities),
        "reasoning_variants": list(variants),
    }


def provider_kwargs(model_id: str) -> dict:
    """Extract provider-specific kwargs (api_key, api_base) from config.

    Uses ModelConfig.provider first, with the model-id prefix as legacy default.
    For example, openai/qwen3.8-flash can bind official Bailian credentials.
    Credential resolution does not establish a model's protocol compatibility.
    LiteLLM accepts api_key and api_base as kwargs to acompletion().
    """
    try:
        from core.config import get_config
        config = get_config()
    except Exception:
        return {}

    return _provider_kwargs_from_config(model_id, config)


def _inline_refs(schema: dict) -> dict:
    """Inline $ref/$defs in a JSON Schema so all providers can handle it.

    Pydantic v2's model_json_schema() emits $defs + $ref for nested models.
    Some OpenAI-compatible proxies don't support $ref — inline them.
    Also strips Pydantic's 'title' keys and simplifies anyOf nullables.

    Recursive schemas cannot be represented after inlining.  Reject them
    explicitly instead of repeatedly expanding the cycle until the worker
    hangs or runs out of memory.
    """
    # ToolInfo.raw_schema may be reused across many turns. Normalisation must
    # not consume its $defs on the first call and leave dangling $refs later.
    schema = _copy.deepcopy(schema)
    definition_sets: dict[str, dict] = {}
    for keyword in ("$defs", "definitions"):
        definitions = schema.pop(keyword, None)
        if definitions is None:
            definition_sets[keyword] = {}
        elif isinstance(definitions, dict):
            definition_sets[keyword] = definitions
        else:
            raise ValueError(f"JSON Schema {keyword} must be an object")

    resolved_definitions: dict[tuple[str, str], dict] = {}

    def definition_key(ref: str) -> tuple[str, str] | None:
        for keyword in ("$defs", "definitions"):
            prefix = f"#/{keyword}/"
            if not ref.startswith(prefix):
                continue
            token = ref[len(prefix):]
            # Only direct references into the root definition maps were ever
            # supported here. A slash denotes a deeper JSON Pointer path;
            # silently retaining it would send a provider-incompatible $ref.
            if not token or "/" in token:
                return None
            return keyword, token.replace("~1", "/").replace("~0", "~")
        return None

    def resolve(node: Any, active: tuple[tuple[str, str], ...] = ()) -> Any:
        if isinstance(node, list):
            return [resolve(value, active) for value in node]
        if not isinstance(node, dict):
            return node

        # A schema may define an object property literally named "$ref". In
        # that case this dictionary is the `properties` name-to-schema map and
        # its value is another dictionary, not a reference string.
        if not isinstance(node.get("$ref"), str):
            return {key: resolve(value, active) for key, value in node.items()}

        ref = node["$ref"]
        key = definition_key(ref)
        if key is None:
            raise ValueError(f"Unable to inline JSON Schema reference: {ref!r}")
        keyword, name = key
        definitions = definition_sets[keyword]
        if name not in definitions:
            raise ValueError(f"Undefined JSON Schema reference: {ref}")
        if key in active:
            cycle = " -> ".join(
                f"#/{item_keyword}/{item_name}"
                for item_keyword, item_name in (*active, key)
            )
            raise ValueError(f"Recursive JSON Schema reference detected: {cycle}")

        if key in resolved_definitions:
            expanded = _copy.deepcopy(resolved_definitions[key])
        else:
            target = definitions[name]
            if not isinstance(target, dict):
                raise ValueError(f"JSON Schema definition {ref} must be an object")
            expanded = resolve(target, (*active, key))
            resolved_definitions[key] = expanded
            expanded = _copy.deepcopy(expanded)

        # JSON Schema permits annotation/constraint siblings beside $ref.
        # The old textual replacement effectively merged them, with the local
        # sibling winning on duplicate keys, so preserve that behaviour.
        siblings = {
            sibling_key: resolve(value, active)
            for sibling_key, value in node.items()
            if sibling_key != "$ref"
        }
        expanded.update(siblings)
        return expanded

    result = resolve(schema)
    # Remove title keys that Pydantic adds (not part of OpenAI spec)
    return _simplify_schema(_strip_titles(result))


def _tool_parameters_schema(tool_info: ToolInfo) -> dict:
    """Return the exact, provider-compatible schema advertised for a tool."""
    # Built-in parameter models are reused across budgeting, catalogue and
    # provider serialization. Rebuilding their Pydantic schema at each of those
    # boundaries costs more than serializing the resulting request. Cache only
    # that immutable model generation; runtime/raw/plugin schemas stay live.
    if getattr(tool_info, "source", None) == "builtin" and tool_info.raw_schema is None:
        return _builtin_parameters_schema(tool_info.parameters)
    source = (
        tool_info.raw_schema
        if tool_info.raw_schema is not None
        else tool_info.parameters.model_json_schema()
    )
    return _inline_refs(source)


from collections import OrderedDict as _SchemaOrderedDict
_parameter_schemas = _SchemaOrderedDict()


def _builtin_parameters_schema(model) -> dict:
    from copy import deepcopy
    # model_rebuild() replaces the core schema. Config participates as well so
    # changing schema annotations cannot reuse an older advertised contract.
    if callable(model.model_config.get("json_schema_extra")):
        return _inline_refs(model.model_json_schema())
    core = model.__pydantic_core_schema__
    config = repr(model.model_config)
    entry = _parameter_schemas.get(model)
    if entry is None or entry[0] is not core or entry[1] != config:
        cached = _inline_refs(model.model_json_schema())
        # Retain the actual core object: an old object's recycled id must not
        # identify a new model generation after repeated model_rebuild().
        _parameter_schemas[model] = (core, config, cached)
        if len(_parameter_schemas) > 256:
            _parameter_schemas.popitem(last=False)
    else:
        cached = entry[2]
        _parameter_schemas.move_to_end(model)
    # Provider adapters may annotate their own copy; no request can mutate
    # another request's contract through the cache.
    return deepcopy(cached)


def _strip_titles(obj: Any) -> Any:
    """Remove schema annotations named ``title`` without dropping properties.

    A JSON Schema ``properties`` object is a name-to-schema mapping, so a model
    field can legitimately be named ``title``.  Treating every dictionary key
    named ``title`` as an annotation removes that field from the tool schema.
    """
    if isinstance(obj, dict):
        result = {}
        for key, value in obj.items():
            if key == "title":
                continue
            if key == "properties" and isinstance(value, dict):
                result[key] = {
                    property_name: _strip_titles(property_schema)
                    for property_name, property_schema in value.items()
                }
            else:
                result[key] = _strip_titles(value)
        return result
    if isinstance(obj, list):
        return [_strip_titles(v) for v in obj]
    return obj


def _simplify_schema(schema: dict) -> dict:
    """Simplify JSON Schema for maximum provider compatibility.

    - Converts anyOf nullable patterns (e.g., anyOf: [{type: string}, {type: null}])
      to simple {type: string} since OpenAI function calling doesn't support anyOf well.
    - Removes 'default': null for nullable fields (keep other defaults).
    - Gives a union whose branches all share one type that type. Without it,
      qwen3.8-flash filled a oneOf of three objects (schedules.create's
      ``schedule``) with JSON text on every attempt, 6 of 6 times, while its own
      reasoning said an object was needed; with ``type: object`` it sent an
      object 6 of 6 times (2026-10-08). gemini sends an object either way.
    """
    if not isinstance(schema, dict):
        return schema

    def simplified(value):
        if isinstance(value, dict):
            return _simplify_schema(value)
        if isinstance(value, list):
            return [_simplify_schema(v) if isinstance(v, dict) else v for v in value]
        return value

    result = {}
    for key, value in schema.items():
        if key == "anyOf" and isinstance(value, list):
            # Check if this is a nullable pattern: [{type: X}, {type: null}]
            non_null = [v for v in value if not (isinstance(v, dict) and v.get("type") == "null")]
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                # Replace anyOf with the non-null type (its own unions simplified too)
                for nk, nv in non_null[0].items():
                    result[nk] = simplified(nv)
                continue
        if key == "default" and value is None:
            # Skip null defaults — just make the field optional via not being in 'required'
            continue
        result[key] = simplified(value)
    if "type" not in result:
        for union in ("oneOf", "anyOf"):
            branches = result.get(union)
            if isinstance(branches, list) and branches and all(isinstance(b, dict) for b in branches):
                types = {b.get("type") for b in branches}
                if len(types) == 1 and None not in types:
                    result["type"] = types.pop()
                    break
    return result


def _binding_endpoint(raw: str, provider_name: str) -> str:
    """Return a route identity without retaining URL credentials or queries."""

    value = str(raw or "").strip()
    if not value:
        return f"provider://{provider_name}"
    parsed = _urlsplit(value)
    if not parsed.scheme or not parsed.hostname:
        return f"configured:{_hashlib.sha256(value.encode()).hexdigest()}"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        return f"configured:{_hashlib.sha256(value.encode()).hexdigest()}"
    # Paths sometimes contain gateway tenant ids or signed routing material.
    # Their full digest still distinguishes endpoints without recording them.
    path_digest = _hashlib.sha256((parsed.path or "/").encode()).hexdigest()
    return f"{parsed.scheme.lower()}://{parsed.hostname.lower()}{port}/path:{path_digest}"


def _binding_beta_headers(options: dict[str, Any]) -> tuple[str, ...]:
    """Fingerprint exactly the non-secret capability headers sent on wire."""

    return tuple(
        f"{name.lower()}=sha256:{_hashlib.sha256(value.encode()).hexdigest()}"
        for name, value in _wire_capability_headers(options).items()
    )


def provider_tool_binding(
    model_id: str,
    *,
    provider_to_canonical: Mapping[str, str],
    dialect: str | None = None,
    config: Any | None = None,
):
    """Build the complete, secret-free identity of one tool wire binding.

    The persisted value is only ``ProviderCapabilityBinding.digest()``.  Its
    account/config dimension is a keyed fingerprint of the credential slot,
    provider options and exact canonical-to-wire projection; raw credentials,
    URL query parameters and header secrets never enter the returned model.
    Consequently a key/account/endpoint/model/version/beta/config or tool-name
    mapping change forces canonical remapping instead of trusting stale wire
    names.
    """

    from session.internal_parts import ProviderCapabilityBinding

    dialect = dialect or model_profile(model_id).tool_dialect
    if config is None:
        try:
            from core.config import get_config

            config = get_config()
        except Exception:
            config = None

    provider_slot = model_id.split("/", 1)[0] if "/" in model_id else model_id
    provider_name = _detect_provider(model_id) or provider_slot or "unknown"
    providers = getattr(config, "provider", {}) if config is not None else {}
    provider_cfg = providers.get(provider_slot) if isinstance(providers, dict) else None
    if provider_cfg is None:
        cfg_payload: dict[str, Any] = {}
    elif hasattr(provider_cfg, "model_dump"):
        cfg_payload = provider_cfg.model_dump(mode="json")
    elif isinstance(provider_cfg, dict):
        cfg_payload = dict(provider_cfg)
    else:
        cfg_payload = {"configured_type": type(provider_cfg).__qualname__}

    options = cfg_payload.get("options") or {}
    if not isinstance(options, dict):
        options = {"value": options}
    endpoint_raw = provider_api_base(model_id, config=config)
    endpoint = _binding_endpoint(endpoint_raw, provider_slot or provider_name)

    if dialect == "responses":
        api_version = RESPONSES_API_VERSION
    else:
        api_version = str(
            options.get("api_version")
            or options.get("api-version")
            or options.get("version")
            or "default"
        )
        if api_version == "default" and endpoint_raw:
            query = _parse_qs(_urlsplit(endpoint_raw).query)
            api_version = str(
                (query.get("api-version") or query.get("api_version") or ["default"])[0]
            )

    exact_projection = sorted(
        (str(wire), str(canonical))
        for wire, canonical in dict(provider_to_canonical).items()
    )
    private_account_payload = {
        "provider_slot": provider_slot,
        # This complete provider block may contain secrets, but exists only as
        # input to HMAC and is never returned, logged or persisted.
        "provider_config": cfg_payload,
        "wire_projection": exact_projection,
        "dialect": dialect,
    }
    encoded = _json.dumps(
        private_account_payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()
    jwt_secret = str(getattr(config, "jwt_secret", "") or "")
    hmac_key = _hashlib.sha256(
        b"openbox:provider-tool-binding:v1\0" + jwt_secret.encode()
    ).digest()
    account_config_id = _hmac.new(hmac_key, encoded, _hashlib.sha256).hexdigest()

    safe_provider = provider_name if 0 < len(provider_name) <= 64 else _hashlib.sha256(
        provider_name.encode()
    ).hexdigest()
    safe_model = model_id if 0 < len(model_id) <= 256 else _hashlib.sha256(
        model_id.encode()
    ).hexdigest()
    return ProviderCapabilityBinding(
        provider=safe_provider,
        endpoint=endpoint,
        account_id=f"account-config:{account_config_id}",
        api_version=api_version[:128] or "default",
        model=safe_model,
        dialect=dialect,
        beta_headers=_binding_beta_headers(options),
    )


# -- One request on one channel ------------------------------------------------

def _normalize_usage(raw: Any) -> dict:
    return normalize_usage(raw)


def _channel_deps() -> ChannelDeps:
    return ChannelDeps(
        normalize_usage=_normalize_usage,
        dispatch_allowed=_assert_dispatch_allowed,
        request_timeout=request_timeout,
    )


def _step_reasoning(ctx: ToolContext | None, model_id: str):
    """The reasoning controls the step's chat route offers on ``model_id``; None keeps the model's own.

    Only a call to the step's own model reads them: a tool's call to another
    model (a vision reading, a judge) keeps that model's controls.
    """
    step = getattr(ctx, "chat_step", None)
    return step.reasoning if step is not None and step.model_id == model_id else None


def _model_request(
    model_id: str,
    system: list[str],
    messages: list[dict],
    tools: Mapping[str, ToolInfo],
    *,
    variant: str | None,
    tool_choice: str | None,
    trace_ctx: ToolContext | None,
    purpose: str,
    cache_key: str,
    max_output_tokens: int | None,
    native: NativeToolSearch | None = None,
    portable_fallback: bool = False,
    limits: StreamLimits | None = None,
    visual_inspection: bool = False,
) -> ModelRequest:
    """Resolve one model call once: credentials, capabilities, reasoning, output allowance."""
    return ModelRequest(
        model_id=model_id,
        system=system,
        messages=messages,
        tools=tools,
        profile=model_profile(model_id),
        provider_kwargs=provider_kwargs(model_id),
        variant=variant,
        variant_kwargs=_get_variant_kwargs(model_id, variant, visual_inspection, _step_reasoning(trace_ctx, model_id)),
        output_tokens=request_output_tokens(model_id, variant, max_output_tokens),
        tool_choice=tool_choice,
        purpose=purpose,
        cache_key=cache_key,
        trace_ctx=trace_ctx,
        native=native, portable_fallback=portable_fallback, limits=limits,
    )


#: The adapters of the two built-in channels.
_BUILTIN_ADAPTERS = {CHAT_COMPLETIONS.channel: CHAT_COMPLETIONS, RESPONSES.channel: RESPONSES}


def _adapter_for(channel: str):
    """The adapter that sends a request on ``channel``: the registered one, else the built-in one."""
    adapter = model_adapter(channel) or _BUILTIN_ADAPTERS.get(channel)
    if adapter is None:
        raise ValueError(f"no model adapter serves channel {channel!r} (KernelExtensions.add_model_adapter)")
    return adapter


def _adapter_stream(adapter, request: ModelRequest) -> AsyncIterator[dict]:
    # Callers hold it in ``aclosing``: closing their stream must close the
    # adapter's at once, so its capture and provider response are finished by
    # the consumer's close, not later by garbage collection.
    return adapter.stream(request, ChannelRun(request, _channel_deps(), adapter.channel))


async def _stream_responses_api(
    model_id: str,
    system: list[str],
    messages: list[dict],
    tools: Mapping[str, ToolInfo],
    variant: str | None = None,
    tool_choice: str | None = None,
    native_plan: Any | None = None,
    native_portable_tools: Mapping[str, ToolInfo] | None = None,
    native_portable_system: list[str] | None = None,
    native_record_capability: Any | None = None,
    native_discovery_state: Any | None = None,
    trace_ctx: ToolContext | None = None,
    purpose: str = "chat",
    cache_key: str = "",
    max_output_tokens: int | None = None,
    portable_fallback: bool = False,
    limits: StreamLimits | None = None,
    visual_inspection: bool = False,
    adapter: Any = None,
) -> AsyncIterator[dict]:
    """Stream one request in the Responses dialect (native tool search included) through ``adapter``."""
    native = None
    if native_plan is not None:
        def portable() -> AsyncIterator[dict]:
            # The same request without the plan, its native-only replay
            # items, or the native system and tool set.
            return _stream_responses_api(
                model_id,
                native_portable_system if native_portable_system is not None else system,
                [message for message in messages if "_responses_input_items" not in message],
                native_portable_tools if native_portable_tools is not None else tools,
                variant=variant,
                tool_choice=tool_choice,
                trace_ctx=trace_ctx,
                purpose=purpose,
                cache_key=cache_key,
                max_output_tokens=max_output_tokens, portable_fallback=True, limits=limits, visual_inspection=visual_inspection,
                adapter=adapter,
            )

        native = NativeToolSearch(
            plan=native_plan,
            discovery_state=native_discovery_state,
            record_capability=native_record_capability,
            portable=portable,
        )
    try:
        request = _model_request(
            model_id, system, messages, tools, variant=variant, tool_choice=tool_choice,
            trace_ctx=trace_ctx, purpose=purpose, cache_key=cache_key,
            max_output_tokens=max_output_tokens, native=native, portable_fallback=portable_fallback, limits=limits,
            visual_inspection=visual_inspection,
        )
    except Exception as e:
        # agent_tuning.unified_model_channel_rules: as on the Chat Completions
        # channel, a request that cannot be resolved is an error event. Off, it
        # raises, as it always did.
        if not unified_channel_rules_for(trace_ctx):
            raise
        log.error(f"Responses API error: {e}")
        yield {"type": "error", "error": e}
        return
    async with aclosing(_adapter_stream(adapter or RESPONSES, request)) as events:
        async for event in events:
            yield event


async def _stream_litellm_direct(
    model_id: str,
    system: list[str],
    messages: list[dict],
    tools: Mapping[str, ToolInfo],
    variant: str | None = None,
    tool_choice: str | None = None,
    trace_ctx: ToolContext | None = None,
    purpose: str = "chat",
    cache_key: str = "",
    max_output_tokens: int | None = None,
    limits: StreamLimits | None = None,
    visual_inspection: bool = False,
    adapter: Any = None,
) -> AsyncIterator[dict]:
    """Stream one Chat Completions request through ``adapter`` (LiteLLM's). Only yields stream events — no tool execution.

    Tool execution is the caller's responsibility (loop.py handles it with
    the correct part_id for SSE events).
    """
    try:
        request = _model_request(
            model_id, system, messages, tools, variant=variant, tool_choice=tool_choice,
            trace_ctx=trace_ctx, purpose=purpose, cache_key=cache_key,
            max_output_tokens=max_output_tokens, limits=limits, visual_inspection=visual_inspection,
        )
    except Exception as e:
        # This channel reports every failure as an event, resolution included.
        log.error(f"LiteLLM error: {e}")
        yield {"type": "error", "error": e}
        return
    async with aclosing(_adapter_stream(adapter or CHAT_COMPLETIONS, request)) as events:
        async for event in events:
            yield event


# -- Entry points: run checks and billing ------------------------------------------

async def _assert_dispatch_allowed(ctx):
    """A held Task sends no model request (``HoldPoint.MODEL_REQUEST``, each check in its own read)."""
    from agent.extensions import HoldPoint, require_unheld
    if ctx is not None:
        await require_unheld(getattr(ctx, "session_id", None), getattr(ctx, "user_id", None),
            HoldPoint.MODEL_REQUEST, abort=getattr(ctx, "abort", None))


async def _admit(ctx) -> None:
    """A revoked run or a held task starts no provider request and opens no billing meter."""
    from question.runtime import assert_current
    await assert_current("request")
    await _assert_dispatch_allowed(ctx)


async def _start_meter(model_id: str, ctx: ToolContext, billing_kind: str):
    """The registered model meter admits the call (or refuses it by raising) and opens its meter."""
    meter = await start_model_meter(model_id=model_id, session_id=ctx.session_id,
        user_id=ctx.user_id, message_id=ctx.message_id, kind=billing_kind)
    bind_model_billing(ctx, meter)
    return meter


async def _settle(meter, usage, context, billing_kind: str, on_usage_settled=None) -> dict:
    """Settle ``meter`` exactly once, even if the caller is cancelled meanwhile.

    ``context`` is read after the charge, as the capture it names may only
    then be complete.
    """
    async def settle():
        credits = await meter.finish(usage)
        receipt = dict(usage or {})
        if receipt or float(credits or 0):
            if not getattr(meter, "expose_credits", True):
                receipt.update(cost=0.0, credits=None)
            elif credits is not None:
                receipt.update(cost=float(credits), credits=str(credits))
            else:
                receipt.setdefault("cost", 0.0)
                receipt.setdefault("credits", None)
            if on_usage_settled is not None:
                on_usage_settled(receipt)
        await capture_billing(context(), meter, usage, credits, billing_kind)
        return receipt
    settlement = asyncio.create_task(settle())
    try:
        return await asyncio.shield(settlement)
    except asyncio.CancelledError:
        await settlement
        raise


async def stream_llm(
    agent_def: AgentDef,
    system: list[str],
    messages: list[dict],
    tools: Mapping[str, ToolInfo],
    model_id: str,
    ctx: ToolContext,
    hooks: Any = None,
    variant: str | None = None,
    tool_choice: str | None = None,
    billing_kind: str = "chat",
    cache_key: str = "",
    max_output_tokens: int | None = None,
    prompt_tokens: int = 0,
    on_usage_settled: Callable[[dict], None] | None = None,
    *,
    visual_inspection: bool = False,
    metered: bool = True,
) -> AsyncIterator[dict]:
    """Stream one model response, metered and bounded by the response deadlines.

    ``metered=False``: a call whose price is part of another charge (a
    footage minute, a Light production) opens no meter; ``billing_kind`` still
    names its purpose.

    Yields events:
    - {"type": "text_delta", "text": "..."}
    - {"type": "reasoning_delta", "text": "..."}
    - {"type": "tool_call", "tool": "...", "args": {...}, "call_id": "..."}
    - {"type": "finish", "reason": "stop"|"tool_calls", "usage": {...}}
    - {"type": "error", "error": Exception}

    Note: tool execution is NOT done here. The caller (loop.py) is responsible
    for executing tools via hooks, so it can pass the correct part_id for SSE events.
    """
    # A revoked run starts no provider request and opens no billing meter.
    # Title and suggestions work is bound to its turn instead of the lease.
    await _admit(ctx)
    from agent.model.stream_deadline import bounded_stream, limits_for
    limits = limits_for(model_id, variant, billing_kind, prompt_tokens)
    # The profile's channel picks the adapter; the model id never does.
    profile = model_profile(model_id)
    adapter = _adapter_for(profile.channel)
    meter = await _start_meter(model_id, ctx, billing_kind) if metered else None
    usage = None
    if profile.tool_dialect == "responses":
        stream = _stream_responses_api(
            model_id,
            system,
            messages,
            tools,
            variant=variant,
            tool_choice=tool_choice,
            native_plan=ctx.exposure.native_plan,
            native_portable_tools=ctx.exposure.native_portable_tools,
            native_portable_system=ctx.exposure.native_portable_system,
            native_record_capability=ctx.exposure.native_record_capability,
            native_discovery_state=ctx.exposure,
            trace_ctx=ctx,
            purpose=billing_kind,
            cache_key=cache_key,
            max_output_tokens=max_output_tokens, limits=limits, visual_inspection=visual_inspection,
            adapter=adapter,
        )
    else:
        stream = _stream_litellm_direct(
            model_id, system, messages, tools, variant=variant, tool_choice=tool_choice,
            trace_ctx=ctx, purpose=billing_kind, cache_key=cache_key,
            max_output_tokens=max_output_tokens, limits=limits, visual_inspection=visual_inspection,
            adapter=adapter,
        )
    stream = bounded_stream(stream, limits)
    deadline = None
    receipt = {}
    try:
        async for event in stream:
            trace = active_request(ctx)
            if trace is not None:
                event = {**event, "trajectory_context": trace}
            if event["type"] == "usage":
                usage = event["usage"]
                continue
            if event["type"] in {"finish", "error"}:
                usage = event.get("usage") or usage
                if meter:
                    receipt = await _settle(meter, usage, lambda: trace, billing_kind, on_usage_settled)
                    if receipt:
                        event["usage"] = receipt
                elif usage:
                    event["usage"] = dict(usage)
            yield event
    except ModelResponseDeadline as error:
        deadline = error
        raise
    finally:
        try:
            await stream.aclose()
        finally:
            if meter and not meter.finished:
                # Aborting the consumer must not abandon an already observed charge.
                receipt = await _settle(meter, usage, lambda: active_request(ctx), billing_kind, on_usage_settled)
            elif meter is None and usage:
                receipt = dict(usage)
                if on_usage_settled is not None:
                    on_usage_settled(receipt)
            if deadline is not None and receipt:
                deadline.usage = receipt


@dataclass(frozen=True)
class Completion:
    """One model reply read whole (``complete``)."""

    text: str
    #: The reply's ``tool_call`` events: ``{"tool", "args", "call_id"}``.
    tool_calls: tuple[dict, ...]
    finish_reason: str | None
    #: The settled usage receipt (``credits`` and ``cost`` when metered).
    usage: dict

    def arguments(self, tool: str) -> dict | None:
        """The arguments of the reply's first call of ``tool``; None when it made none."""
        return next((call.get("args") for call in self.tool_calls if call.get("tool") == tool), None)


async def complete(
    model_id: str,
    ctx: ToolContext,
    messages: list[dict],
    *,
    billing_kind: str,
    system: list[str] | None = None,
    tools: Mapping[str, ToolInfo] | None = None,
    tool_choice: str | None = None,
    variant: str | None = None,
    max_output_tokens: int | None = None,
    visual_inspection: bool = False,
    metered: bool = True,
) -> Completion:
    """One model reply, read whole, for a caller that acts only on the finished answer.

    ``stream_llm`` under the retry policy (``stream_with_policy``): the
    profile's request parameters, the response deadlines, the run checks,
    metering of each attempt (``metered=False`` for a call priced elsewhere)
    and retries of transient failures. ``visual_inspection`` selects the
    profile's visual-inspection effort unless ``variant`` names one. Raises the
    error the call ended with: ``OutputLimitReached`` when the reply reached
    its output allowance.
    """
    from agent.model.provider_retry import stream_with_policy

    if visual_inspection and variant is None:
        variant = vision_reasoning_variant(model_id)
    text: list[str] = []
    calls: list[dict] = []
    finish: str | None = None
    usage: dict = {}
    async with aclosing(stream_with_policy(lambda: stream_llm(
            None, list(system or ()), messages, tools or {}, model_id, ctx, variant=variant,
            tool_choice=tool_choice, billing_kind=billing_kind, max_output_tokens=max_output_tokens,
            visual_inspection=visual_inspection, metered=metered))) as events:
        async for event in events:
            kind = event["type"]
            if kind == "text_delta":
                text.append(event["text"])
            elif kind == "tool_call":
                calls.append(event)
            elif kind == "finish":
                finish, usage = event.get("reason"), dict(event.get("usage") or {})
            elif kind == "error":
                error = event.get("error")
                raise error if isinstance(error, BaseException) else RuntimeError(str(error))
    return Completion("".join(text), tuple(calls), finish, usage)
