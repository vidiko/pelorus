#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Compare side-data and GPU motion taps on one FFmpeg build.

Run with --ffmpeg PATH [--device N] or --self-test. The null filter forces
the reference path. Only output pixels are hashed, since the reference also
carries motion side data. host_waits counts explicit ff_vk_exec_wait calls.
Exec reuse and teardown can still block.
"""

from __future__ import annotations

import argparse
import importlib
import re
import sys
from itertools import product
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

# The last field is denoise lookahead: 1 holds a frame while mc publishes the
# next one, which exercises the per-link sequence lookup of the handoff ring.
CASES = tuple(product(("1920x1080", "3840x2160"), (16, 32), (1, 8), (0, 1)))
WARNING = "motion handoff unavailable (input filter is null); using the PEL_SEC_MOTION side-data path"
MC = re.compile(
    r"pelorus_mc_vulkan: frames=([1-9]\d*) host_waits=(\d+) max_pending=(\d+)\s*$",
    re.M,
)
DENOISE = re.compile(
    r"pelorus_denoise_vulkan: frames=([1-9]\d*) host_waits=(\d+) "
    r"gpu_mv_handoffs=(\d+) mv_fallbacks=(\d+)\s*$",
    re.M,
)
FRAME = re.compile(r"^\s*0,\s*-?\d+,\s*-?\d+,\s*\d+,\s*\d+,\s*([0-9a-f]{32})(?:,.*)?$")


class Run(NamedTuple):
    """Keep framemd5 rows separate from verbose log lines."""

    output: str
    log: str


def argv_for(
    device: int, size: str, bsize: int, frames: int, lookahead: int, direct: bool
) -> list[str]:
    """Trim before upload so the counters and frame hashes cover the same input."""
    route = "meta=0" if direct else "meta=1,null"
    filters = (
        f"format=yuv420p,hwupload,pelorus_mc_vulkan=bsize={bsize}:{route},"
        f"pelorus_denoise_vulkan=mc=1:lookahead={lookahead},hwdownload,format=yuv420p"
    )
    return ["-nostats", *framemd5_args(device, size, frames, filters)]


def framemd5_args(
    device: int, size: str, frames: int, filters: str, level: str = "verbose"
) -> list[str]:
    """Use a bounded moving source and preserve output timestamps.

    Callers add -nostats, so check-showinfo-nostats.py sees it beside showinfo.
    """
    source = f"testsrc2=size={size}:rate=30,scroll=horizontal=-0.003:vertical=0.002"
    return [
        "-hide_banner",
        "-nostdin",
        "-v",
        level,
        "-init_hw_device",
        f"vulkan=pelorus_vk:{device}",
        "-filter_hw_device",
        "pelorus_vk",
        "-f",
        "lavfi",
        "-i",
        f"{source},trim=end_frame={frames}",
        "-vf",
        filters,
        "-fps_mode",
        "passthrough",
        "-f",
        "framemd5",
        "-",
    ]


def frame_rows(output: str, frames: int) -> list[re.Match[str]]:
    """Validate every video row and retain both timestamps and packet hashes."""
    values = []
    for line in output.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        match = FRAME.fullmatch(line)
        if not match:
            raise ValueError(f"invalid framemd5 row {line[:100]}")
        values.append(match)
    if len(values) != frames:
        raise ValueError(f"got {len(values)} hashes, expected {frames}")
    return values


def counters(log: str, frames: int, *, depth: int = 0, chain: bool = True) -> None:
    """Check one active instance. Depth zero denotes the meta=0 path."""
    mc = MC.findall(log)
    if len(mc) != 1:
        raise ValueError("missing or duplicate mc counters")
    count, waits, peak = map(int, mc[0])
    if count != frames:
        raise ValueError("mc counter frame count mismatch")
    if waits != (frames if depth else 0):
        raise ValueError(f"mc host_waits={waits}")
    if peak != min(depth or 1, frames):
        raise ValueError(f"mc max_pending={peak} at depth {depth}")
    if not chain:
        return
    denoise = DENOISE.findall(log)
    if len(denoise) != 1:
        raise ValueError("missing or duplicate denoise counters")
    processed, _, hits, misses = map(int, denoise[0])
    if processed != frames:
        raise ValueError("denoise counter frame count mismatch")
    # mc pushes a ring entry for every frame, the first included (its zero
    # field), so a direct chain takes the GPU path for every frame.
    if hits != frames or misses:
        raise ValueError(f"gpu_mv_handoffs={hits} mv_fallbacks={misses}")


def compare(reference: Run, direct: Run, frames: int) -> None:
    """Require the reference warning, direct GPU use and identical pixels."""
    if reference.log.count(WARNING) != 1:
        raise ValueError("expected one fallback warning")
    counters(direct.log, frames)
    expected = frame_rows(reference.output, frames)
    actual = frame_rows(direct.output, frames)
    for index in range(frames):
        if expected[index][1] != actual[index][1]:
            raise ValueError(f"frame {index} differs")


def run_filter(runner: ModuleType, binary: Path, args: list[str]) -> Run:
    """Reuse the predictor A/B runner's process deadline and kept-build setup."""
    result = runner.run_ffmpeg(
        runner.ffmpeg_argv(binary) + args,
        runner.RUN_TIMEOUT_S,
        env=runner.env_for(binary),
        merge_stderr=False,
    )
    if result.returncode:
        detail = result.stderr or result.stdout
        raise ValueError(f"FFmpeg exit {result.returncode} {detail[-400:]}")
    return Run(result.stdout, result.stderr)


def run_case(
    runner: ModuleType, binary: Path, device: int, case: tuple[str, int, int, int]
) -> None:
    """Compare the forced fallback and the direct chain on the same input."""
    runs = [
        run_filter(runner, binary, argv_for(device, *case, direct))
        for direct in (False, True)
    ]
    compare(runs[0], runs[1], case[2])


def matches(argv: list[str], case: tuple[str, int, int, int], route: str) -> bool:
    """Check that the requested source, trim and motion path reach FFmpeg."""
    size, bsize, frames, lookahead = case
    source = argv[argv.index("-i") + 1]
    chain = argv[argv.index("-vf") + 1]
    path = (
        f"pelorus_mc_vulkan=bsize={bsize}:{route},"
        f"pelorus_denoise_vulkan=mc=1:lookahead={lookahead},"
    )
    return (
        f"size={size}:" in source
        and source.endswith(f"trim=end_frame={frames}")
        and path in chain
    )


def self_test() -> None:
    """Exercise comparison and counter boundaries with canned FFmpeg output."""
    for case in CASES:
        for direct, route in ((True, "meta=0"), (False, "meta=1,null")):
            if not matches(argv_for(0, *case, direct), case, route):
                raise ValueError(f"incorrect arguments for {case} {route}")
            if matches(argv_for(0, *case, not direct), case, route):
                raise ValueError(f"accepted reversed route for {case} {route}")
            flipped = (*case[:3], 1 - case[3])
            if matches(argv_for(0, *flipped, direct), case, route):
                raise ValueError(f"accepted wrong lookahead for {case} {route}")
    row = "0, 0, 0, 1, 3110400, " + "a" * 32 + "\n"
    output = "#stream#, dts, pts, duration, size, hash\n" + row * 8
    log = (
        "[mc] pelorus_mc_vulkan: frames=8 host_waits=0 max_pending=1\n"
        "[dn] pelorus_denoise_vulkan: frames=8 host_waits=0 gpu_mv_handoffs=8 mv_fallbacks=0\n"
    )
    base, gpu = Run(output, WARNING), Run(output, log)
    compare(base, gpu, 8)
    boundary = log.replace("handoffs=8 mv_fallbacks=0", "handoffs=7 mv_fallbacks=1")
    compare(Run(row, WARNING), Run(row, log.replace("=8", "=1")), 1)
    plants = (
        ("frame 0 differs", base, Run(output.replace("aa", "ab", 1), log)),
        ("fallback warning", Run(output, ""), gpu),
        ("fallback warning", Run(output, WARNING * 2), gpu),
        ("host_waits=1", base, Run(output, log.replace("waits=0", "waits=1", 1))),
        ("gpu_mv_handoffs", base, Run(output, boundary)),
        ("gpu_mv_handoffs", base, Run(output, log.replace("handoffs=8", "handoffs=7"))),
        ("missing or duplicate", base, Run(output, "")),
        ("missing or duplicate", base, Run(output, log.replace(" max_pending=1", ""))),
        ("max_pending=2", base, Run(output, log.replace("pending=1", "pending=2"))),
        ("counter frame count", base, Run(output, log.replace("frames=8", "frames=7"))),
        ("7 hashes", base, Run(row * 7, log)),
        ("invalid framemd5", base, Run("bad\n" + output, log)),
    )
    for reason, reference, direct in plants:
        try:
            compare(reference, direct, 8)
        except ValueError as exc:
            if reason in str(exc):
                continue
            raise
        raise ValueError(f"accepted plant {reason}")
    print(f"self-test: {len(CASES)} cases, rejected {len(plants)} plants")


def main() -> int:
    """Run offline plants or all resolution, block-size and frame-count pairs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--ffmpeg", help="path to the patched FFmpeg")
    parser.add_argument("--device", type=int, default=0, help="Vulkan device index")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if not args.ffmpeg or args.device < 0:
        parser.error("provide --ffmpeg PATH and a nonnegative device index")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    runner = importlib.import_module("mc-predictor-ab")
    binary = runner.resolve_ffmpeg_bin(args.ffmpeg)
    if binary is None:
        parser.error("FFmpeg binary not found")
    failed = False
    for case in CASES:
        try:
            run_case(runner, binary, args.device, case)
            print(f"ok {case}")
        except (ValueError, OSError) as exc:
            print(f"FAIL {case} {exc}", file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
