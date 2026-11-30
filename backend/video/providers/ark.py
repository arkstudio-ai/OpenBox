"""Volcano-Ark contents and BossIP relay wire adapter."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from video.providers.router import VideoRoute as VideoProviderTarget

_BOSSIP_RELAY_MODELS = {
    "480p": "seedance-2.0-480-fastⅠ",
    "720p": "video-sd-720p-proⅠ",
    "1080p": "video-sd-1080p-pro",
}


def auth_header(key: str) -> str:
    return key if key.lower().startswith("bearer ") else f"Bearer {key}"


def _content_url(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("url") or "").strip()
    return ""


def _relay_metadata_payload(
    target: VideoProviderTarget, payload: dict[str, Any]
) -> dict[str, Any]:
    """The metadata-carried shape, built from a TokenSpace contents payload.

    The gateway's task adaptors read resolution, ratio, duration, seed,
    generate_audio and content[] out of `metadata` and nowhere else. Images
    additionally ride top-level as `images`, which the adaptor appends to
    content[] before merging metadata — the one field that works flat.
    """
    content = list(payload.get("content") or [])
    prompt = " ".join(
        str(item.get("text") or "") for item in content if item.get("type") == "text"
    ).strip()
    if not prompt:
        raise RuntimeError("relay video request requires a prompt")

    media = [item for item in content if item.get("type") != "text"]
    metadata: dict[str, Any] = {"resolution": str(payload.get("resolution") or "").lower()}
    ratio = str(payload.get("ratio") or "").strip()
    if ratio and ratio != "adaptive":
        metadata["ratio"] = ratio
    duration = payload.get("duration")
    if isinstance(duration, int) and duration != -1:
        metadata["duration"] = duration
    for option in ("generate_audio", "watermark", "seed"):
        if option in payload:
            metadata[option] = payload[option]
    if media:
        metadata["content"] = media

    body: dict[str, Any] = {
        "model": target.model.strip(),
        "prompt": prompt,
        "metadata": metadata,
    }
    images = [
        _content_url(item.get("image_url"))
        for item in media
        if item.get("type") == "image_url"
    ]
    images = [url for url in images if url]
    if images:
        body["images"] = images
    return body


def bossip_video_payload(target: VideoProviderTarget, payload: dict[str, Any]) -> dict[str, Any]:
    """Translate TokenSpace contents format to BossIP's public `/v1/videos` shape.

    The relay deliberately owns material-library upload under its own upstream
    account. OpenBox therefore gives it short-lived OSS URLs instead of
    account-scoped TokenSpace ``asset://`` identifiers.
    """
    resolution = str(payload.get("resolution") or "").lower()

    # A model the relay routes under its own id keeps that id and takes the
    # metadata shape, which is what its channel adaptor actually reads.
    # Rewriting it to one of the three name-encoded sd2 tiers below was a
    # workaround from before those models were declared, and it cost the
    # caller its resolution: measured 2026-09-01, 480p/9:16 flattened to the
    # top level came back 1280x720, while the same values under `metadata`
    # came back 496x864.
    from core.config import get_config as _cfg
    from video.providers import router as _vp

    declared = _vp.declared_model(target.model, _cfg())
    if declared is not None and getattr(declared, "wire_shape", "flat") == "metadata":
        return _relay_metadata_payload(target, payload)

    if resolution not in _BOSSIP_RELAY_MODELS:
        raise RuntimeError(f"BossIP relay does not support resolution: {resolution}")

    configured_model = target.model.strip()
    model = (
        configured_model
        if configured_model in _BOSSIP_RELAY_MODELS.values()
        else _BOSSIP_RELAY_MODELS[resolution]
    )
    native_resolution = next(
        key for key, candidate in _BOSSIP_RELAY_MODELS.items() if candidate == model
    )
    if native_resolution != resolution:
        raise RuntimeError(
            f"BossIP relay model {model} requires {native_resolution}, not {resolution}"
        )
    if resolution == "480p" and payload.get("generate_audio") is True:
        raise RuntimeError(
            "BossIP relay 480p compatibility model does not support generated audio; use 720p or 1080p"
        )

    prompt = ""
    images: list[str] = []
    videos: list[str] = []
    for item in payload.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind == "text" and not prompt:
            prompt = str(item.get("text") or "").strip()
        elif kind == "image_url":
            url = _content_url(item.get("image_url"))
            if url:
                images.append(url)
        elif kind == "video_url":
            url = _content_url(item.get("video_url"))
            if url:
                videos.append(url)
    if not prompt:
        raise RuntimeError("BossIP relay video request requires a prompt")

    body: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "resolution": resolution,
    }
    duration = payload.get("duration")
    if isinstance(duration, int) and 4 <= duration <= 15:
        body["duration"] = duration
    ratio = str(payload.get("ratio") or "").strip()
    if ratio and ratio != "adaptive":
        body["ratio"] = ratio
    for option in ("generate_audio", "watermark", "return_last_frame", "seed"):
        if option in payload:
            body[option] = payload[option]
    if images:
        body["image_url"] = images[0]
        if len(images) > 1:
            body["extra_images"] = images[1:]
    if videos:
        body["extra_videos"] = videos
    return body


def _ark_reference_content(refs: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [
        {
            "type": f"{ref['kind']}_url",
            f"{ref['kind']}_url": {"url": ref["url"]},
            "role": ref["role"],
        }
        for ref in refs
    ]


def build_payload(route, *, prompt, refs, resolution, ratio, duration, generate_audio, watermark,
                  seed=None, declared=None, **options):
    content = [{"type": "text", "text": prompt}, *_ark_reference_content(refs)]
    payload = {"model": route.model, "content": content, "resolution": resolution, "ratio": ratio,
               "duration": duration, "generate_audio": generate_audio, "watermark": watermark}
    if seed is not None:
        payload["seed"] = seed
    return submit_path(route), payload


def submit_path(route) -> str:
    return "/v1/videos" if route.wire_format == "bossip_videos" else "/api/v3/contents/generations/tasks"


async def submit(target: VideoProviderTarget, path: str, payload: dict[str, Any], *,
                 before_post=None, idempotency_key=None) -> dict[str, Any]:
    import httpx
    from trajectory.capture import capture_service_dispatch, capture_http_response

    relay = target.wire_format == "bossip_videos"
    request_payload = bossip_video_payload(target, payload) if relay else payload
    async with capture_service_dispatch(purpose="video_generation", provider=target.provider,
            model=str(request_payload.get("model") or target.model), operation="POST " + path,
            body=request_payload, profile="video_generation") as capture:
        async with httpx.AsyncClient(timeout=target.submit_timeout_seconds, follow_redirects=True) as client:
            response = await client.post(
                f"{target.base_url}{path}",
                headers={"Authorization": auth_header(target.api_key), "Content-Type": "application/json"},
                json=request_payload,
            )
        try:
            data = await capture_http_response(capture, response)
        except ValueError:
            # A refusal page (HTML, plain text) still classifies by its status.
            if response.status_code not in (200, 201, 202):
                response.raise_for_status()
            raise
        if response.status_code not in (200, 201, 202):
            response.raise_for_status()
        if not data.get("id"):
            raise RuntimeError("video provider response did not include a task id")
        return data


def extract_task_id(route, raw):
    task_id = raw.get("id")
    if not task_id:
        raise RuntimeError("video provider response did not include a task id")
    return str(task_id)


async def status(target: VideoProviderTarget, task_id: str) -> dict[str, Any]:
    import httpx

    encoded_task_id = quote(task_id, safe="")
    path = (
        f"/v1/videos/{encoded_task_id}"
        if target.wire_format == "bossip_videos"
        else f"/api/v3/contents/generations/tasks/{encoded_task_id}"
    )
    async with httpx.AsyncClient(timeout=target.status_timeout_seconds, follow_redirects=True) as client:
        response = await client.get(
            f"{target.base_url}{path}",
            headers={"Authorization": auth_header(target.api_key)},
        )
    response.raise_for_status()
    data = response.json()
    from trajectory.capture import observe_service_response
    await observe_service_response(data, operation="video_status")
    return data


async def cancel(target: VideoProviderTarget, task_id: str) -> None:
    import httpx

    if target.wire_format == "bossip_videos":
        raise RuntimeError(
            "BossIP public relay does not expose remote task cancellation; the provider task may continue"
        )
    async with httpx.AsyncClient(timeout=target.status_timeout_seconds) as client:
        response = await client.delete(
            f"{target.base_url}/api/v3/contents/generations/tasks/{task_id}",
            headers={"Authorization": auth_header(target.api_key)},
        )
    from trajectory.capture import observe_service_response
    await observe_service_response({"http_status": response.status_code, "provider_task_id": task_id},
                                   operation="video_cancel")
    if response.status_code not in (200, 204, 404):
        response.raise_for_status()


def normalize_state(route, data: dict[str, Any]) -> str:
    value = str(data.get("status") or "").lower()
    return {
        "queued": "queued",
        "pending": "queued",
        "running": "in_progress",
        "processing": "in_progress",
        "in_progress": "in_progress",
        "succeeded": "completed",
        "success": "completed",
        "completed": "completed",
        "failed": "failed",
        "failure": "failed",
        "error": "failed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }.get(value, "in_progress")


def result_video_url(route, data: dict[str, Any]) -> str:
    containers = [data]
    # `metadata`: observed 2026-09-11 on the self-hosted new-api gateway when a
    # declared ark model (Seedance 2.0 on the metadata wire shape) is served by
    # the direct volcengine channel — a completed `GET /v1/videos/{id}` carries
    # the TOS link only under `metadata.url`. The sd2 parser learned the same
    # lesson on 2026-08-29; without it the paid task finalizes to "completed
    # without a video URL" and the job sticks in in_progress forever.
    for key in ("result", "data", "content", "metadata"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("video_url", "url", "download_url", "result_url"):
            value = str(container.get(key) or "").strip()
            if value:
                return value
    return ""
