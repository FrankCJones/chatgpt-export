#!/usr/bin/env python3
"""Generate the extension's PNG icons from stdlib only.

Why this exists: Chrome requires real PNG files at the sizes declared in
the manifest. Rather than ship binary blobs in the repo, generate them
here from a tiny solid-color rendering. The icon is a green rounded
square with a white "C" glyph drawn from primitives.

Run once:  python chrome-cookie-bridge/generate_icons.py
Re-run if you change the colors or tweak the design.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

OUT_DIR = Path(__file__).parent

# Brand color (matches the test_bridge.py overlay banner / "ok" color).
FG = (255, 255, 255, 255)        # glyph
BG = (46, 160, 67, 255)          # rounded square fill
TRANSPARENT = (0, 0, 0, 0)


def _rounded_mask(size: int, radius: int) -> list[list[bool]]:
    """Return a width-by-height mask: True inside the rounded square."""
    out = [[False] * size for _ in range(size)]
    r2 = radius * radius
    for y in range(size):
        for x in range(size):
            # Distance from nearest corner
            cx = x if x < radius else (size - 1 - x if x >= size - radius else radius)
            cy = y if y < radius else (size - 1 - y if y >= size - radius else radius)
            dx = (x - radius) if x < radius else ((x - (size - 1 - radius)) if x >= size - radius else 0)
            dy = (y - radius) if y < radius else ((y - (size - 1 - radius)) if y >= size - radius else 0)
            if dx * dx + dy * dy <= r2:
                out[y][x] = True
    return out


def _draw_c(size: int) -> list[list[bool]]:
    """Crude "C" glyph: an outer ring with a wedge cut out of the right."""
    out = [[False] * size for _ in range(size)]
    cx = cy = size / 2 - 0.5
    outer = size * 0.36
    inner = size * 0.22
    for y in range(size):
        for x in range(size):
            dx = x - cx
            dy = y - cy
            d = (dx * dx + dy * dy) ** 0.5
            if inner <= d <= outer:
                # Cut out a wedge to make a "C" instead of an "O".
                # Right-facing opening: angles roughly between -45 and +45 deg.
                # Use sign + ratio rather than atan2 to keep this stdlib-only.
                if dx > 0 and abs(dy) < dx * 0.9:
                    continue
                out[y][x] = True
    return out


def _make_png(size: int) -> bytes:
    """Compose the icon and emit a valid PNG."""
    radius = max(2, size // 5)
    mask = _rounded_mask(size, radius)
    glyph = _draw_c(size)

    raw = bytearray()
    for y in range(size):
        raw.append(0)  # filter type "None"
        for x in range(size):
            if not mask[y][x]:
                raw.extend(TRANSPARENT)
            elif glyph[y][x]:
                raw.extend(FG)
            else:
                raw.extend(BG)

    sig = b"\x89PNG\r\n\x1a\n"

    def chunk(typ: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(typ + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + typ + data + struct.pack(">I", crc)

    ihdr = chunk(b"IHDR", struct.pack(
        ">IIBBBBB",
        size, size,
        8,         # bit depth
        6,         # color type: RGBA
        0,         # compression
        0,         # filter
        0,         # interlace
    ))
    idat = chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    iend = chunk(b"IEND", b"")
    return sig + ihdr + idat + iend


def main() -> None:
    for size in (16, 48, 128):
        path = OUT_DIR / f"icon-{size}.png"
        path.write_bytes(_make_png(size))
        print(f"wrote {path} ({path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
