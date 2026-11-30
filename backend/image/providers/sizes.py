"""Supported OpenAI Images API dimensions and aspect-preserving alignment."""
import re

_OLDER_GPT_IMAGE_SIZES = {"auto", "1024x1024", "1536x1024", "1024x1536"}
_FLEXIBLE_GPT_IMAGE_MODELS = {"gpt-image-2", "gpt-image-2.6"}


def validate_size(model: str, size: str) -> str | None:
    """Return an actionable validation error, or None when the size is valid."""
    if size == "auto":
        return None
    match = re.fullmatch(r"(\d+)x(\d+)", size)
    if not match:
        return "size must be 'auto' or WIDTHxHEIGHT (for example 2048x1152)"
    if model.lower() not in _FLEXIBLE_GPT_IMAGE_MODELS:
        if size not in _OLDER_GPT_IMAGE_SIZES:
            return f"{model} supports only {', '.join(sorted(_OLDER_GPT_IMAGE_SIZES))}"
        return None
    width, height = (int(match.group(1)), int(match.group(2)))
    if width % 16 or height % 16:
        return f"{model} width and height must both be multiples of 16"
    if max(width, height) > 3840:
        return f"{model} maximum edge is 3840px"
    if max(width, height) > 3 * min(width, height):
        return f"{model} aspect ratio cannot exceed 3:1"
    pixels = width * height
    if not 655_360 <= pixels <= 8_294_400:
        return f"{model} total pixels must be between 655,360 and 8,294,400"
    return None


def align_size(model: str, size: str) -> tuple[str, str | None]:
    """Snap WIDTHxHEIGHT onto gpt-image-2's 16px grid, keeping the aspect ratio.

    Familiar sizes such as 1920x1080 are refused only because 1080 is not a
    multiple of 16. Returns ``(size, note)``; ``note`` is set when the size
    changed so the caller can say so. Other limits are left to validate_size.
    """
    match = re.fullmatch(r"(\d+)x(\d+)", size)
    if model.lower() not in _FLEXIBLE_GPT_IMAGE_MODELS or not match:
        return size, None
    width, height = int(match.group(1)), int(match.group(2))
    if width < 16 or height < 16 or (width % 16 == 0 and height % 16 == 0):
        return size, None
    ratio = width / height
    # Fix one side on the grid and derive the other from the ratio, so every
    # candidate keeps the requested shape to within half a grid step.
    candidates = set()
    for side in (width // 16 * 16, width // 16 * 16 + 16):
        candidates.add((side, max(16, round(side / ratio / 16) * 16)))
    for side in (height // 16 * 16, height // 16 * 16 + 16):
        candidates.add((max(16, round(side * ratio / 16) * 16), side))

    def distance(candidate: tuple[int, int]):
        w, h = candidate
        change = max(abs(w - width) / width, abs(h - height) / height)
        return (change, abs(w / h - ratio) / ratio, w * h, w)

    valid = [c for c in candidates if validate_size(model, f"{c[0]}x{c[1]}") is None]
    w, h = min(valid or candidates, key=distance)
    aligned = f"{w}x{h}"
    return aligned, (
        f"size {size} was adjusted to {aligned} because {model} needs width and "
        "height in multiples of 16 (aspect ratio kept as closely as that allows)"
    )
