"""Read encoded image geometry without loading pixels."""
from __future__ import annotations

import struct


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read the size from a PNG, JPEG or WebP header. A prefix can suffice."""
    if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) >= 33:
        width, height = struct.unpack_from(">II", data, 16)
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
        elif chunk == b"VP8L" and data[20:21] == b"\x2f" and len(data) >= 25:
            bits = int.from_bytes(data[21:25], "little")
            width, height = (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
        elif chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a" and len(data) >= 30:
            width, height = struct.unpack_from("<HH", data, 26)
            width, height = width & 0x3fff, height & 0x3fff
        else:
            return None
    elif data.startswith(b"\xff\xd8"):
        index = 2
        while index + 4 <= len(data) and data[index] == 0xff:
            marker = data[index + 1]
            if marker == 0xff:
                index += 1
                continue
            if marker in (0xda, 0xd9):  # scan data or end-of-image before a frame header
                return None
            if marker == 1 or 0xd0 <= marker <= 0xd7:
                index += 2
                continue
            length = struct.unpack_from(">H", data, index + 2)[0]
            if length < 2 or index + 2 + length > len(data):
                return None
            if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
                if length < 8:
                    return None
                height, width = struct.unpack_from(">HH", data, index + 5)
                break
            index += 2 + length
        else:
            return None
    else:
        return None
    return (width, height) if width and height else None
