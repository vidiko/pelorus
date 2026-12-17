#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Compare the integer mc pack pass with the host's motion and confidence grids.

Check every allowed block edge through SAD saturation, including the seven
double-rounding exceptions. Larger SADs take the same early return before
multiplication. --self-test rejects shader edits and incorrect models.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from itertools import chain, product
from pathlib import Path

FILES = Path(__file__).resolve().parents[1] / "ffmpeg-patches" / "files"
SHADER = FILES / "vulkan" / "pelorus_mc_pack.comp.glsl"
HOST = FILES / "vf_pelorus_mc_vulkan.c"
U32_MAX = (1 << 32) - 1
I32_MIN, I32_MAX = -(1 << 31), (1 << 31) - 1
MV_EDGES = (I32_MIN, -32769, -32768, -32767, -1, 0, 1, 32766, 32767, 32768, I32_MAX)
Model = Callable[[int, int], int]

PINNED = (
    "uint pack_mv(int mvx, int mvy) { "
    "return (uint(clamp(mvx, -32768, 32767)) & 0xFFFFu) | "
    "(uint(clamp(mvy, -32768, 32767)) << 16); }",
    "uint confidence(uint sad, uint edge) { uint scale = 256u * edge * edge; "
    "if (sad > scale / 10u) return 0u; uint residual = scale - 10u * sad; "
    "uint bias = (100u * sad == 7u * scale || 300u * sad == 7u * scale) ? 1u : 0u; "
    "return (255u * residual + scale / 2u - bias) / scale; }",
    "void main() { uvec2 pos = gl_GlobalInvocationID.xy; "
    "if (pos.x >= grid_cols || pos.y >= grid_rows) "
    "return; uint i = pos.y * grid_cols + pos.x; mv[i] = pack_mv(mv_x[i], mv_y[i]); "
    "conf[i] = confidence(sad_out[i], bsize); }",
    "uniform pushConstants { uint grid_cols; uint grid_rows; uint bsize; };",
)
HOST_PINS = (
    "uint32_t push[] = {s->grid_cols, s->grid_rows, s->bsize};",
    "ff_vk_shader_add_push_const(shd, 0, 3 * sizeof(uint32_t), VK_SHADER_STAGE_COMPUTE_BIT)",
    "#define PEL_MC_BLOCK_DIM 32",
    "OFFSET(bsize), AV_OPT_TYPE_INT, {.i64 = 16}, 8, PEL_MC_BLOCK_DIM, FLAGS}",
    "#define PEL_MC_SAD_SCALE 256.0",
    "const double CONF_SCALE = 0.10;",
    "double per_pixel = bsize > 0 ? (sad[i] / PEL_MC_SAD_SCALE) / ((double)bsize * bsize) : 1.0;",
    "double c = 1.0 - per_pixel / CONF_SCALE;",
    "conf_grid[i] = (uint8_t)(av_clipd(c, 0.0, 1.0) * 255.0 + 0.5);",
)


def check_pins(source: str, pins: tuple[str, ...]) -> None:
    """Require modeled expressions outside comments and exact macro values."""
    text = re.sub(r"/\*.*?\*/|//[^\n]*", " ", source, flags=re.S)
    code = " ".join(text.split())
    definitions = {
        " ".join(line.split())
        for line in text.splitlines()
        if line.startswith("#define")
    }
    for pin in pins:
        if pin not in (definitions if pin.startswith("#define") else code):
            raise ValueError(f"source changed, update the arithmetic model for {pin}")


def u32(value: int) -> int:
    """Reject overflow before any subsequent arithmetic could hide it."""
    if not 0 <= value <= U32_MAX:
        raise OverflowError(value)
    return value


def confidence(sad: int, bsize: int) -> int:
    """Model the shader including the guard before multiplication."""
    scale = u32(u32(256 * bsize) * bsize)
    if u32(sad) > scale // 10:
        return 0
    residual = u32(scale - u32(10 * sad))
    target = u32(7 * scale)
    bias = int(u32(100 * sad) == target or u32(300 * sad) == target)
    numerator = u32(u32(255 * residual) + scale // 2)
    return u32(numerator - bias) // scale


def oracle(sad: int, bsize: int) -> int:
    """Preserve mc_alloc_conf_grid's order of double operations."""
    per_pixel = (sad / 256.0) / (float(bsize) * bsize)
    c = 1.0 - per_pixel / 0.10
    return int(min(1.0, max(0.0, c)) * 255.0 + 0.5)


def pack_mv(x: int, y: int) -> int:
    """Model int32 clamps, unsigned conversion and a 32-bit left shift."""
    if not (I32_MIN <= x <= I32_MAX and I32_MIN <= y <= I32_MAX):
        raise OverflowError((x, y))
    lo = u32(min(32767, max(-32768, x)) & U32_MAX)
    hi = u32(min(32767, max(-32768, y)) & U32_MAX)
    return u32((lo & 0xFFFF) | u32((hi << 16) & U32_MAX))


def check_vectors(model: Model) -> None:
    """Compare saturation and lane order with two signed int16 host values."""
    for x, y in product(MV_EDGES, repeat=2):
        grid = b"".join(
            max(-32768, min(v, 32767)).to_bytes(2, "little", signed=True)
            for v in (x, y)
        )
        if model(x, y) != int.from_bytes(grid, "little"):
            raise ValueError(f"MV mismatch at ({x}, {y})")


def check_confidence(model: Model) -> int:
    """Cover every SAD through saturation and both ends of uint32."""
    count = 0
    for bsize in range(8, 33):
        stop = 256 * bsize * bsize // 10 + 3
        for sad in chain(range(stop), (U32_MAX - 1, U32_MAX)):
            actual, expected = model(sad, bsize), oracle(sad, bsize)
            if actual != expected:
                raise ValueError(
                    f"bsize={bsize} sad={sad} got {actual}, want {expected}"
                )
            count += 1
    return count


def naive(sad: int, bsize: int) -> int:
    """Plant exact rational rounding, which misses the host's double ties."""
    scale = 256 * bsize * bsize
    return (255 * max(0, scale - 10 * sad) + scale // 2) // scale


def self_test(shader: str, host: str) -> None:
    """Reject changes to the push layout, shader, option range and arithmetic."""
    plants = (
        ("MV mask", lambda: check_pins(shader.replace("0xFFFFu", "0xFFu"), PINNED)),
        ("tie", lambda: check_pins(shader.replace("300u", "301u"), PINNED)),
        ("stride", lambda: check_pins(shader.replace("pos.y *", "pos.x *"), PINNED)),
        (
            "row guard",
            lambda: check_pins(shader.replace(" || pos.y >= grid_rows", ""), PINNED),
        ),
        ("rows", lambda: check_pins(shader.replace("uint grid_rows;", ""), PINNED)),
        ("host row", lambda: check_pins(host.replace("s->grid_rows, ", ""), HOST_PINS)),
        (
            "push size",
            lambda: check_pins(host.replace("3 * sizeof(uint32_t)", "8"), HOST_PINS),
        ),
        ("range", lambda: check_pins(host.replace("DIM 32", "DIM 33"), HOST_PINS)),
        ("swapped", lambda: check_vectors(lambda x, y: pack_mv(y, x))),
        ("rounding", lambda: check_confidence(naive)),
        (
            "overflow",
            lambda: check_confidence(lambda s, b: confidence(u32(s * 10) // 10, b)),
        ),
    )
    for name, check in plants:
        try:
            check()
        except (ValueError, OverflowError):
            continue
        raise ValueError(f"accepted plant {name}")
    print(f"self-test: rejected {len(plants)} plants")


def main() -> int:
    """Run the proof in both modes and optionally check the plants."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        shader, host = SHADER.read_text(), HOST.read_text()
        check_pins(shader, PINNED)
        check_pins(host, HOST_PINS)
        check_vectors(pack_mv)
        count = check_confidence(confidence)
        print(
            f"mc pack: {count} SAD cases (bsize 8..32), {len(MV_EDGES) ** 2} MV pairs ok"
        )
        if args.self_test:
            self_test(shader, host)
    except (OSError, ValueError, OverflowError) as exc:
        print(f"mc pack FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
