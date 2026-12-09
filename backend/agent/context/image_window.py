"""Image window: which images reach the model, and the bytes they carry.

Message projection records which image a part needs (``_image_ref_for_part``)
and bounds how many reach the model, newest first (``_cap_images``).
``resolve_images`` fetches and inlines the bytes on the path that actually
calls a model. Moved out of ``agent/loop.py`` unchanged; the loop re-exports
these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from agent.timing import measured_span as latency_measured_span
from core.log import create_logger

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


#: Screenshots a computer-use turn produces are ephemeral: one lands after
#: every action, so an uncapped history grows by a full image per click and
#: the context (and the bill) blows up within a dozen steps. Only the newest
#: frames still describe the screen.
MAX_TRANSIENT_IMAGES = 3

#: Images a person attached, or that the agent deliberately opened with
#: view_image, are the task itself — a reference mockup must not be evicted by
#: the screenshot stream. Bounded far more generously, and only as a backstop.
MAX_DURABLE_IMAGES = 8


def _cap_images(messages: list[dict]) -> list[dict]:
    """Bound how many images reach the model, newest first.

    Transient screenshots and durable attachments get separate budgets: a user
    who says "make it look like this mockup" must still see the mockup after
    the agent has clicked four times.
    """
    budget = {True: MAX_TRANSIENT_IMAGES, False: MAX_DURABLE_IMAGES}
    for msg in reversed(messages):
        images = msg.get("_images")
        if not images:
            continue
        transient = bool(msg.get("_transient_images"))
        allowance = budget[transient]
        if allowance <= 0:
            kept: list = []
        else:
            kept = images[-allowance:]
        budget[transient] = allowance - len(kept)
        dropped = len(images) - len(kept)
        if kept:
            msg["_images"] = kept
        else:
            msg.pop("_images", None)
        if dropped:
            label = "screenshot" if transient else "image"
            note = f"[{dropped} older {label}{'s' if dropped > 1 else ''} omitted]"
            content = msg.get("content")
            msg["content"] = f"{content} {note}".strip() if isinstance(content, str) else note
    return messages


#: asset_id -> data URI, or "" for an image that cannot be inlined (larger than
#: _FETCH_MAX_BYTES, or not decodable), so later steps do not download it
#: again. Asset content is immutable, so this never goes stale; bounded
#: because a long computer-use session mints an asset per action.
_IMAGE_CACHE: dict[str, str] = {}

_IMAGE_CACHE_MAX = 64


def _image_ref_for_part(p: dict, user_id: str) -> dict | None:
    """Identify an image file part, without doing any I/O.

    Message assembly is synchronous and shared with token counting and cron,
    so it only records WHICH image is needed; `resolve_images` fetches the
    bytes later, on the path that actually calls a vision model.
    """
    if not p.get("asset_id") or not str(p.get("mime_type", "")).startswith("image/"):
        return None
    # Older parts predate oss_key; their object name did match the basename.
    key = p.get("oss_key") or f"assets/{user_id}/{p['asset_id']}/{str(p.get('path', '')).split('/')[-1]}"
    relation = p.get("relation")
    return {
        "asset_id": p["asset_id"],
        "key": key,
        "mime": p.get("mime_type") or "image/png",
        **({"generated": True} if isinstance(relation, dict) and relation.get("kind") == "generated_image" else {}),
    }


# Providers cap one inline image. Bailian answers "Exceeded limit on max bytes
# per data-uri item : 20971520" and the turn dies — and keeps dying, because the
# image stays in history. Whether that 20 MB counts the base64 text or the
# decoded bytes is not documented, so stay under it either way: base64 inflates
# by a third, and 12 MB of bytes is 16 MB of text.
_INLINE_IMAGE_MAX_BYTES = 12 * 1024 * 1024

_INLINE_JPEG_QUALITIES = (90, 80, 70, 60, 50, 40)

_GENERATED_PREVIEW_BYTES = 384 * 1024

#: Bytes read for one image at most. An attachment can be a 1 GB upload; a
#: larger source is reported as unavailable without being downloaded. Re-encoding
#: brings sources a few times the inline limit under it.
_FETCH_MAX_BYTES = 32 * 1024 * 1024


async def _read_capped(resp, limit: int) -> bytes | None:
    """The response body, or None once it is known to exceed ``limit`` bytes."""
    try:
        declared = int(resp.headers.get("content-length", ""))
    except ValueError:
        declared = None
    if declared is not None and declared > limit:
        return None
    body = bytearray()
    async for chunk in resp.aiter_bytes():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


def _fit_inline_image(data: bytes, mime: str, *, preview: bool = False) -> tuple[bytes, str] | None:
    """Return (bytes, mime) small enough to inline, or None when it cannot be done.

    An image already under the limit passes through untouched — screenshots
    stay lossless PNG. A larger one is re-encoded as JPEG at full resolution,
    stepping the quality down until it fits. Automatically attached production
    previews can be resized. Video tools and explicit image reads use the asset.
    """
    limit = _GENERATED_PREVIEW_BYTES if preview else _INLINE_IMAGE_MAX_BYTES
    if len(data) <= limit:
        return data, mime
    import io

    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as opened:
            # Re-encoding drops EXIF, so bake the rotation into the pixels first.
            image = ImageOps.exif_transpose(opened)
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, (255, 255, 255))
                image.paste(rgba, mask=rgba.getchannel("A"))
            elif image.mode != "RGB":
                image = image.convert("RGB")
            for side in ((1280, 768) if preview else (None,)):
                if side:
                    image.thumbnail((side, side), Image.Resampling.LANCZOS)
                for quality in _INLINE_JPEG_QUALITIES:
                    out = io.BytesIO()
                    image.save(out, format="JPEG", quality=quality, optimize=True)
                    if out.tell() <= limit:
                        return out.getvalue(), "image/jpeg"
    except Exception as e:
        log.warning(f"oversized image could not be re-encoded: {e}")
    return None


@latency_measured_span("request.resolve_images")
async def resolve_images(messages: list[dict], model_id: str | None = None, *,
                         media_sources: dict[str, str] | None = None,
                         media_inputs: dict[str, dict] | None = None,
                         resource_images: dict[str, dict] | None = None,
                         image_inputs: dict[str, str] | None = None,
                         compact_generated: bool = False) -> list[dict]:
    """Turn image references into inline base64 data URIs.

    Deliberately NOT presigned URLs. Several providers (Vertex-backed Gemini
    among them) fetch an image URL server-side, which then depends on their
    crawler reaching our OSS bucket — and it does not: the bucket answers 403
    on /robots.txt, and the provider reports URL_ERROR-ERROR_NOT_FOUND rather
    than reading the image. Inlining the bytes removes that entire class of
    failure and works the same on every provider. The bytes travel backend →
    provider; the SSH tunnel to the desktop is never involved.

    An image that cannot be fetched is dropped rather than raised — losing a
    frame beats failing the whole turn.

    When `model_id` names a text-only model the references are replaced with a
    note and never fetched at all. A conversation outlives the model it started
    on, so old screenshots keep arriving at whatever model is selected now;
    sending them anyway costs a megabyte of base64 to earn a gateway error that
    kills the turn.
    """
    import asyncio as _asyncio
    import base64

    import httpx

    if image_inputs is not None:
        image_inputs.clear()
    if model_id:
        from agent.vision import describe_dropped, supports_vision
        if not supports_vision(model_id):
            for msg in messages:
                dropped = len(msg.get("_images") or [])
                if not dropped:
                    continue
                msg.pop("_images", None)
                note = describe_dropped(dropped)
                content = msg.get("content")
                msg["content"] = f"{content} {note}".strip() if isinstance(content, str) else note
            log.info(f"{model_id} cannot read images; image references replaced with a note")
            return messages

    def cache_key(ref: dict) -> str:
        asset_id = ref["asset_id"]
        return f"{asset_id}:production-preview" if compact_generated and ref.get("generated") else asset_id

    refs: dict[str, dict] = {}
    for msg in messages:
        for ref in msg.get("_images") or []:
            if isinstance(ref, dict) and (key := cache_key(ref)) not in _IMAGE_CACHE:
                refs[key] = ref

    if refs:
        try:
            from core.oss import get_oss
            oss = get_oss()

            async def fetch(key: str, ref: dict) -> tuple[str, str | None]:
                # None retries on the next step; "" is remembered as unavailable.
                try:
                    url = oss.presign_get(ref["key"], expires_sec=300)
                    async with httpx.AsyncClient(timeout=30) as client:
                        async with client.stream("GET", url) as resp:
                            if resp.status_code != 200:
                                log.warning(f"image {ref['asset_id']} fetch: HTTP {resp.status_code}")
                                return key, None
                            content = await _read_capped(resp, _FETCH_MAX_BYTES)
                    if content is None:
                        log.warning(f"image {ref['asset_id']} dropped: over {_FETCH_MAX_BYTES} bytes")
                        return key, ""
                    fitted = await _asyncio.to_thread(_fit_inline_image, content, ref["mime"],
                                                      preview=key != ref["asset_id"])
                    if fitted is None:
                        log.warning(f"image {ref['asset_id']} dropped: {len(content)} bytes "
                                    "and could not be compressed under the inline limit")
                        return key, ""
                    data, mime = fitted
                    encoded = base64.b64encode(data).decode()
                    return key, f"data:{mime};base64,{encoded}"
                except Exception as e:
                    log.warning(f"image {ref['asset_id']} fetch failed: {e}")
                    return key, None

            for asset_id, uri in await _asyncio.gather(*(fetch(k, r) for k, r in refs.items())):
                if uri is not None:
                    _IMAGE_CACHE[asset_id] = uri
        except Exception as e:
            log.warning(f"image resolution unavailable: {e}")

    while len(_IMAGE_CACHE) > _IMAGE_CACHE_MAX:
        _IMAGE_CACHE.pop(next(iter(_IMAGE_CACHE)))

    captured: set[str] = set()
    for msg in messages:
        images = msg.get("_images")
        if not images:
            continue
        resolved = []
        for ref in images:
            if isinstance(ref, str) and ref.startswith("data:image/"):
                resolved.append(ref)
                continue
            if not isinstance(ref, dict):
                continue
            key = cache_key(ref)
            uri = _IMAGE_CACHE.get(key)
            if not uri:
                continue
            resolved.append(uri)
            asset_id = ref["asset_id"]
            preview = key != asset_id
            if image_inputs is not None and (not preview or asset_id not in image_inputs):
                image_inputs[asset_id] = uri
            if key in captured or (media_sources is None and media_inputs is None and resource_images is None):
                continue
            import hashlib
            raw = base64.b64decode(uri.split(",", 1)[1])
            digest = hashlib.sha256(raw).hexdigest()
            if media_sources is not None:
                media_sources[digest] = asset_id
            # Transformed preview bytes are captured inline and bound to their
            # source. The original OSS key cannot replay the preview's hash.
            if media_inputs is not None and not preview:
                media_inputs[uri] = {"asset_id": asset_id, "oss_key": ref["key"],
                                     "media_type": ref["mime"], "sha256": digest, "size_bytes": len(raw)}
            if resource_images is not None and (not preview or asset_id not in resource_images):
                resource_images[asset_id] = {"asset_id": asset_id, "sha256": digest, "size_bytes": len(raw)}
            captured.add(key)
        missing = len(images) - len(resolved)
        if resolved:
            msg["_images"] = resolved
        else:
            msg.pop("_images", None)
        if missing:
            # Say so out loud. Silently dropping an image leaves the model
            # believing it looked at a screen it never saw, and it then
            # confidently describes something imaginary — which is exactly
            # how a broken object key went unnoticed here.
            note = (
                f"[{missing} image{'s' if missing > 1 else ''} could not be loaded and "
                "cannot be seen — say so instead of guessing what it showed]"
            )
            content = msg.get("content")
            msg["content"] = f"{content} {note}".strip() if isinstance(content, str) else note
    return messages
