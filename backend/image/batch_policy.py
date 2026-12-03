"""The per-response budget for paid image requests, shared with all advertised limits."""
import os

from tool.framework.tool import ToolResult

MAX_CONCURRENT_IMAGES = 10


def image_batch_limit() -> int:
    value = int(os.environ.get("IMAGE_BATCH_MAX_CALLS", str(MAX_CONCURRENT_IMAGES)))
    if not 1 <= value <= 25:
        raise ValueError("IMAGE_BATCH_MAX_CALLS must be between 1 and 25")
    return min(value, MAX_CONCURRENT_IMAGES)


def paid_image_calls(calls) -> int:
    return sum(name == "image_gen" and not (isinstance(args, dict) and args.get("action") in ("models", "validate"))
               for name, args in calls)


def image_batch_rejection(count: int) -> ToolResult | None:
    limit = image_batch_limit()
    if count <= limit:
        return None
    return ToolResult(title="Image batch limit exceeded",
        output=f"本批包含 {count} 次图片生成或修改调用，单批最多允许 {limit} 次。整批未执行、未提交付费请求；请减少数量后重新提交。",
        metadata={"error": True, "blocked": True, "failure_code": "image_batch_limit_exceeded",
                  "max_batch_calls": limit, "requested_calls": count})


def check_image_batch(calls) -> ToolResult | None:
    count = paid_image_calls(calls)
    return image_batch_rejection(count) if count else None


def batch_guidance() -> str:
    return (f"Independent image generations/edits run concurrently (up to {image_batch_limit()} calls per response);\n"
            "use returned asset IDs in subsequent calls when a frame depends on another.")
