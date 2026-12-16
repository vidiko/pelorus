#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Prove the mc predictor pass's int32 arithmetic equals the host oracle.

The predictor pass (ffmpeg-patches/files/vulkan/pelorus_mc_pred.comp.glsl,
ADR-0260) must reproduce pel_mc_build_predictors() in pelorus_mc_stats.h bit
for bit: a different predictor seeds the next search elsewhere. GLSL integer
division by a negative operand is implementation-defined, and the Q2 sum of a
large grid overflows int32, so the shader divides magnitudes only and folds
per-thread partials into a quotient and a remainder.

This test pins the shader's arithmetic functions as text, models them in
Python with every intermediate checked against int32, and compares the model
with the host formulas (C truncation per block, C lround of a double mean) on
seeded random fields, exact half-integer means and the int32 bound at
PEL_MC_PRED_MAX_BLOCKS. --self-test plants shader edits and model mutants and
requires each to be rejected.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import random
import re
import sys
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
FILES = ROOT / "ffmpeg-patches" / "files"
SHADER = FILES / "vulkan" / "pelorus_mc_pred.comp.glsl"
SEARCH_SHADER = FILES / "vulkan" / "pelorus_mc.comp.glsl"
C_SOURCE = FILES / "vf_pelorus_mc_vulkan.c"
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1
SEED = 109
GRID_SIZES = (1, 2, 3, 7, 255, 256, 257, 1000, 3600, 8160)
# The mc AVOption `search`: its maximum bounds every candidate, hence |Q2|.
SEARCH_OPTION = r'\{"search",.*?\{\.i64 = \d+\},\s*(\d+),\s*(\d+),\s*FLAGS\}'
DRAWS_PER_SIZE = 120

# The shader functions this model mirrors, whitespace-collapsed. A change to any
# of them must change the model below in the same commit.
PINNED = {
    "q2_to_pel": "return q >= 0 ? (q + 2) / 4 : -((2 - q) / 4);",
    "sdiv": "return a >= 0 ? a / d : -((-a) / d);",
    "smod": "return a >= 0 ? a % d : -((-a) % d);",
    "fold_add": "int q = qr.x + sdiv(a, d); int r = qr.y + smod(a, d); "
    "return ivec2(q + sdiv(r, d), smod(r, d));",
    "round_quotient": "int q = qr.x; int r = qr.y; if (q > 0 && r < 0) { q -= 1; r += d; } "
    "else if (q < 0 && r > 0) { q += 1; r -= d; } if (2 * abs(r) >= d) "
    "q += r > 0 ? 1 : -1; return q;",
}
PINNED_MAIN = (
    "for (uint i = 0u; i < threads; i++) { fx = fold_add(fx, s_px[i], d); "
    "fy = fold_add(fy, s_py[i], d); }"
)


def collapse(text: str) -> str:
    return " ".join(text.split())


def strip_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", " ", text, flags=re.S)


def function_body(text: str, name: str) -> str | None:
    """Body of `<type> name(...) { ... }` without nested braces past depth 8."""
    found = re.search(rf"\b\w+\s+{name}\s*\([^)]*\)\s*\{{", text)
    if found is None:
        return None
    depth, start = 1, found.end()
    for index in range(start, min(len(text), start + 4096)):
        depth += {"{": 1, "}": -1}.get(text[index], 0)
        if depth == 0:
            return collapse(text[start:index])
    return None


def check_pins(shader_text: str) -> list[str]:
    code = strip_comments(shader_text)
    failures = [
        f"shader {name}() changed; update the model in this test"
        for name, body in PINNED.items()
        if function_body(code, name) != body
    ]
    if PINNED_MAIN not in collapse(code):
        failures.append("shader main() partial fold changed; update the model")
    return failures


def define(text: str, name: str) -> str:
    found = re.search(rf"#define\s+{name}\s+(.+)", text)
    if found is None:
        raise ValueError(f"missing #define {name} in {C_SOURCE.name}")
    return found.group(1).strip()


def read_limits(c_text: str, shader_text: str, search_text: str) -> dict:
    """Constants the int32 bounds depend on, cross-checked between sources."""
    threads = int(define(c_text, "PEL_MC_PRED_THREADS"))
    shift = re.fullmatch(r"\(1 << (\d+)\)", define(c_text, "PEL_MC_PRED_MAX_BLOCKS"))
    spec = re.search(r"constant_id = 0\) const uint threads = (\d+);", shader_text)
    search = re.search(SEARCH_OPTION, c_text, re.S)
    clamps = (
        "clamp(cand_x, -search, search)",
        "clamp(0.5 * (sl - sr) / dx2, -0.5, 0.5)",
    )
    if shift is None or spec is None or search is None:
        raise ValueError(
            "cannot read PEL_MC_PRED_MAX_BLOCKS, threads or the search range"
        )
    if int(spec.group(1)) != threads:
        raise ValueError(
            f"shader threads {spec.group(1)} != C PEL_MC_PRED_THREADS {threads}"
        )
    if not all(clamp in search_text for clamp in clamps):
        raise ValueError(
            "search shader no longer clamps candidates or the sub-pel offset"
        )
    q2_max = round((int(search.group(2)) + 0.5) * 4)
    return {
        "threads": threads,
        "max_blocks": 1 << int(shift.group(1)),
        "q2_max": q2_max,
    }


def i32(value: int) -> int:
    if not INT32_MIN <= value <= INT32_MAX:
        raise OverflowError(value)
    return value


def tdiv(a: int, d: int) -> int:
    """C/GLSL division of non-negative operands."""
    return a // d


def model_q2_to_pel(q: int) -> int:
    return tdiv(i32(q + 2), 4) if q >= 0 else -tdiv(i32(2 - q), 4)


def sdiv(a: int, d: int) -> int:
    return tdiv(a, d) if a >= 0 else -tdiv(i32(-a), d)


def smod(a: int, d: int) -> int:
    return a % d if a >= 0 else -((-a) % d)


def fold_add(qr: tuple[int, int], a: int, d: int) -> tuple[int, int]:
    q = i32(qr[0] + sdiv(a, d))
    r = i32(qr[1] + smod(a, d))
    return i32(q + sdiv(r, d)), smod(r, d)


def round_quotient(qr: tuple[int, int], d: int) -> int:
    q, r = qr
    if q > 0 and r < 0:
        q, r = q - 1, i32(r + d)
    elif q < 0 and r > 0:
        q, r = q + 1, i32(r - d)
    if i32(2 * abs(r)) >= d:
        q += 1 if r > 0 else -1
    return q


Model = dict[str, Callable]
MODEL: Model = {"q2": model_q2_to_pel, "fold": fold_add, "round": round_quotient}


def model_mean(model: Model, field: list[int], threads: int) -> int:
    """main(): strided per-thread partials, then thread 0's fixed-order fold."""
    if not field:
        return 0
    parts = [i32(sum(field[t::threads])) for t in range(threads)]
    d, qr = i32(4 * len(field)), (0, 0)
    for part in parts:
        qr = model["fold"](qr, part, d)
    return model["round"](qr, d)


def host_q2_to_pel(q: int) -> int:
    value = q + 2 if q >= 0 else q - 2
    return int(math.copysign(abs(value) // 4, value)) if value else 0


def host_mean(total: int, n: int) -> int:
    """C lround((double)total / (4.0 * n)): half away from zero on the double."""
    if n <= 0:
        return 0
    quotient = float(total) / (4.0 * float(n))
    magnitude = math.floor(abs(quotient) + 0.5)
    return int(math.copysign(magnitude, quotient)) if magnitude else 0


def half_field(
    rnd: random.Random, n: int, q2_max: int, offset: int
) -> list[int] | None:
    """A field whose mean sits exactly at (or one Q2 unit off) a half-integer."""
    k = rnd.randint(-q2_max // 4, q2_max // 4 - 1)
    target = (2 * k + 1) * 2 * n + offset
    field = [target // n] * n
    field[0] += target - sum(field)
    return field if all(abs(v) <= q2_max for v in field) else None


def fields(q2_max: int) -> list[list[int]]:
    rnd = random.Random(SEED)  # noqa: S311 - seeded PRNG for reproducible fields, not cryptography
    out: list[list[int]] = [[]]
    edges = (-q2_max, q2_max, -2, 2, 0)
    for n in GRID_SIZES:
        for draw in range(DRAWS_PER_SIZE):
            kind = draw % 4
            if kind == 0:
                field = [rnd.randint(-q2_max, q2_max) for _ in range(n)]
            elif kind == 1:
                field = [rnd.choice(edges) for _ in range(n)]
            else:
                field = half_field(
                    rnd, n, q2_max, 0 if kind == 2 else rnd.choice((-1, 1))
                )
            if field is not None:
                out.append(field)
    return out


def mismatches(model: Model, limits: dict) -> list[str]:
    q2_max, threads = limits["q2_max"], limits["threads"]
    bad = [
        f"q2_to_pel({q}): model {model['q2'](q)} host {host_q2_to_pel(q)}"
        for q in range(-q2_max - 64, q2_max + 65)
        if model["q2"](q) != host_q2_to_pel(q)
    ]
    for field in fields(q2_max):
        got, want = model_mean(model, field, threads), host_mean(sum(field), len(field))
        if got != want:
            bad.append(f"mean n={len(field)} sum={sum(field)}: model {got} host {want}")
    return bad


def bound_failures(model: Model, limits: dict) -> list[str]:
    """int32 and double exactness at the largest grid the host accepts."""
    n, threads, q2_max = limits["max_blocks"], limits["threads"], limits["q2_max"]
    failures = []
    if q2_max * n >= 2**53 or (q2_max / 4 + 0.5) * 2.0**-53 >= 1 / (4 * n):
        failures.append(f"{n} blocks: the host double mean is no longer exact")
    per_thread = -(-n // threads)
    for sign in (1, -1):
        try:
            part, d, qr = i32(sign * q2_max * per_thread), i32(4 * n), (0, 0)
            for _ in range(threads):
                qr = model["fold"](qr, part, d)
            got = model["round"](qr, d)
        except OverflowError as error:
            failures.append(f"{n} blocks overflow int32 at {error}")
            continue
        want = host_mean(part * threads, n)
        if got != want:
            failures.append(f"{n} blocks, sign {sign}: model {got} host {want}")
    return failures


def check(shader_text: str, model: Model, limits: dict) -> list[str]:
    return (
        check_pins(shader_text)
        + mismatches(model, limits)
        + bound_failures(model, limits)
    )


def self_test(shader_text: str, limits: dict) -> int:
    """Each planted defect must be rejected; the clean inputs must pass."""
    planted_text = {
        "rounding tie": shader_text.replace("2 * abs(r) >= d", "2 * abs(r) > d"),
        "signed q2 division": shader_text.replace("-((2 - q) / 4)", "(q - 2) / 4"),
        "fold order": shader_text.replace(
            "fold_add(fx, s_px[i], d)", "fold_add(fx, s_px[0], d)"
        ),
    }

    def no_normalise(qr: tuple[int, int], d: int) -> int:
        q, r = qr
        return q + (1 if r > 0 else -1) if i32(2 * abs(r)) >= d else q

    planted_model = {
        "tie toward zero": {**MODEL, "round": lambda qr, _d: qr[0]},
        "no sign normalisation": {**MODEL, "round": no_normalise},
        "q2 rounds toward zero": {**MODEL, "q2": lambda q: int(q / 4)},
    }
    failures = [f"clean: {f}" for f in check(shader_text, MODEL, limits)]
    failures += [
        f"planted shader edit not rejected: {name}"
        for name, text in planted_text.items()
        if text == shader_text or not check_pins(text)
    ]
    failures += [
        f"planted model mutant not rejected: {name}"
        for name, model in planted_model.items()
        if not mismatches(model, limits)
    ]
    for failure in failures:
        print(failure, file=sys.stderr)
    if not failures:
        print(
            f"self-test: {len(planted_text)} shader edits and "
            f"{len(planted_model)} model mutants rejected"
        )
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Prove the mc predictor pass arithmetic."
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    shader_text = SHADER.read_text()
    try:
        limits = read_limits(
            C_SOURCE.read_text(), shader_text, SEARCH_SHADER.read_text()
        )
    except ValueError as error:
        print(f"mc predictor arithmetic: {error}", file=sys.stderr)
        return 1
    if args.self_test:
        return self_test(shader_text, limits)
    failures = check(shader_text, MODEL, limits)
    for failure in failures[:20]:
        print(failure, file=sys.stderr)
    if failures:
        return 1
    print(
        f"mc predictor arithmetic matches the host oracle: |Q2| <= {limits['q2_max']}, "
        f"{limits['threads']} threads, int32-exact up to {limits['max_blocks']} blocks"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
