"""Helpers to render monochrome framebuffers as text or PNG (no dependencies)."""

from __future__ import annotations

import struct
import zlib
from collections.abc import Callable

Pixel = Callable[[int, int], bool]

_HALF = {(False, False): " ", (True, False): "▀", (False, True): "▄", (True, True): "█"}


def text_blocks(width: int, height: int, px: Pixel, frame: bool = True) -> str:
    """1 char = 1x2 pixels using half-block glyphs."""
    rows = []
    for y in range(0, height, 2):
        rows.append(
            "".join(_HALF[(px(x, y), y + 1 < height and px(x, y + 1))] for x in range(width))
        )
    return _frame(rows, width) if frame else "\n".join(rows)


def text_braille(width: int, height: int, px: Pixel, frame: bool = True) -> str:
    """1 char = 2x4 pixels using braille glyphs (compact)."""
    bits = ((0, 0, 0x01), (0, 1, 0x02), (0, 2, 0x04), (1, 0, 0x08),
            (1, 1, 0x10), (1, 2, 0x20), (0, 3, 0x40), (1, 3, 0x80))
    rows = []
    for y in range(0, height, 4):
        line = []
        for x in range(0, width, 2):
            code = 0
            for dx, dy, bit in bits:
                if x + dx < width and y + dy < height and px(x + dx, y + dy):
                    code |= bit
            line.append(chr(0x2800 + code))
        rows.append("".join(line))
    return _frame(rows, (width + 1) // 2) if frame else "\n".join(rows)


def _frame(rows: list[str], width: int) -> str:
    return "\n".join(["┌" + "─" * width + "┐", *("│" + r + "│" for r in rows), "└" + "─" * width + "┘"])


def png(width: int, height: int, px: Pixel, scale: int = 4,
        on: tuple[int, int, int] = (230, 240, 255), off: tuple[int, int, int] = (10, 12, 20)) -> bytes:
    """Encode a monochrome framebuffer as an RGB PNG."""
    scale = max(1, int(scale))
    raw = bytearray()
    for y in range(height):
        row = bytearray()
        for x in range(width):
            row += bytes(on if px(x, y) else off) * scale
        line = b"\x00" + bytes(row)
        raw += line * scale

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    ihdr = struct.pack(">IIBBBBB", width * scale, height * scale, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
