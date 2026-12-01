"""Model- and endpoint-specific estimates of visual input tokens."""
from __future__ import annotations

from base64 import b64decode
from binascii import crc32
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache

from core.image_header import image_dimensions

FALLBACK_IMAGE_TOKENS = 4096


@dataclass(frozen=True)
class TileProfile:
    base: int
    tile: int

    def estimate(self, size: tuple[int, int]) -> int:
        short, long = sorted(size)
        # Fit to 2048 on the long side and 768 on the short, without enlargement.
        if long > 2048 and short * 2048 <= long * 768:
            short, long = (short * 2048 + long - 1) // long, 2048
        elif short > 768:
            # The tile rule explicitly rounds the other dimension down here.
            short, long = 768, long * 768 // short
        return self.base + self.tile * ((short + 511) // 512) * ((long + 511) // 512)


# OpenAI Images and vision, "Tile-based image tokenization"
# https://developers.openai.com/api/docs/guides/images-vision#tile-based-image-tokenization
_OPENAI_TILES = {
    "openai/gpt-4o": TileProfile(85, 170),
    "openai/gpt-4.1": TileProfile(85, 170),
    "openai/gpt-4o-mini": TileProfile(2833, 5667),
    "openai/gpt-5.1": TileProfile(70, 140),
}


def route_image_profile(model_id: str, *, provider_kwargs: Mapping | None = None) -> TileProfile | None:
    profile = _OPENAI_TILES.get(model_id)
    if profile is None:
        return None
    from agent.model.llm import OPENAI_DEFAULT_API_BASE, _get_provider_kwargs

    options = _get_provider_kwargs(model_id) if provider_kwargs is None else provider_kwargs
    # LiteLLM provider options can override the model, client, body or endpoint.
    # Only the plain official route has a declared profile.
    if options.keys() - {"api_base", "api_key", "base_url", "endpoint", "max_tokens"}:
        return None
    for key in ("api_base", "base_url", "endpoint"):
        endpoint = options.get(key)
        if endpoint is not None and (not isinstance(endpoint, str) or endpoint.rstrip("/") != OPENAI_DEFAULT_API_BASE):
            return None
    return profile if options.get("api_base") else None


# Only cache bounded header prefixes during one wire measurement. JPEG frame
# markers can follow EXIF data; if the scan budget runs out, use the fallback.
_HEADER_PREFIXES = {
    "data:image/png;base64,": 48,
    "data:image/webp;base64,": 48,
    "data:image/jpeg;base64,": 16 * 1024,
}


def _decode_header(prefix: str, head: str, tail: str, byte_count: int) -> tuple[int, int] | None:
    """Probe the bounded header and trailer. Skip pixel decoding entirely."""
    try:
        header = b64decode(head, validate=True)
        end = b64decode(tail, validate=True)
    except ValueError:
        return None
    if prefix == "data:image/png;base64,":
        if (not header.startswith(b"\x89PNG") or not end.endswith(b"\0\0\0\0IEND\xae\x42\x60\x82")
                or crc32(header[12:29]) != int.from_bytes(header[29:33], "big")):
            return None
    elif prefix == "data:image/jpeg;base64,":
        if not header.startswith(b"\xff\xd8") or not end.endswith(b"\xff\xd9"):
            return None
    elif header[:4] != b"RIFF" or int.from_bytes(header[4:8], "little") + 8 != byte_count:
        return None
    return image_dimensions(header)


class WireImageMeter:
    def __init__(self, profile: TileProfile | None):
        self.profile = profile
        self._header = lru_cache(maxsize=32)(_decode_header)

    def tokens(self, url: object, detail: object) -> int:
        profile = self.profile
        if profile is None:
            return FALLBACK_IMAGE_TOKENS
        # A remote URL, file ID or unreadable image can be as large as 2×4 tiles.
        fallback = max(FALLBACK_IMAGE_TOKENS, profile.base + 8 * profile.tile)
        if detail not in ("low", "high", "auto") or not isinstance(url, str):
            return fallback
        for prefix, limit in _HEADER_PREFIXES.items():
            if url.startswith(prefix):
                length = len(url) - len(prefix)
                if length < 24 or length % 4:
                    return fallback
                byte_count = length // 4 * 3 - url.endswith("=") - url.endswith("==")
                size = self._header(prefix, url[len(prefix):len(prefix) + limit], url[-20:], byte_count)
                if size:
                    return profile.base if detail == "low" else profile.estimate(size)
                break
        return fallback
