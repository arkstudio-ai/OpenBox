"""Resolve the wire adapter and recorded route of an owned video generation."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Protocol

from video.providers import ark, router
from video.providers.router import VideoRoute


class GenerationAdapter(Protocol):
    """Wire operations for one paid task. Callers own claims, retries and asset delivery."""

    def build_payload(self, route, *, prompt, refs, resolution, ratio, duration,
                      generate_audio, watermark, seed=None, declared=None, **options) -> tuple[str, dict]: ...
    async def submit(self, route, path: str, body: dict, *, before_post=None) -> dict: ...
    def extract_task_id(self, route, raw: dict) -> str: ...
    async def status(self, route, task_id: str) -> dict: ...
    def normalize_state(self, route, data: dict) -> str: ...
    def result_video_url(self, route, data: dict) -> str: ...


# Gateway channels share the transport, with wire-specific payloads and parsers in router.
_ADAPTERS: dict[str, GenerationAdapter] = {
    "ark": ark, "sd2": router, "task": router, "runninghub": router, "dashscope": router, "comfyui": router,
}


def adapter_for(route) -> GenerationAdapter:
    channel = getattr(route, "channel", "ark")
    try:
        return _ADAPTERS[channel]
    except KeyError:
        raise ValueError(f"Unknown video generation channel: {channel}") from None


def configured_target(model_override: str | None = None) -> tuple[VideoRoute, object]:
    """Resolve the submission route (channel + credentials) for a model.

    Routing lives in video/providers/router.py; the ark relay
    configuration resolves exactly as before.
    """
    from core.config import get_config
    from video.providers.router import resolve_route

    config = get_config()
    return resolve_route(model_override, config), config.video_generation


def route_for_job(job):
    """Resolve the persisted model and worker, then verify its recorded wire identity."""
    from video.providers.comfy_pool import owner
    from video.providers.router import provider_route_mismatch

    target, settings = configured_target(job.model or None)
    target = owner(target, job.request_data)
    if job.provider_task_id and provider_route_mismatch(job.request_data, target):
        snapshot = job.request_data if isinstance(job.request_data, dict) else {}
        if "provider_route_fingerprint" not in snapshot:
            return target, settings, "legacy_provider_route_unverifiable"
        fingerprint = snapshot["provider_route_fingerprint"]
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            return target, settings, "provider_route_identity_invalid"
        return target, settings, "provider_route_changed_since_submission"
    return target, settings, None


def build_request(target, **options):
    from core.config import get_config

    return adapter_for(target).build_payload(target, declared=router.declared_model(target.model, get_config()),
                                             **options)


async def dispatch(target, path, payload, *, before_post=None):
    adapter = adapter_for(target)
    if before_post is not None:
        return await adapter.submit(target, path, payload, before_post=before_post)
    return await adapter.submit(target, path, payload)


async def provider_status(target, task_id):
    return await adapter_for(target).status(target, task_id)


async def provider_cancel(target, task_id):
    # Gateway wire formats without upstream cancellation only cancel the local job.
    cancel = getattr(adapter_for(target), "cancel", None)
    if cancel is not None:
        await cancel(target, task_id)


def provider_state(data, route=None):
    return adapter_for(route).normalize_state(route, data)


def provider_video_url(data, route=None):
    return adapter_for(route).result_video_url(route, data)


async def job_provider_status(target, job):
    data = await provider_status(target, job.provider_task_id)
    if data.get("comfy_unseen"):
        at = job.started_at or job.created_at
        if at and (datetime.now(timezone.utc) - at.replace(tzinfo=at.tzinfo or timezone.utc)).total_seconds() > 120:
            return {**data, "status": "failed", "error": "执行机队列及历史均没有此编号。请核对服务器记录后决定是否重新提交。"}
    return data


def provider_failure(target, data: dict, state: str, result_data: dict | None) -> dict:
    from video.providers.router import failure_detail
    from video.providers.runninghub import INPUT_DOWNLOAD_FAILED, terminal_input_download_failure

    detail = data.get("error")
    message = failure_detail(target, data) or str(detail or state)
    values = {"error": message[:1000], "completed_at": datetime.now(timezone.utc)}
    if (getattr(target, "channel", "ark") == "runninghub" and state == "failed"
            and terminal_input_download_failure(data)):
        values["result_data"] = {**(result_data or {}), "failure_code": INPUT_DOWNLOAD_FAILED}
    return values


def is_transport_failure(exc: Exception) -> bool:
    """True when the request never got a reply — DNS, connect, or timeout.

    These carry the host we dialled at most, which is our own configuration,
    so their text is safe to show. Anything that did get a response is not
    one of these and stays scrubbed.
    """
    import httpx

    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.ReadTimeout, httpx.WriteTimeout,
                            httpx.PoolTimeout, httpx.NetworkError))


def public_error(exc: Exception) -> str:
    """Return a stable user-visible diagnostic without provider bodies/URLs.

    HTTP response bodies can echo prompts, signed object URLs or credentials;
    request exception strings commonly include the full URL. Detailed failures
    stay in provider-side correlation logs, while persisted job state carries
    only the class/status needed for recovery and support.
    """
    if getattr(exc, "public_message", False):
        return str(exc)[:500]
    response = getattr(exc, "response", None)
    if response is not None:
        reason = str(getattr(response, "reason_phrase", "") or "request failed")
        return f"HTTP {response.status_code}: {reason}"[:200]
    if is_transport_failure(exc):
        # This helper is shared by submit and poll. A lost submit response does
        # not establish a remote task identity or promise automatic recovery.
        return (
            "could not reach the video provider (network or proxy). Check the "
            "recorded submission outcome and provider task identity; do not resubmit "
            "while the outcome is unknown."
        )
    return f"{exc.__class__.__name__}: operation failed"
