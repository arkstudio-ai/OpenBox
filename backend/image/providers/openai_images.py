"""Immediate image generation and editing through the configured Images API."""
import asyncio
import hashlib
import time

from image.request import ImageGenArgs, InputImage, ProviderTarget
from tool.framework.tool import ToolContext
from image.providers.failures import mark_not_sent


async def generate(
    target: ProviderTarget,
    args: ImageGenArgs,
    *,
    size: str,
    quality: str,
    output_format: str,
    images: list[InputImage],
    mask: InputImage | None,
    ctx: ToolContext | None = None,
    operation_key: str | None = None,
    image_urls: list[str] | None = None,
    decode,
) -> list[bytes]:
    """Call the configured Images API once.

    ``image_urls`` is set for Volcengine Ark Seedream, whose edit is the
    generations endpoint with signed input URLs instead of ``/images/edits``.
    """
    from openai import AsyncOpenAI
    from trajectory.capture import RequestCapture, context_for_tool, public_value
    from question.runtime import assert_current

    client_kwargs = {
        "api_key": target.api_key,
        "max_retries": 0,  # a retry can bill for a second image; leave that choice to the agent/user
        "timeout": target.timeout_seconds,
    }
    if target.base_url:
        client_kwargs["base_url"] = target.base_url

    volc = image_urls is not None
    if volc:
        # Only what Ark documents: it has no n/quality, and "auto"/"opaque" are its defaults.
        common = {"model": target.model, "prompt": args.prompt, "size": size, "output_format": output_format}
        if args.background == "transparent":
            common["background"] = "transparent"
    else:
        common = {
            "model": target.model,
            "prompt": args.prompt,
            "n": args.n,
            "size": size,
            "quality": quality,
            "output_format": output_format,
        }
        if args.output_compression is not None and output_format in {"jpeg", "webp"}:
            common["output_compression"] = args.output_compression
        if args.background is not None:
            common["background"] = args.background
    if operation_key:
        # Correlation only. The configured gateway is not assumed to honor
        # idempotency for image billing, so unknown responses remain terminal.
        common["extra_headers"] = {"X-Client-Request-Id": operation_key}

    try:
        # A revoked run starts no paid image request (the request-start fence).
        await assert_current("request")
        # Binary inputs are recorded as references to their owned assets. The
        # provider request contains only public parameters and those references,
        # never SDK objects, credentials, or expiring signed URLs.
        context = await context_for_tool(ctx) if ctx is not None else None
        retained = {}
        if context is not None:
            from trajectory.artifacts import capture_asset_reference
            for item in [*images, *([mask] if mask else [])]:
                retained[item.asset_id] = await capture_asset_reference(
                    context, asset_id=item.asset_id, oss_key=item.oss_key, media_type=item.mime,
                    size_bytes=len(item.data), name=item.name)

        def input_reference(item):
            return {"asset_id": item.asset_id, "name": item.name, "media_type": item.mime,
                    "sha256": hashlib.sha256(item.data).hexdigest(), "size_bytes": len(item.data),
                    "availability": (retained.get(item.asset_id) or {}).get("availability", "not_recorded")}

        snapshot = {**common, "input": {
            "operation": "edit" if images else "generate",
            "images": [input_reference(item) for item in images],
            "mask": input_reference(mask) if mask else None,
        }}
        capture = await RequestCapture.start(
            ctx, purpose="image_generation", model_id=f"{target.provider}/{target.model}",
            payload=snapshot, capture_level="adapter_input",
        )
    except Exception as exc:
        # Everything above precedes the provider SDK, so nothing was sent.
        mark_not_sent(exc)
        raise
    if ctx is not None:
        from trajectory.capture import set_call_state
        set_call_state(ctx, "image_request_id", capture.context.request_id if capture.context else None)
        set_call_state(ctx, "image_capture", capture)

    client = None
    try:
        try:
            client = AsyncOpenAI(**client_kwargs)
        except Exception as exc:
            mark_not_sent(exc)
            raise
        if volc:
            # Signed URLs stay out of `common`, which is what the trajectory records.
            extra_body = {"watermark": False, **({"image": image_urls} if image_urls else {})}
            response = await client.images.generate(**common, extra_body=extra_body)
        elif images:
            files = [(image.name, image.data, image.mime) for image in images]
            edit_kwargs = dict(common)
            edit_kwargs["image"] = files[0] if len(files) == 1 else files
            if mask:
                edit_kwargs["mask"] = (mask.name, mask.data, mask.mime)
            response = await client.images.edit(**edit_kwargs)
        else:
            response = await client.images.generate(**common)
        capture.response_ended = time.monotonic()
        outputs = await decode(response)
        usage = public_value(getattr(response, "usage", None))
        response_items = getattr(response, "data", None) or []
        blocks = [{"type": "image", "block_id": f"image:{index}",
                   "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data),
                   "artifact_resolution": "request_id_and_sha256",
                   "revised_prompt": getattr(response_items[index], "revised_prompt", None)
                       if index < len(response_items) else None}
                  for index, data in enumerate(outputs)]
        # The bytes are stored once by _store_output as deletable asset payloads;
        # request_id + digest links each returned image to that durable version.
        await capture.chunk({"created": getattr(response, "created", None), "model": target.model,
                             "response": {"output": blocks}, "usage": usage}, blocks=blocks)
        if isinstance(usage, dict):
            await capture.capture_usage(usage)
        await capture.finish("completed")
        return outputs
    except asyncio.CancelledError as exc:
        await capture.finish("cancelled", error=exc)
        raise
    except Exception as exc:
        await capture.finish("failed", error=exc)
        raise
    finally:
        if client is not None:
            await client.close()
