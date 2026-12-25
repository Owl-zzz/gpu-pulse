#!/usr/bin/env python3
"""Build a multi-resolution Windows .ico file (PNG-in-ICO) from PNG inputs with zero dependencies."""

from __future__ import annotations

import struct
import sys
from pathlib import Path
from typing import List, Tuple


def read_png_dimensions(data: bytes) -> Tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Input file is not a valid PNG")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def build_ico(png_paths: List[Path], output_ico: Path) -> None:
    images: List[Tuple[int, int, bytes]] = []
    for p in png_paths:
        raw = p.read_bytes()
        w, h = read_png_dimensions(raw)
        images.append((w, h, raw))

    count = len(images)
    # ICONDIR header: reserved (0), type (1=ICO), count
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    payload = bytearray()

    for w, h, raw in images:
        bw = 0 if w >= 256 else w
        bh = 0 if h >= 256 else h
        entries.extend(
            struct.pack(
                "<BBBBHHII",
                bw,
                bh,
                0,
                0,
                1,
                32,
                len(raw),
                offset,
            )
        )
        payload.extend(raw)
        offset += len(raw)

    output_ico.parent.mkdir(parents=True, exist_ok=True)
    output_ico.write_bytes(header + bytes(entries) + bytes(payload))


def main(argv: List[str]) -> int:
    if len(argv) < 3:
        print("Usage: make_ico.py <output.ico> <png1> [png2 ...]", file=sys.stderr)
        return 1
    out = Path(argv[1])
    pngs = [Path(p) for p in argv[2:]]
    build_ico(pngs, out)
    print(f"Generated {out} ({out.stat().st_size} bytes, {len(pngs)} frames)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
