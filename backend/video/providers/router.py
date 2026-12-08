"""Multi-channel video provider routing (ported from bossip's executor layer).

Wire channels behind one route object:

- ``ark``  — the existing Volcano-Ark shape (``/api/v3/contents/generations/tasks``),
  used by the ``bossip`` relay credential (historically named ``doubao``,
  before the gateway moved off the doubao endpoint). Its wire operations live in ``video/providers/ark.py``.
- ``sd2``  — new-api Sora adaptor: ``POST /v1/videos`` / ``GET /v1/videos/{id}``,
  lowercase statuses, references as top-level public URLs.
- ``task`` — new-api task channel: ``POST /v1/video/generations`` with an
  ``{code, message, data}`` envelope and uppercase statuses. Used by Wan3.0;
  the wan3 protocol shim (wan3-video-adapter) is deployed with new-api itself.
- ``dashscope`` — native Alibaba Wan: asynchronous video-synthesis with
  input.media, parameters, and an output.task_id/task_status envelope.
- ``runninghub`` — RunningHub's v2 generation and query protocol.
- ``jusuanhub`` — 星海智算's MiniMax H3 v2 generation and query protocol.

Which model speaks which protocol is *declarable* — a ``video_generation.models``
entry binds a model to a channel and a credential, so adding a model that
speaks an existing protocol needs no release. What stays in code is the
protocol itself: no config schema can express "poll ``metadata.url``" or
"unwrap a ``{code,message,data}`` envelope". Deployments that declare nothing
keep the historical name-inference below, including the U+2160 ``Ⅰ``
canonicalization. Hard lessons from bossip carried over verbatim:

- sd2 polling must use the create response's ``id`` (``task_`` prefix), never
  ``task_id`` — upstream overwrites ``task_id`` and polling it yields
  ``task_not_exist``.
- ``video-sd-720p-proⅠ`` silently discards video references upstream (0/7
  measured), so video refs on that model are refused loudly.
- Unsupported switches are rejected, never silently dropped — a task that
  "succeeds" while ignoring its reference material is worse than one that
  fails.
"""
import hashlib
import ipaddress
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

from core.log import create_logger

log = create_logger("tool.video_providers")


#: Appended to capability refusals. Without it a caller reads "20s rejected"
#: as an invitation to try 18, then 16 — each attempt a paid submit away from
#: an answer that was free to look up.
CAPABILITY_HINT = (
    " — the full table is video_generate(action=\"models\"); "
    "action=\"validate\" checks parameters without submitting"
)


class VideoRequestError(RuntimeError):
    """A request this backend refuses on its own, before any provider call.

    These messages are authored here and name only the caller's own request —
    a model id, a ratio, a duration — so they carry none of the provider
    bodies or signed URLs that ``_public_error`` scrubs. Surfacing them is the
    whole point: a caller told "invalid" without being told *what* is invalid
    cannot fix the request, which would make the free estimate useless.
    """

    public_message = True


#: Refusals that say the model cannot be used right now rather than what is
#: wrong with the request: status -> (unavailable kind, code, our own reason).
_UNAVAILABLE_STATUS = {
    401: ("permission", "video_provider_auth_rejected", "鉴权失败（密钥或账户权限问题）"),
    402: ("balance", "video_provider_insufficient_balance", "账户余额不足"),
    403: ("permission", "video_provider_permission_denied", "模型权限或账户状态问题"),
    429: ("rate_limit", "video_provider_rate_limited", "请求频率受限"),
}
#: Read, never published: a 403/429 body naming these is a balance problem.
_BALANCE_HINTS = ("insufficient_quota", "insufficient_user_quota", "insufficient balance",
                  "insufficient_balance", "quota_not_enough", "overdue", "arrear",
                  "余额", "欠费", "额度不足")
_REQUEST_ID = re.compile(r"(?:req_)?[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
#: One automatic retry after a clean 429; a longer wait is the person's call.
RATE_LIMIT_RETRY_SECONDS = 3.0
RATE_LIMIT_MAX_WAIT_SECONDS = 10.0
JUSUANHUB_SAFETY_RETRY_SECONDS = 5.0


def _bounded_json(response: Any) -> Any:
    try:
        # Bound parsing even when a gateway accidentally replies with a page.
        return response.json() if len(response.content) <= 16_384 else None
    except (ValueError, UnicodeError, RecursionError):
        return None


def _names_a_task(raw: Any) -> bool:
    """Whether a reply carries a provider task identity, i.e. accepted work."""
    pending = [(None, raw)]
    while pending:
        name, item = pending.pop()
        if isinstance(item, list):
            pending.extend((name, entry) for entry in item)
        elif isinstance(item, dict):
            for key, value in item.items():
                if key in ("task_id", "taskId") or (key == "id" and name in (None, "data", "output", "task")):
                    if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip() not in ("", "0", "-1"):
                        return True
                if isinstance(value, (dict, list)):
                    pending.append((key, value))
    return False


def rate_limit_task_id(exc: Exception, *, channel: str) -> str | None:
    """A 429 may name the existing video task, even though the POST raised."""
    import httpx

    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 429:
        return None
    raw = _bounded_json(exc.response)
    if not isinstance(raw, dict):
        return None
    task = raw.get("task")
    candidates = [task.get("id")] if isinstance(task, dict) else []
    if channel == "dashscope":
        from video.providers.dashscope import output
        candidates.append(output(raw).get("task_id"))
    elif channel == "runninghub":
        from video.providers.runninghub import task_id
        candidates.append(task_id(raw))
    elif channel == "jusuanhub":
        candidates.append(raw.get("task_id"))
    elif channel == "sd2" and isinstance(raw.get("id"), str) and raw["id"].startswith("task_"):
        candidates.append(raw["id"])
    handles = set()
    for value in candidates:
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            handle = str(value)
            if handle not in ("0", "-1") and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,159}", handle):
                handles.add(handle)
    return handles.pop() if len(handles) == 1 else None


def _unavailable_rejection(response: Any) -> dict[str, Any] | None:
    raw = _bounded_json(response)
    if response.status_code == 429 and not isinstance(raw, dict):
        # An unreadable receipt can contain an accepted task. Retrying a paid
        # POST requires a receipt we could actually check for that identity.
        return None
    if _names_a_task(raw):
        # A refusal that names a task contradicts itself: keep it ambiguous.
        return None
    status = response.status_code
    kind, code, reason = _UNAVAILABLE_STATUS[status]
    try:
        text = response.text[:16_384].lower() if len(response.content) <= 65_536 else ""
    except (UnicodeError, ValueError):
        text = ""
    if status in (403, 429) and any(hint in text for hint in _BALANCE_HINTS):
        kind, code, reason = "balance", "video_provider_insufficient_balance", "账户余额或额度不足"
    detail: dict[str, Any] = {
        "code": code,
        "http_status": status,
        "submission_outcome": "rejected",
        "unavailable": kind,
        "retryable": kind == "rate_limit",
        "message": f"HTTP {status}: 视频服务商未受理本次提交（未受理，不扣费）：{reason}。",
    }
    request_id = raw.get("request_id") if isinstance(raw, dict) else None
    if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
        detail["provider_request_id"] = request_id
    return detail


def _jusuanhub_safety_rejection(response: Any) -> dict[str, Any] | None:
    raw = _bounded_json(response)
    if not isinstance(raw, dict) or _names_a_task(raw):
        return None
    error = raw.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    safety_unavailable = code == "content_safety_unavailable" or (
        code == "request_failed" and error.get("message") == "内容安全检查暂不可用，请稍后重试。"
    )
    if not safety_unavailable:
        return None
    detail = {
        "code": "jusuanhub_content_safety_unavailable",
        "http_status": 503,
        "submission_outcome": "rejected",
        "retryable": error.get("retryable") is not False,
        "message": "星海云内容安全检查暂时不可用，本次生成未受理、未扣费，请稍后重试。",
    }
    request_id = raw.get("request_id")
    if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
        detail["provider_request_id"] = request_id
    return detail


def submission_rejection(exc: Exception, *, channel: str | None = None) -> dict[str, Any] | None:
    """Classify definite submit refusals without publishing arbitrary bodies.

    Only reviewed messages are translated into our own diagnostic. Unknown
    bodies may echo secrets, prompts or instructions and remain private.
    400/422 refuse the request; 401/403 (permission), 402 or RunningHub 605
    (balance) and 429 (rate limit) refuse the model for now — no task was
    created, so nothing was charged. A JusuanHub rejection at the safety
    check also occurs before video creation. Unrecognized 5xx responses,
    timeouts and refusals naming a task remain ambiguous.
    """
    import httpx
    from video.providers.runninghub import SubmissionRejected

    if isinstance(exc, SubmissionRejected):
        detail = {"http_status": 200, "code": "runninghub_" + exc.code,
                  "message": str(exc), "provider": "runninghub",
                  "submission_outcome": "rejected", "retryable": False}
        if exc.code == "605":
            detail["unavailable"] = "balance"
        return detail

    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    status = exc.response.status_code
    if channel == "jusuanhub" and status == 503:
        return _jusuanhub_safety_rejection(exc.response)
    if status in _UNAVAILABLE_STATUS:
        return _unavailable_rejection(exc.response)
    if status not in (400, 422):
        return None
    if _names_a_task(_bounded_json(exc.response)):
        return None
    detail: dict[str, Any] = {
        "code": "video_provider_request_rejected",
        "http_status": status,
        "submission_outcome": "rejected",
        "retryable": False,
        "message": f"HTTP {status}: video provider rejected the request parameters. Check the model's gateway configuration before retrying.",
    }
    raw = _bounded_json(exc.response)
    if isinstance(raw, dict):
        error = raw.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str) and "文生视频 ratio 不能为空或 adaptive" in message:
            detail.update(
                code="video_provider_invalid_ratio",
                message=f"HTTP {status}: 文生视频 ratio 不能为空或 adaptive。请检查视频模型的 wire_shape / size 参数适配配置。",
            )
        request_id = raw.get("request_id")
        if isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id):
            detail["provider_request_id"] = request_id
    return detail


def retryable_safety_refusal(job) -> bool:
    """A shot JusuanHub refused at its safety check, before any task existed.

    Only these may be replayed when the owner presses Retry: nothing was
    created or charged, so the original request and provider key are safe.
    """
    error = (job.result_data or {}).get("submit_error") or {}
    return (job.kind == "segment" and job.status == "failed" and not job.provider_task_id
            and error.get("code") == "jusuanhub_content_safety_unavailable"
            and error.get("http_status") == 503 and error.get("submission_outcome") == "rejected"
            and error.get("retryable") is True)


def submission_retry_delay(exc: Exception, *, channel: str | None = None) -> float | None:
    """Seconds before a single retry of a known pre-admission refusal.

    The caller reuses the original body and provider idempotency key.
    A Retry-After beyond a short wait is left to the person.
    """
    detail = submission_rejection(exc, channel=channel)
    if not detail or not detail.get("retryable"):
        return None
    header = exc.response.headers.get("retry-after")
    if header is None:
        return JUSUANHUB_SAFETY_RETRY_SECONDS if detail["http_status"] == 503 else RATE_LIMIT_RETRY_SECONDS
    try:
        delay = float(header)
    except ValueError:
        return None
    return max(1.0, delay) if delay <= RATE_LIMIT_MAX_WAIT_SECONDS else None


def _wire_shape(route: Any, declared: Any | None) -> str | None:
    shape = getattr(declared, "wire_shape", None) if declared else None
    if shape is None and str(route.model).lower() == "minimax-h3":
        return "size"
    return shape


def effective_reference_support(entry: Any) -> dict[str, bool]:
    """Intersect registry declarations with what this adapter can encode.

    This is a menu projection, not a replacement for validate_request. A
    vendor's multimodal model on another route cannot expand this wire body.
    """
    support = {
        "image": bool(entry.supports_reference_image),
        "video": bool(entry.supports_reference_video),
        "audio": bool(getattr(entry, "supports_reference_audio", False)),
        "frames": bool(getattr(entry, "supports_first_last_frame", False)),
    }
    channel = getattr(entry, "channel", "ark")
    if channel == "runninghub":
        support.update(video=False, audio=False)
    elif channel == "sd2":
        shape = getattr(entry, "wire_shape", None)
        if shape == "size" or (shape is None and entry.id.lower() == "minimax-h3"):
            support.update(video=False, audio=False, frames=False)
        elif sd2_native_resolution(entry.id) is not None or shape == "flat":
            support.update(audio=False, frames=False)
            if canonicalize_sd2_model_name(entry.id) == "video-sd-720p-proⅠ":
                support["video"] = False
    return support


def _validate_size_shape(resolution: str, ratio: str) -> None:
    # This adapter encodes portrait/landscape only. Refuse unsupported shapes
    # rather than silently turning a square/adaptive request into landscape.
    if ratio not in ("9:16", "16:9"):
        raise VideoRequestError("the size adapter supports ratio 9:16 or 16:9; choose an explicit supported ratio" + CAPABILITY_HINT)
    if resolution not in _SIZE_BY_RESOLUTION:
        raise VideoRequestError(f"the size adapter cannot encode resolution {resolution}" + CAPABILITY_HINT)

# ── sd2 (Sora adaptor) ──────────────────────────────────────────────────────
# The trailing Ⅰ on the first two models is ROMAN NUMERAL ONE (U+2160), not
# the letter I; the wrong character makes the gateway report model-not-found.
SD2_MODEL_TYPE = "sd2_video"
SD2_MODELS = ("seedance-2.0-480-fastⅠ", "video-sd-720p-proⅠ", "video-sd-1080p-pro")

_SD2_TRAILING_I = re.compile(r"[iIⅠ]$")

# ── ark relay host ──────────────────────────────────────────────────────────
BOSSIP_RELAY_HOST = "openapi.bossipai.com.cn"

#: Provider-entry names that may fall back to the relay credential environment.
#: ``bossip`` is the current name; ``doubao`` predates the gateway's move off
#: the doubao endpoint and is kept so an un-migrated deployment still resolves.
RELAY_PROVIDER_NAMES = ("bossip", "doubao")

_LEGACY_ENV_WARNED: set[str] = set()


def relay_env(provider_name: str, suffix: str) -> str:
    """Read ``BOSSIP_<suffix>``, falling back once to the legacy ``DOUBAO_`` name.

    The fallback warns rather than failing: a deployment whose ``.env`` still
    says ``DOUBAO_API_KEY`` keeps working through one release, and the warning
    is what tells the operator to rename it.
    """
    if provider_name not in RELAY_PROVIDER_NAMES:
        return ""
    value = os.environ.get(f"BOSSIP_{suffix}", "")
    if value:
        return value
    legacy = os.environ.get(f"DOUBAO_{suffix}", "")
    if legacy and suffix not in _LEGACY_ENV_WARNED:
        _LEGACY_ENV_WARNED.add(suffix)
        log.warning(
            f"DOUBAO_{suffix} is deprecated; rename it to BOSSIP_{suffix}. "
            "The legacy name will stop being read in a future release."
        )
    return legacy

# ── wan3 (task channel via the gateway-side wan3-video-adapter) ─────────────
WAN3_MODEL_TYPE = "wan3_video"
WAN3_DEFAULT_MODEL = "wan3.0-video"
WAN3_MODELS = ("wan3.0-video", "wan3.0-video-prime")


def canonicalize_sd2_model_name(name: str) -> str:
    """Tolerate I/i/Ⅰ spellings of the sd2 model suffix."""
    value = (name or "").strip()
    if not value:
        return value
    normalized = _SD2_TRAILING_I.sub("Ⅰ", value)
    for model in SD2_MODELS:
        if normalized == model:
            return model
    return value


def is_sd2_model(name: str) -> bool:
    return canonicalize_sd2_model_name(name) in SD2_MODELS


def sd2_native_resolution(name: str) -> str | None:
    """The one resolution a name-encoded sd2 model produces, if it is one.

    Only `SD2_MODELS` carry their resolution in the name — there is a separate
    model id per tier, and asking a 720p model for 1080p silently returns 720p.
    Other models routed over this channel (wan3, MiniMax) pick resolution as a
    parameter, so returning "1080p" for them was a guess that then failed its
    own check: it made every non-1080p choice on those models unreachable.
    """
    if not is_sd2_model(name):
        return None
    model = canonicalize_sd2_model_name(name)
    if "480" in model:
        return "480p"
    if "720" in model:
        return "720p"
    return "1080p"


def canonicalize_wan3_model_name(name: str) -> str:
    value = (name or "").strip().lower()
    for model in WAN3_MODELS:
        if value == model:
            return model
    return WAN3_DEFAULT_MODEL


def is_wan3_model(name: str) -> bool:
    value = (name or "").strip().lower()
    return value.startswith("wan3") or value == WAN3_MODEL_TYPE


def map_wan3_resolution(resolution: str | None) -> str:
    digits = re.sub(r"\D", "", resolution or "")
    if digits in {"480", "512"}:
        return "480p"
    if digits in {"720", "768"}:
        return "720p"
    return "1080p"


def clamp_wan3_duration(seconds: int) -> int:
    """Wan3 accepts 2–30 s and supports -1 smart duration natively.

    Deliberately wider than Seedance's 4–15 — do not reuse another channel's
    clamp here.
    """
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return 5
    if value == -1:
        return -1
    return min(30, max(2, value))


@dataclass(frozen=True)
class VideoRoute:
    """Resolved submission target. Superset of the legacy VideoProviderTarget."""

    provider: str
    model: str
    api_key: str
    base_url: str
    submit_timeout_seconds: int
    status_timeout_seconds: int
    channel: Literal["ark", "sd2", "task", "runninghub", "dashscope", "comfyui", "jusuanhub"] = "ark"
    model_type: str = "seedance"
    # "raw" = the new-api quirk: Authorization carries the sk-token verbatim,
    # WITHOUT a "Bearer " prefix.
    auth_scheme: Literal["bearer", "raw"] = "bearer"
    # Only meaningful on the ark channel: TokenSpace contents API vs the
    # BossIP public relay (`/v1/videos` with relay-managed material groups).
    wire_format: Literal["tokenspace_contents", "bossip_videos", "runninghub_v2", "dashscope_video", "comfyui_h3", "jusuanhub_v2"] = "tokenspace_contents"
    allow_submit: bool = True
    tls_ca_file: str | None = None
    comfy_workers: tuple[str, ...] = ()
    workbench: bool = False


def provider_route_fingerprint(route: Any) -> str:
    """Return a non-secret identity for the route that owns a provider task.

    Provider task ids are scoped to an endpoint/account, not just a model. A
    later config change must therefore not send an old id to today's route.
    The credential is hashed before it enters the canonical route document and
    that document is hashed again, so neither the API key nor its standalone
    digest is persisted in ``video_jobs.request_data``.
    """
    api_key_sha256 = hashlib.sha256(
        str(getattr(route, "api_key", "") or "").encode("utf-8")
    ).hexdigest()
    identity = {
        "provider": str(getattr(route, "provider", "") or "").strip(),
        "channel": str(getattr(route, "channel", "ark") or "ark").strip().lower(),
        "wire_format": str(
            getattr(route, "wire_format", "tokenspace_contents")
            or "tokenspace_contents"
        )
        .strip()
        .lower(),
        "base_url": str(getattr(route, "base_url", "") or "").strip().rstrip("/"),
        "auth_scheme": str(
            getattr(route, "auth_scheme", "bearer") or "bearer"
        )
        .strip()
        .lower(),
        "api_key_sha256": api_key_sha256,
    }
    canonical = json.dumps(
        identity,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "v1:" + hashlib.sha256(canonical).hexdigest()


def provider_route_mismatch(request_data: Any, route: Any) -> str | None:
    """Explain why ``route`` must not operate on a persisted provider task.

    New jobs carry a complete route fingerprint.  A legacy row without one is
    never safe to poll automatically: matching wire formats still do not prove
    that the endpoint or credential/account is the one that accepted the paid
    task.  Its stored wire is used only to make the quarantine reason useful.
    """
    snapshot = request_data if isinstance(request_data, dict) else {}
    if "provider_route_fingerprint" in snapshot:
        submitted = snapshot.get("provider_route_fingerprint")
        if not isinstance(submitted, str) or not submitted.strip():
            return "stored provider route fingerprint is invalid"
        if submitted.strip() != provider_route_fingerprint(route):
            return "stored provider route fingerprint differs from the current route"
        return None

    submitted_wire = str(
        snapshot.get("provider_wire_format") or "tokenspace_contents"
    ).strip().lower()
    current_wire = str(
        getattr(route, "wire_format", "tokenspace_contents")
        or "tokenspace_contents"
    ).strip().lower()
    if submitted_wire != current_wire:
        return (
            f"legacy submitted wire {submitted_wire!r} differs from current wire "
            f"{current_wire!r}"
        )
    return (
        f"legacy submitted wire {submitted_wire!r} has no complete provider "
        "route fingerprint"
    )


def auth_header(route: Any) -> str:
    key = route.api_key
    if getattr(route, "auth_scheme", "bearer") == "raw":
        return key
    return key if key.lower().startswith("bearer ") else f"Bearer {key}"


def _gateway_route(model: str, channel: str, model_type: str, config) -> VideoRoute:
    settings = config.video_generation
    provider_name = (settings.channel_providers or {}).get(channel, "")
    if not provider_name:
        raise RuntimeError(
            f"model '{model}' routes to the '{channel}' channel, but "
            f"video_generation.channel_providers has no '{channel}' entry — "
            "the channel is disabled"
        )
    provider = config.provider.get(provider_name)
    if not provider or not provider.api_key or not provider.base_url:
        raise RuntimeError(
            f"provider '{provider_name}' needs api_key and base_url for the "
            f"'{channel}' video channel"
        )
    return VideoRoute(
        provider=provider_name,
        model=model,
        api_key=provider.api_key,
        base_url=provider.base_url.rstrip("/"),
        submit_timeout_seconds=settings.submit_timeout_seconds,
        status_timeout_seconds=settings.status_timeout_seconds,
        channel=channel,  # type: ignore[arg-type]
        model_type=model_type,
        auth_scheme=(provider.options or {}).get("auth_scheme", "bearer"),
    )


def declared_model(model: str, config) -> Any | None:
    """The ``video_generation.models`` entry for this id, if declared."""
    for entry in getattr(config.video_generation, "models", None) or []:
        if entry.id == model:
            return entry
    return None


def selectable_video_models(settings) -> list[Any]:
    declared = settings.models or []
    allowed = set(settings.allowed_models or [])
    hidden = set(getattr(settings, "hidden_models", ()))
    return [
        model for model in declared
        if model.id not in hidden and (not allowed or model.id in allowed)
        and (model.channel != "runninghub" or getattr(settings, "runninghub_enabled", True))
    ]


def _require_submission_enabled(route: Any) -> None:
    if not getattr(route, "allow_submit", True):
        raise VideoRequestError("RunningHub 视频暂时停用，请从当前可用的视频档位中选择。")


def _declared_route(entry: Any, config) -> VideoRoute:
    """Build a route from a declared model, so adding one needs no release.

    Only the *binding* is declarative — channel, credential, limits. How each
    channel talks stays in this module's adapters, because that is the part a
    config schema cannot express.
    """
    settings = config.video_generation
    channel = entry.channel
    if channel == "ark":
        return _ark_route(entry.id, config, provider_name=entry.provider or settings.provider)
    model_type = {
        "runninghub": "runninghub_video", "task": WAN3_MODEL_TYPE,
        "dashscope": WAN3_MODEL_TYPE, "jusuanhub": "minimax_h3",
    }.get(channel, SD2_MODEL_TYPE)
    provider_name = entry.provider or (settings.channel_providers or {}).get(channel, "")
    if not provider_name:
        raise RuntimeError(
            f"model '{entry.id}' is declared on the '{channel}' channel, but no "
            f"credential is bound — set its `provider`, or add a "
            f"'{channel}' entry to video_generation.channel_providers"
        )
    provider = config.provider.get(provider_name)
    if channel == "comfyui":
        from video.providers.comfyui import configured_endpoint

        endpoint, token = configured_endpoint(provider)
        return VideoRoute(
            provider=provider_name, model=entry.id, api_key=token, base_url=endpoint,
            submit_timeout_seconds=settings.submit_timeout_seconds,
            status_timeout_seconds=settings.status_timeout_seconds,
            channel="comfyui", model_type="comfyui_h3", wire_format="comfyui_h3",
            tls_ca_file=provider.options.get("tls_ca_file"),
            comfy_workers=tuple(provider.options.get("workers", ())),
        )
    if not provider or not provider.api_key or not provider.base_url:
        raise RuntimeError(
            f"provider '{provider_name}' needs api_key and base_url for the "
            f"'{channel}' video channel"
        )
    return VideoRoute(
        provider=provider_name,
        model=entry.id,
        api_key=provider.api_key,
        base_url=provider.base_url.rstrip("/"),
        submit_timeout_seconds=settings.submit_timeout_seconds,
        status_timeout_seconds=settings.status_timeout_seconds,
        channel=channel,
        model_type=model_type,
        auth_scheme="bearer" if channel in ("runninghub", "dashscope", "jusuanhub") else (provider.options or {}).get("auth_scheme", "bearer"),
        wire_format={"runninghub": "runninghub_v2", "dashscope": "dashscope_video",
                     "jusuanhub": "jusuanhub_v2"}.get(channel, "tokenspace_contents"),
        allow_submit=channel != "runninghub" or getattr(settings, "runninghub_enabled", True),
    )


def resolve_route(model_override: str | None, config) -> VideoRoute:
    """Route a model name to its wire channel.

    A declared ``video_generation.models`` entry wins outright; without one the
    historical name-inference applies, so an existing deployment that declares
    nothing keeps behaving exactly as before.

    Order matters in the inference path: the wan3 check must run before any
    other family mapping so an explicit wan3 selection can never be swallowed
    by a broader rewrite.
    """
    settings = config.video_generation
    model = (model_override or settings.model).strip()
    if not model:
        raise RuntimeError("video_generation.model is empty")

    if model_override:
        allowed = settings.allowed_models or []
        if allowed and model_override not in allowed:
            raise RuntimeError(
                f"model '{model_override}' is not in video_generation.allowed_models"
            )

    declared = list(getattr(settings, "models", None) or [])
    entry = declared_model(model, config)
    if entry is not None:
        return _declared_route(entry, config)
    if declared:
        # Declarations are the whole list, not a set of hints. Falling back to
        # name inference here would let a near-miss id ("wan3.0" for a declared
        # "wan3.0-video") silently contradict the deployment and bill against a
        # channel it never enabled — observed in the browser, 2026-08-29.
        raise RuntimeError(
            f"model '{model}' is not declared in video_generation.models; "
            f"available: {', '.join(m.id for m in declared)}"
        )

    if is_wan3_model(model):
        return _gateway_route(
            canonicalize_wan3_model_name(model), "task", WAN3_MODEL_TYPE, config
        )
    if is_sd2_model(model):
        return _gateway_route(
            canonicalize_sd2_model_name(model), "sd2", SD2_MODEL_TYPE, config
        )

    return _ark_route(model, config, provider_name=settings.provider)


def _is_private_gateway_host(host: str) -> bool:
    """True for hosts that can only be reached from inside our network.

    Plain http is acceptable there: the hop never leaves the VPC, and the
    self-hosted gateway terminates no TLS on its container port.
    """
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith((".internal", ".local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def _ark_route(model: str, config, *, provider_name: str) -> VideoRoute:
    """The ark path — byte-identical to the historical _configured_target."""
    from urllib.parse import urlsplit

    settings = config.video_generation
    provider = config.provider.get(provider_name)
    api_key = (provider.api_key if provider else None) or relay_env(provider_name, "API_KEY")
    configured_base = (provider.base_url if provider else None) or relay_env(
        provider_name, "BASE_URL"
    )
    if not api_key:
        raise RuntimeError("BOSSIP_API_KEY is empty")
    base_url = configured_base.rstrip("/")
    host = (urlsplit(base_url).hostname or "").lower()
    # Public hosts must be https; a private-network gateway (our own new-api
    # on its VPC address) may be plain http. Either way, a docs page is not
    # an API origin.
    plain_http_ok = base_url.startswith("http://") and _is_private_gateway_host(host)
    if base_url.endswith(".html") or not (base_url.startswith("https://") or plain_http_ok):
        raise RuntimeError(
            "BOSSIP_BASE_URL must be an HTTPS API origin (for example "
            "https://openapi.bossipai.com.cn) or a plain-http private-network "
            "gateway (for example http://10.100.1.76:3000), not the documentation page"
        )
    options = (getattr(provider, "options", None) or {}) if provider else {}
    # The wire format is a property of the gateway, not of its hostname:
    # the same new-api answers on a public facade and on a VPC address.
    # Declare it in provider options; hostname inference only covers
    # deployments that never set it.
    declared_wire = str(options.get("wire_format") or "").strip().lower()
    if declared_wire:
        if declared_wire not in ("tokenspace_contents", "bossip_videos"):
            raise RuntimeError(
                f"provider '{provider_name}' options.wire_format must be "
                f"'bossip_videos' or 'tokenspace_contents', got {declared_wire!r}"
            )
        wire_format = declared_wire
    else:
        wire_format = "bossip_videos" if host == BOSSIP_RELAY_HOST else "tokenspace_contents"
    return VideoRoute(
        provider=provider_name,
        model=model,
        api_key=api_key,
        base_url=base_url,
        submit_timeout_seconds=settings.submit_timeout_seconds,
        status_timeout_seconds=settings.status_timeout_seconds,
        channel="ark",
        model_type="seedance",
        auth_scheme=options.get("auth_scheme", "bearer"),
        wire_format=wire_format,  # type: ignore[arg-type]
    )


# ── validation ──────────────────────────────────────────────────────────────

def _validate_declared(
    entry: Any,
    *,
    resolution: str,
    ratio: str = "",
    duration: int,
    has_video_ref: bool,
    has_image_ref: bool,
    roles: tuple[str, ...] = (),
) -> None:
    """Refuse what a declared model cannot do, before it costs anything.

    Gateways fail in two different ways and both are expensive. Some drop a
    parameter they do not understand, substitute their own default and bill
    for it, so the task comes back "successful" having ignored half the
    request; others reject it outright after the request has already been
    routed. The declared limits below are the only place either can be caught
    for free.
    """
    allowed = list(entry.resolutions or [])
    if resolution and allowed and resolution not in allowed:
        raise VideoRequestError(
            f"model {entry.id} supports {'/'.join(allowed)}; requested "
            f"{resolution} would be silently substituted upstream" + CAPABILITY_HINT
        )
    ratios = list(getattr(entry, "ratios", None) or [])
    if ratio and ratios and ratio not in ratios:
        raise VideoRequestError(
            f"model {entry.id} supports ratios {'/'.join(ratios)}; requested {ratio}" + CAPABILITY_HINT
        )
    span = getattr(entry, "duration_range", None)
    if duration == -1:
        if not getattr(entry, "supports_smart_duration", True):
            raise VideoRequestError(
                f"model {entry.id} needs an explicit duration; -1 smart duration is unsupported" + CAPABILITY_HINT
            )
    elif span is not None:
        low, high = span
        if not low <= duration <= high:
            raise VideoRequestError(
                f"model {entry.id} accepts {low}-{high}s; requested {duration}s" + CAPABILITY_HINT
            )
    cap = entry.max_duration_seconds
    if cap is not None and duration != -1 and duration > cap:
        raise VideoRequestError(f"model {entry.id} accepts at most {cap}s; requested {duration}s" + CAPABILITY_HINT)
    if has_video_ref and not entry.supports_reference_video:
        raise VideoRequestError(f"model {entry.id} does not accept video references" + CAPABILITY_HINT)
    if has_image_ref and not entry.supports_reference_image:
        raise VideoRequestError(f"model {entry.id} does not accept image references" + CAPABILITY_HINT)
    # A seed is deliberately NOT a refusal. Missing it costs reproducibility,
    # not content — the video is still the one that was asked for — whereas
    # refusing costs the whole generation. The caller is told it was dropped.
    # Frame roles and reference audio are different: those change what the
    # video *is*, so they stay refusals below.
    frame_roles = {"first_frame", "last_frame"}
    if frame_roles & set(roles) and not getattr(entry, "supports_first_last_frame", False):
        raise VideoRequestError(
            f"model {entry.id} does not accept first_frame/last_frame references" + CAPABILITY_HINT
        )
    if "reference_audio" in roles and not getattr(entry, "supports_reference_audio", False):
        raise VideoRequestError(f"model {entry.id} does not accept an audio reference" + CAPABILITY_HINT)


def validate_request(
    route: Any,
    *,
    resolution: str,
    ratio: str,
    duration: int,
    generate_audio: bool,
    input_mimes: list[str],
    declared: Any | None = None,
    roles: tuple[str, ...] = (),
    prompt: str | None = None,
    watermark: bool = False,
) -> None:
    _require_submission_enabled(route)
    channel = getattr(route, "channel", "ark")
    if channel == "comfyui":
        from video.providers.comfyui import extended_inputs, validate

        validate(resolution=resolution, ratio=ratio, duration=duration,
                 input_mimes=input_mimes, roles=roles, generate_audio=generate_audio,
                 prompt=prompt, watermark=watermark, direct=extended_inputs(route))
    if channel == "runninghub":
        from video.providers.runninghub import validate
        validate(route.model, resolution=resolution, ratio=ratio, duration=duration,
                 input_mimes=input_mimes, roles=roles, generate_audio=generate_audio,
                 prompt=prompt, watermark=watermark)
    has_video_ref = any(not mime.startswith("image/") for mime in input_mimes)
    if channel in ("comfyui", "jusuanhub"):
        has_video_ref = "reference_video" in roles
    if declared is not None and generate_audio and not getattr(
        declared, "supports_generated_audio", True
    ):
        raise VideoRequestError(
            f"model {declared.id} renders silent video; pass generate_audio=false "
            "for a b-roll shot, or pick a model that speaks"
        )
    if declared is not None:
        _validate_declared(
            declared,
            resolution=resolution,
            ratio=ratio,
            duration=duration,
            has_video_ref=has_video_ref,
            has_image_ref=any(mime.startswith("image/") for mime in input_mimes),
            roles=roles,
        )
    # first_frame / last_frame / reference_audio have no place to live in the
    # sd2 body (it carries bare image_url / extra_* lists with no role field).
    # Refuse instead of sending a reference the gateway will read as an
    # ordinary one: an undeclared role that silently becomes a plain reference
    # produces a paid take that ignores the continuity the caller asked for.
    # A model the registry does not describe skips every check above, so an
    # absurd duration would go straight to the provider and waste the submit.
    # This is the widest range any model on these channels honours (wan3's
    # 2-30); a declared model has already been checked against its own.
    if declared is None and duration != -1 and not 2 <= duration <= 30:
        raise VideoRequestError(
            f"{route.model} is not in video_generation.models, so only the "
            f"channel-wide 2-30s range can be checked; requested {duration}s. "
            "Declare the model to state its real limits."
        )

    if channel in ("runninghub", "comfyui"):
        return
    if channel == "dashscope":
        from video.providers.dashscope import validate
        validate(resolution=resolution, ratio=ratio, duration=duration,
                 input_mimes=input_mimes, roles=roles, prompt=prompt)
        return
    if channel == "jusuanhub":
        from video.providers.jusuanhub import validate

        validate(resolution=resolution, ratio=ratio, duration=duration, generate_audio=generate_audio,
                 watermark=watermark, input_mimes=input_mimes, roles=roles, prompt=prompt)
        return
    if channel == "sd2" and sd2_native_resolution(route.model) is not None:
        # Only the name-encoded tiers are stuck with the flat body. Everything
        # else on this channel reaches the task adaptor through `metadata`,
        # where content[] carries an explicit role.
        unsupported = {"first_frame", "last_frame", "reference_audio"} & set(roles)
        if unsupported:
            raise VideoRequestError(
                f"model {route.model} takes references as a flat list and cannot "
                f"express the {'/'.join(sorted(unsupported))} role; use a model "
                "that accepts frame roles"
            )
    if channel == "sd2":
        if _wire_shape(route, declared) == "size":
            _validate_size_shape(resolution, ratio)
            if has_video_ref:
                raise VideoRequestError("the size adapter cannot send video/audio references; use image references" + CAPABILITY_HINT)
        native = sd2_native_resolution(route.model)
        if native and resolution and resolution != native:
            raise VideoRequestError(
                f"model {route.model} generates {native} natively; requested "
                f"{resolution} would be silently ignored — pick the matching model tier"
            )
        if has_video_ref and canonicalize_sd2_model_name(route.model) == "video-sd-720p-proⅠ":
            # Upstream drops extra_videos for this tier without erroring; the
            # task then succeeds with output unrelated to the reference.
            raise VideoRequestError(
                "video-sd-720p-proⅠ silently discards video references upstream; "
                "use video-sd-1080p-pro for video-referenced segments"
            )
        return
    if channel == "task" and getattr(route, "model_type", "") == WAN3_MODEL_TYPE:
        if ratio == "21:9":
            raise VideoRequestError("wan3.0 does not support the 21:9 ratio")
        if duration != -1 and not 2 <= duration <= 30:
            raise VideoRequestError("wan3.0 duration must be -1 (smart) or 2-30 seconds")
        return
    # ark / Seedance rules (unchanged from the historical validator).
    lowered = route.model.lower()
    # A declared model states its own resolutions, and _validate_declared has
    # already checked them. Naming one model here predates the registry and
    # made every model added since unable to offer 1080p.
    if declared is None and resolution == "1080p" and route.model != "doubao-seedance-2-0-260128":
        raise VideoRequestError("1080p is supported only by doubao-seedance-2-0-260128")
    if "2-5" in lowered:
        # Seedance 2.5 (doubao-seedance-2-5-260628): duration -1 is the
        # documented default (model picks within [4, 30]); explicit 4-30.
        if duration != -1 and not 4 <= duration <= 30:
            raise VideoRequestError("Seedance 2.5 duration must be -1 or 4-30 seconds")
    elif duration != -1 and not 4 <= duration <= 15:
        raise VideoRequestError("Seedance 2.0 duration must be -1 or 4-15 seconds")
    if "fast" in lowered and generate_audio:
        raise VideoRequestError(
            f"{route.model} renders silent video; pass generate_audio=false for a "
            "b-roll shot, or pick a standard tier for anything spoken"
        )


# ── payload building ────────────────────────────────────────────────────────

#: Placeholder the relay's multi-material path binds to `images[i]`.
_IMAGE_FILE_REF = re.compile(r"@image_file_(\d+)")


def _with_image_file_refs(prompt: str, count: int) -> str:
    """Ensure every supplied image is named in the prompt.

    The relay binds `images[i]` to an `@image_file_{i+1}` mention; an image
    the prompt never mentions is simply not used, which is exactly the
    "reference ignored, task succeeds" failure this module exists to prevent.
    A caller that already wrote the placeholders keeps its own wording.
    """
    if count <= 0:
        return prompt
    mentioned = {int(n) for n in _IMAGE_FILE_REF.findall(prompt)}
    missing = [index for index in range(1, count + 1) if index not in mentioned]
    if not missing:
        return prompt
    lead = "，".join(f"@image_file_{index}" for index in missing)
    return (
        f"{lead} 是本片参考素材，保持其中人物的五官、脸型、发型与服装完全一致。\n"
        f"{prompt}"
    )


#: Portrait/landscape pixel pairs per resolution tier, for adaptors that take
#: a `WxH` string rather than a tier name.
#: Short/long pixel pair per tier name. Includes the tiers only MiniMax uses
#: (512p, 2k) so a model's own vocabulary survives the trip: its adaptor reads
#: the numbers back out of the string, so an unmapped tier would silently
#: become the default one.
_SIZE_BY_RESOLUTION = {
    "480p": (480, 854),
    "512p": (512, 912),
    "720p": (720, 1280),
    "768p": (768, 1344),
    "1080p": (1080, 1920),
    "2k": (1440, 2560),
}


def _size_shaped_body(
    route: Any,
    *,
    prompt: str,
    refs: list[dict[str, str]],
    resolution: str,
    ratio: str,
    duration: int,
) -> dict[str, Any]:
    """A `WxH` top-level `size`, which the adaptor parses into its own tiers."""
    _validate_size_shape(resolution, ratio)
    short, long = _SIZE_BY_RESOLUTION.get(resolution, _SIZE_BY_RESOLUTION["720p"])
    portrait = ratio in ("9:16", "3:4") or not ratio
    width, height = (short, long) if portrait else (long, short)

    body: dict[str, Any] = {
        "model": route.model,
        "prompt": prompt,
        "size": f"{width}x{height}",
    }
    if duration != -1:
        body["duration"] = duration
    images = [ref["url"] for ref in refs if ref["kind"] == "image"]
    if images:
        body["images"] = images
        body["prompt"] = _with_image_file_refs(prompt, len(images))
    return body


def _task_shaped_body(
    route: Any,
    *,
    prompt: str,
    refs: list[dict[str, str]],
    resolution: str,
    ratio: str,
    duration: int,
    generate_audio: bool,
    watermark: bool,
    seed: int | None,
) -> dict[str, Any]:
    """The `metadata`-carried shape the gateway's task adaptor actually reads.

    Its requestPayload has Resolution, Ratio, Duration, Seed, GenerateAudio and
    Content[] — every one of them unmarshalled from `metadata`, never from the
    top level, where the video DTO has no field to hold them.

    Images additionally travel top-level as `images`: the adaptor appends those
    to Content[] itself before merging metadata, which is why that one field
    worked while `image_url` did not.
    """
    metadata: dict[str, Any] = {
        "resolution": resolution,
        "generate_audio": generate_audio,
        "watermark": watermark,
    }
    if ratio and ratio != "adaptive":
        metadata["ratio"] = ratio
    if duration != -1:
        metadata["duration"] = duration
    if seed is not None:
        metadata["seed"] = seed

    content = [
        {
            "type": f"{ref['kind']}_url",
            f"{ref['kind']}_url": {"url": ref["url"]},
            "role": ref.get("role") or f"reference_{ref['kind']}",
        }
        for ref in refs
    ]
    if content:
        metadata["content"] = content

    body: dict[str, Any] = {"model": route.model, "prompt": prompt, "metadata": metadata}
    images = [ref["url"] for ref in refs if ref["kind"] == "image"]
    if images:
        body["images"] = images
        body["prompt"] = _with_image_file_refs(prompt, len(images))
    return body


def build_payload(
    route: Any,
    *,
    prompt: str,
    refs: list[dict[str, str]],
    resolution: str,
    ratio: str,
    duration: int,
    generate_audio: bool,
    watermark: bool,
    seed: int | None = None,
    declared: Any | None = None,
    h3_profile: str | None = None,
    poster_motion_region: list[float] | None = None,
) -> tuple[str, dict[str, Any]]:
    """(url_path, json_body) for the gateway channels.

    ``declared`` carries the model's wire_shape. Which body a channel reads is
    a property of the gateway adaptor behind it, not of the model name, and
    the three shapes are mutually unreadable: a resolution sent in the wrong
    place is accepted and ignored (or, on MiniMax, rejected outright).

    ``refs`` items: {"kind": "image"|"video", "url": public_url, "role": role}.
    The ark channel builds its contents payload in video/providers/ark.py.
    """
    channel = getattr(route, "channel", "ark")
    if channel == "comfyui":
        from video.providers.comfyui import build_payload as build_comfyui_payload, extended_inputs

        return build_comfyui_payload(prompt=prompt, refs=refs, resolution=resolution, ratio=ratio,
                                     duration=duration, generate_audio=generate_audio, watermark=watermark, seed=seed,
                                     h3_profile=h3_profile, direct=extended_inputs(route),
                                     poster_motion_region=poster_motion_region)
    if channel == "dashscope":
        from video.providers.dashscope import build_payload as build_dashscope_payload
        return build_dashscope_payload(route, prompt=prompt, refs=refs, resolution=resolution,
                                       ratio=ratio, duration=duration, generate_audio=generate_audio,
                                       watermark=watermark, seed=seed)
    if channel == "jusuanhub":
        from video.providers.jusuanhub import build_payload as build_jusuanhub_payload

        return build_jusuanhub_payload(prompt=prompt, refs=refs, resolution=resolution, ratio=ratio,
                                       duration=duration, generate_audio=generate_audio, watermark=watermark)
    if channel == "runninghub":
        from video.providers.runninghub import build_payload as build_runninghub_payload
        return build_runninghub_payload(route, prompt=prompt, refs=refs, resolution=resolution,
                                        ratio=ratio, duration=duration, generate_audio=generate_audio,
                                        watermark=watermark)
    if channel == "sd2":
        native = sd2_native_resolution(route.model)
        shape = _wire_shape(route, declared)
        if shape == "size":
            # The adaptor parses its own resolution tiers out of a WxH string
            # and rejects the request outright without one — measured: sending
            # `resolution` instead returned "文生视频 ratio 不能为空".
            return "/v1/videos", _size_shaped_body(
                route, prompt=prompt, refs=refs, resolution=resolution,
                ratio=ratio, duration=duration,
            )
        if shape == "metadata" or (shape is None and native is None):
            # Not a name-encoded tier, so this model reaches the gateway's task
            # adaptor, whose requestPayload reads resolution / ratio / seed /
            # generate_audio / content[] **only out of `metadata`**. The
            # top-level video DTO has no field for any of them, and Go drops
            # unknown keys silently — measured 2026-09-01, asking for 720p/9:16
            # at the top level returned 1920x1080, the upstream default, while
            # the same values under `metadata` returned 720x1280 exactly.
            return "/v1/videos", _task_shaped_body(
                route, prompt=prompt, refs=refs, resolution=resolution,
                ratio=ratio, duration=duration, generate_audio=generate_audio,
                watermark=watermark, seed=seed,
            )

        body: dict[str, Any] = {
            "model": canonicalize_sd2_model_name(route.model),
            "prompt": prompt,
            "resolution": native,
        }
        if ratio and ratio != "adaptive":
            body["ratio"] = ratio
        # Send whatever explicit duration survived validation. The old 4-15
        # clamp was Seedance's range applied to every sd2 model, which silently
        # dropped a legal wan3 duration (2-30) and billed for the default.
        if duration != -1:
            body["duration"] = duration
        if seed is not None:
            body["seed"] = seed
        images = [ref["url"] for ref in refs if ref["kind"] == "image"]
        videos = [ref["url"] for ref in refs if ref["kind"] == "video"]
        if images:
            if is_wan3_model(route.model):
                # Measured 2026-09-01: wan3 behind this relay ignores
                # image_url outright — five variants each produced a
                # different person. `images` plus an @image_file_N mention in
                # the prompt is the documented multi-material path, and it is
                # the one that actually locks the face. Seedance accepts
                # either, so only wan3 is special-cased.
                body["images"] = images
                body["prompt"] = _with_image_file_refs(prompt, len(images))
            else:
                body["image_url"] = images[0]
                if images[1:]:
                    body["extra_images"] = images[1:]
        if videos:
            body["extra_videos"] = videos
        return "/v1/videos", body

    if channel == "task":
        is_wan3 = getattr(route, "model_type", "") == WAN3_MODEL_TYPE
        # All references go into metadata.content[] with mandatory roles —
        # the task-channel payload has no top-level images field, so a bare
        # image would be dropped at the gateway.
        content = []
        for ref in refs:
            if ref["kind"] == "image":
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": ref["url"]},
                        "role": ref.get("role") or "reference_image",
                    }
                )
            else:
                content.append(
                    {
                        "type": "video_url",
                        "video_url": {"url": ref["url"]},
                        "role": ref.get("role") or "reference_video",
                    }
                )
        metadata: dict[str, Any] = {
            "resolution": map_wan3_resolution(resolution) if is_wan3 else resolution,
            "ratio": ratio,
            "duration": clamp_wan3_duration(duration) if is_wan3 else duration,
            "generate_audio": generate_audio,
            "watermark": watermark,
        }
        if seed is not None:
            metadata["seed"] = seed
        if content:
            metadata["content"] = content
        body = {
            "model": canonicalize_wan3_model_name(route.model) if is_wan3 else route.model,
            "prompt": prompt,
            "metadata": metadata,
        }
        return "/v1/video/generations", body

    raise RuntimeError(f"build_payload does not handle the '{channel}' channel")


# ── HTTP + status normalization ─────────────────────────────────────────────

async def submit(route: Any, path: str, body: dict[str, Any], *,
                 purpose: str = "video_generation", before_post=None,
                 idempotency_key: str | None = None) -> dict[str, Any]:
    _require_submission_enabled(route)
    import httpx
    from trajectory.capture import capture_service_dispatch, capture_http_response

    channel = getattr(route, "channel", "ark")
    if channel == "comfyui":
        from video.providers.comfyui import submit as submit_comfyui

        if before_post is not None:
            return await submit_comfyui(route, body, before_post=before_post)
        return await submit_comfyui(route, body)
    headers = {"Authorization": auth_header(route), "Content-Type": "application/json"}
    if channel == "dashscope":
        headers["X-DashScope-Async"] = "enable"
    if channel == "jusuanhub":
        if not idempotency_key:
            raise VideoRequestError("星海云视频提交需要稳定的幂等键。")
        headers["Idempotency-Key"] = idempotency_key
    async with capture_service_dispatch(purpose=purpose, provider=route.provider,
            model=str(body.get("model") or route.model), operation="POST " + path,
            body=body, profile=purpose) as capture:
        async with httpx.AsyncClient(timeout=route.submit_timeout_seconds,
                follow_redirects=channel not in ("runninghub", "dashscope", "jusuanhub")) as client:
            response = await client.post(f"{route.base_url}{path}",
                headers=headers, json=body)
        try:
            data = await capture_http_response(capture, response)
        except ValueError:
            # A refusal page (HTML, plain text) still classifies by its status.
            if response.status_code not in (200, 201, 202):
                response.raise_for_status()
            raise
        if response.status_code not in (200, 201, 202):
            response.raise_for_status()
        if getattr(route, "channel", "ark") == "runninghub":
            from video.providers.runninghub import SubmissionRejected, has_error, task_id
            if not isinstance(data, dict):
                raise RuntimeError("RunningHub returned an invalid submission response; do not resubmit")
            if has_error(data) and not task_id(data):
                raise SubmissionRejected(data)
        if channel == "task" and isinstance(data.get("data"), dict):
            return {**data, **data["data"]}
        return data


def extract_task_id(route: Any, raw: dict[str, Any]) -> str:
    if getattr(route, "channel", "ark") == "dashscope":
        from video.providers.dashscope import output
        task_id = str(output(raw).get("task_id") or "")
    elif getattr(route, "channel", "ark") == "runninghub":
        from video.providers.runninghub import task_id as runninghub_task_id
        task_id = runninghub_task_id(raw)
    elif getattr(route, "channel", "ark") == "jusuanhub":
        task_id = raw.get("task_id") if isinstance(raw, dict) else None
    elif getattr(route, "channel", "ark") == "sd2":
        # ONLY the `id` field (task_ prefix). `task_id` is overwritten by
        # upstream on later responses; polling it returns task_not_exist.
        task_id = str(raw.get("id") or "")
    else:
        task_id = str(raw.get("id") or raw.get("task_id") or "")
    if not isinstance(task_id, str) or not task_id.strip():
        raise RuntimeError("video provider response did not include a task id")
    return task_id


def _unwrap_task_envelope(raw: dict[str, Any]) -> dict[str, Any]:
    data = raw.get("data")
    return data if isinstance(data, dict) else raw


async def status(route: Any, task_id: str, *, operation: str = "video_status") -> dict[str, Any]:
    import httpx

    channel = getattr(route, "channel", "ark")
    if channel == "comfyui":
        from video.providers.comfyui import status as status_comfyui

        return await status_comfyui(route, task_id)
    path = f"/v1/videos/{task_id}" if channel == "sd2" else f"/v1/video/generations/{task_id}"
    if channel == "dashscope":
        from urllib.parse import quote
        path = f"/api/v1/tasks/{quote(task_id, safe='')}"
    elif channel == "jusuanhub":
        from video.providers.jusuanhub import query_path

        path = query_path(task_id)
    async with httpx.AsyncClient(
        timeout=route.status_timeout_seconds, follow_redirects=channel not in ("runninghub", "dashscope", "jusuanhub")
    ) as client:
        if channel == "runninghub":
            response = await client.post(f"{route.base_url}/openapi/v2/query",
                headers={"Authorization": auth_header(route)}, json={"taskId": str(task_id)})
        else:
            response = await client.get(
                f"{route.base_url}{path}", headers={"Authorization": auth_header(route)}
            )
    response.raise_for_status()
    raw = response.json()
    from trajectory.capture import observe_service_response
    await observe_service_response(raw, operation=operation)
    if channel == "runninghub":
        from video.providers.runninghub import has_error, error_message
        if not isinstance(raw, dict):
            raise RuntimeError("RunningHub returned an invalid query response")
        if has_error(raw) and str(raw.get("status", "")).upper() not in {"FAILED", "FAILURE", "ERROR"}:
            raise VideoRequestError(error_message(raw, "图片" if operation == "image_status" else "视频"))
    if channel == "jusuanhub":
        from video.providers.jusuanhub import query_task

        return query_task(raw, task_id)
    return _unwrap_task_envelope(raw) if channel == "task" else raw


def normalize_state(route: Any, data: dict[str, Any]) -> str:
    channel = getattr(route, "channel", "ark")
    if channel == "dashscope":
        from video.providers.dashscope import state
        return state(data)
    if channel == "runninghub":
        from video.providers.runninghub import state
        return state(data)
    value = str(data.get("status") or "")
    if channel in ("sd2", "jusuanhub"):
        state = {
            "queued": "queued",
            "pending": "queued",
            "completed": "completed",
            "succeeded": "completed",
            "success": "completed",
            "failed": "failed",
            "error": "failed",
            "cancelled": "cancelled",
            "canceled": "cancelled",
        }.get(value.lower(), "in_progress")
        # Completed-but-no-URL: upstream flips status before the URL lands;
        # keep polling instead of finalizing an empty result.
        if state == "completed" and not result_video_url(route, data):
            return "in_progress"
        return state
    if channel == "task":
        return {
            "QUEUED": "queued",
            "IN_PROGRESS": "in_progress",
            "SUCCESS": "completed",
            "FAILURE": "failed",
            "FAILED": "failed",
        }.get(value.upper(), "in_progress")
    # ark
    return {
        "queued": "queued",
        "pending": "queued",
        "running": "in_progress",
        "in_progress": "in_progress",
        "succeeded": "completed",
        "success": "completed",
        "completed": "completed",
        "failed": "failed",
        "failure": "failed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }.get(value.lower(), "in_progress")


def result_video_url(route: Any, data: dict[str, Any]) -> str:
    channel = getattr(route, "channel", "ark")
    if channel == "jusuanhub":
        from video.providers.jusuanhub import result_url

        return result_url(data, route.base_url)
    if channel == "comfyui":
        return str(data.get("video_url") or "")
    if channel == "dashscope":
        from video.providers.dashscope import output
        return str(output(data).get("video_url") or "")
    if channel == "runninghub":
        from video.providers.runninghub import result_url
        return result_url(data)
    if channel == "sd2":
        for candidate in (
            data.get("video_url"),
            data.get("url"),
            data.get("download_url"),
            # Observed on the BossIP relay (2026-08-29): a completed
            # `GET /v1/videos/{id}` carries the OSS link under `metadata.url`
            # and nowhere else, so omitting it finalizes to "completed without
            # a video URL" after the generation has already been paid for.
            (data.get("metadata") or {}).get("url") if isinstance(data.get("metadata"), dict) else None,
            (data.get("result") or {}).get("video_url") if isinstance(data.get("result"), dict) else None,
            (data.get("result") or {}).get("url") if isinstance(data.get("result"), dict) else None,
            (data.get("data") or {}).get("video_url") if isinstance(data.get("data"), dict) else None,
            (data.get("data") or {}).get("url") if isinstance(data.get("data"), dict) else None,
        ):
            if candidate:
                return str(candidate)
        return ""
    if channel == "task":
        return str(data.get("result_url") or "")
    content = data.get("content") or {}
    if not isinstance(content, dict):
        return ""
    return str(content.get("video_url") or content.get("url") or "")


def failure_detail(route: Any, data: dict[str, Any]) -> str:
    if getattr(route, "channel", "ark") == "jusuanhub":
        from video.providers.jusuanhub import failure_detail as jusuanhub_failure

        return jusuanhub_failure(data)
    if getattr(route, "channel", "ark") == "dashscope":
        from video.providers.dashscope import failure_detail as dashscope_failure
        return dashscope_failure(data)
    if getattr(route, "channel", "ark") == "runninghub":
        from video.providers.runninghub import error_message
        return error_message(data)
    if getattr(route, "channel", "ark") == "task":
        return str(data.get("fail_reason") or data.get("message") or "")
    detail = data.get("error")
    if isinstance(detail, dict):
        return str(detail.get("message") or "")
    return str(detail or "")


# ── content-addressed prompt hash ───────────────────────────────────────────

def compute_prompt_hash(
    *,
    prompt: str,
    model_type: str,
    model_name: str,
    duration: int,
    ratio: str,
    resolution: str,
    inputs: list[dict[str, Any]] | None,
    extra_params: dict[str, Any] | None,
) -> str:
    """Content fingerprint over everything that shapes the output.

    Excludes user/session/trace/time; the caller enforces ownership when
    checking in-flight duplicates. INCLUDES inputs and extra_params — same prompt
    with a different reference image, or generate_audio true vs false, must
    never collide (both were real false-hit bugs in the reference system).
    Inputs are identified by content digest ("etag:size"), not per-user asset
    ids. Equal fingerprints do not authorize reusing a completed video for a new take.

    A person reference is an ordinary image input. Its content digest already
    participates in this key, while provider-side materialization is owned by
    the configured relay and does not change the logical generation request.
    """
    payload = {
        "prompt": prompt,
        "modelType": model_type,
        "modelName": model_name,
        "durationSec": duration,
        "ratio": ratio,
        "resolution": resolution,
        "inputs": inputs or None,
        "extraParams": extra_params or None,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
