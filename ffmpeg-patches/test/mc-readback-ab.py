#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Compare deferred mc readback with depth one on a single FFmpeg build.

Run with --ffmpeg PATH [--device N] or --self-test. Trim before upload so
short inputs exercise the status drain. The refusal case ends its input with
interlaced frames and requires every depth to emit the same frames before mc
fails. Keep showinfo after the direct
denoise consumer so it cannot interrupt the GPU handoff. Both runs use the
same search, so this proves only that the depth changes nothing;
mc-predictor-ab.py compares the field itself with another build.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
predictor = importlib.import_module("mc-predictor-ab")
handoff = importlib.import_module("mc-denoise-handoff-ab")
Run = handoff.Run


class Case(NamedTuple):
    """One bounded source and optional direct denoise consumer."""

    frames: int
    bsize: int | None = None
    lookahead: int | None = None


REFUSAL_FRAMES = 5
REFUSAL_SIZE = "320x192"
CASES = [Case(n, b) for n in (1, 2, 3, 8, 24) for b in (8, 16)]
CASES.extend(Case(24, lookahead=look) for look in (0, 1))


def argv_for(device: int, case: Case, depth: int, level: str) -> list[str]:
    """Collect motion blobs and framemd5 rows at log level `level`."""
    filters = f"pelorus_mc_vulkan=meta=1:async_depth={depth}"
    if case.bsize is not None:
        filters += f":bsize={case.bsize}"
    if case.lookahead is not None:
        filters += f",pelorus_denoise_vulkan=mc=1:lookahead={case.lookahead}"
    chain = f"format=yuv420p,hwupload,{filters},showinfo,hwdownload,format=yuv420p"
    return [
        "-nostats",
        *handoff.framemd5_args(device, "1280x720", case.frames, chain, level),
    ]


def merge_runs(blobs: Run, counters: Run) -> Run:
    """The run whose log holds the blobs, plus the counter lines of the other.

    The filters print their counters at the verbose level, where FFmpeg's
    reader thread also reports the end of the input. That message can land
    inside a payload, which blobs_from_log then refuses, so the blobs come from
    a second run at the info level with the same output."""
    if blobs.output != counters.output:
        raise ValueError("the info and verbose runs differ in their framemd5 rows")
    lines = [line for line in counters.log.splitlines() if "host_waits=" in line]
    return Run(blobs.output, "\n".join([blobs.log.rstrip("\n"), *lines, ""]))


def measure(binary: Path, device: int, case: Case, depth: int) -> Run:
    """Run one depth at both log levels and merge what each run provides."""
    blobs, counters = (
        handoff.run_filter(predictor, binary, argv_for(device, case, depth, level))
        for level in ("info", "verbose")
    )
    return merge_runs(blobs, counters)


def compare(base: Run, candidate: Run, case: Case, depth: int) -> None:
    """Check both runs against the input and compare their outputs in order."""
    for run, requested in ((base, 1), (candidate, depth)):
        handoff.counters(
            run.log, case.frames, depth=requested, chain=case.lookahead is not None
        )
    expected = handoff.frame_rows(base.output, case.frames)
    actual = handoff.frame_rows(candidate.output, case.frames)
    for index in range(case.frames):
        before, after = expected[index][0], actual[index][0]
        if before != after:
            field = "pts" if before.split(",")[2] != after.split(",")[2] else "framemd5"
            raise ValueError(f"frame {index} {field} differs: {before} vs {after}")
    reason = predictor.compare(
        predictor.frame_blobs(base.log, case.frames),
        predictor.frame_blobs(candidate.log, case.frames),
        case.frames,
    )
    if reason:
        raise ValueError(reason)


def run_case(binary: Path, device: int, case: Case) -> None:
    """Reuse the depth-one reference for every candidate in this case."""
    base = measure(binary, device, case, 1)
    for depth in (2, 3, 4) if case.lookahead is None else (4,):
        candidate = measure(binary, device, case, depth)
        try:
            compare(base, candidate, case, depth)
        except ValueError as exc:
            raise ValueError(f"depth {depth}: {exc}") from exc


def refusal_argv(device: int, depth: int) -> list[str]:
    """Progressive frames, then interlaced ones that mc refuses."""
    source = f"testsrc2=size={REFUSAL_SIZE}:rate=30"
    good = f"{source},trim=end_frame={REFUSAL_FRAMES},format=yuv420p"
    bad = f"{source},trim=end_frame=3,format=yuv420p,setparams=field_mode=tff"
    chain = (
        f"hwupload,pelorus_mc_vulkan=meta=1:async_depth={depth},"
        "hwdownload,format=yuv420p"
    )
    argv = handoff.framemd5_args(device, REFUSAL_SIZE, REFUSAL_FRAMES, chain, "error")
    argv[argv.index("-i") + 1] = f"{good}[a];{bad}[b];[a][b]concat=n=2:v=1"
    return argv


def check_refusal(code: int, run: Run, base: Run) -> None:
    """FFmpeg must fail on the refused frame, after the same rows as `base`."""
    if code == 0:
        raise ValueError("FFmpeg exit 0 on a refused frame")
    if "interlaced input" not in run.log:
        raise ValueError(f"no interlace refusal in the log {run.log[-400:]}")
    handoff.frame_rows(run.output, REFUSAL_FRAMES)
    if run.output != base.output:
        raise ValueError("rows before the refusal differ from depth 1")


def run_refusal(binary: Path, device: int) -> None:
    """Every depth emits all frames that precede a refused one."""
    base = None
    for depth in (1, 2, 3, 4):
        result = predictor.run_ffmpeg(
            predictor.ffmpeg_argv(binary) + refusal_argv(device, depth),
            predictor.RUN_TIMEOUT_S,
            env=predictor.env_for(binary),
            merge_stderr=False,
        )
        run = Run(result.stdout, result.stderr)
        base = base or run
        try:
            check_refusal(result.returncode, run, base)
        except ValueError as exc:
            raise ValueError(f"depth {depth}: {exc}") from exc


def self_test_refusal() -> int:
    """Each way the refusal case can go wrong is reported; return the count."""
    rows = [f"0, {i}, {i}, 1, 16, " + str(i) * 32 + "\n" for i in range(REFUSAL_FRAMES)]
    good = Run("".join(rows), "pelorus_mc_vulkan: interlaced input is not supported\n")
    check_refusal(234, good, good)
    plants = (
        ("exit 0", 0, good),
        ("no interlace refusal", 234, Run(good.output, "")),
        ("4 hashes", 234, Run("".join(rows[:-1]), good.log)),
        ("rows before", 234, Run(good.output.replace("0000", "aaaa", 1), good.log)),
    )
    for reason, code, planted in plants:
        try:
            check_refusal(code, planted, good)
        except ValueError as exc:
            if reason in str(exc):
                continue
            raise
        raise ValueError(f"accepted plant: {reason}")
    return len(plants)


def self_test_merge(output: str, blob_log: str, counter_log: str) -> None:
    """Blobs survive a payload torn in the verbose log; unequal rows do not merge."""
    reader = "EOF while reading input\n[in#0/lavfi @ 0x2] Terminating thread\n"
    torn = blob_log.replace("7365", reader + "[Parsed_showinfo_3 @ 0x1] 7365", 1)
    if torn == blob_log:
        raise ValueError("the torn log equals the whole one")
    merged = merge_runs(Run(output, blob_log), Run(output, torn + counter_log))
    if merged != Run(output, blob_log + counter_log):
        raise ValueError("merged log is not the info log plus the counters")
    try:
        merge_runs(Run(output, blob_log), Run(output + "\n", counter_log))
    except ValueError:
        return
    raise ValueError("merged runs with different framemd5 rows")


def self_test() -> None:
    """Require each planted defect to trigger its own diagnostic."""
    rows = [f"0, {i}, {i}, 1, 16, " + str(i) * 32 + "\n" for i in range(2)]
    output = "".join(rows)
    blobs = [predictor.toy_blob(b"first"), predictor.toy_blob(b"second")]
    mc = "pelorus_mc_vulkan: frames=2 host_waits=2 max_pending=2\n"
    dn = "pelorus_denoise_vulkan: frames=2 host_waits=0 gpu_mv_handoffs=2 mv_fallbacks=0\n"
    log = predictor.canned_log(blobs) + mc + dn
    base = Run(output, log.replace("pending=2", "pending=1"))
    good = Run(output, log)
    case = Case(2, lookahead=1)
    compare(base, good, case, 2)
    compare(base, good, case, 4)
    compare(base, good, Case(2, 8), 2)
    second = predictor.frame_line(1) + "\n"
    moved = log.replace(second, "").replace(mc, second + mc)
    empty = (
        f"[Parsed_showinfo_3 @ 0x1] UUID={predictor.PELORUS_UUID}\n"
        "[Parsed_showinfo_3 @ 0x1] User Data=00\n[Parsed_showinfo_3 @ 0x1] \n"
    )
    owners = "Pelorus blobs on frames [0, 0], expected one on each of 2"
    plants = (
        (owners, Run(output, moved)),
        (owners, Run(output, log.replace(second, ""))),
        ("refused at log lines [6]", Run(output, log.replace(second, empty + second))),
        ("refused at log lines [11]", Run(output, log + empty.splitlines(True)[0])),
        ("frame 0 differs", Run(output, predictor.canned_log(blobs[::-1]) + mc + dn)),
        ("1 hashes", Run(rows[0], log)),
        ("pts", Run(output.replace("0, 1, 1,", "0, 1, 7,"), log)),
        ("framemd5", Run(output.replace("0000", "aaaa", 1), log)),
        ("host_waits=1", Run(output, log.replace("waits=2", "waits=1"))),
        ("max_pending=1", base),
        ("missing or duplicate mc", Run(output, log.replace(mc, ""))),
        ("mv_fallbacks=1", Run(output, log.replace("fallbacks=0", "fallbacks=1"))),
        ("gpu_mv_handoffs=1", Run(output, log.replace("handoffs=2", "handoffs=1"))),
        ("missing or duplicate denoise", Run(output, log.replace(dn, ""))),
    )
    self_test_merge(output, predictor.canned_log(blobs), mc + dn)
    missed = []
    for reason, planted in plants:
        try:
            compare(base, planted, case, 2)
        except ValueError as exc:
            if reason in str(exc):
                continue
            raise
        missed.append(reason)
    if missed:
        raise ValueError(f"accepted plants: {missed}")
    count = len(plants) + self_test_refusal()
    print(f"self-test: canned comparisons passed, rejected {count} plants")


def main() -> int:
    """Select the offline self-test or the one-build Vulkan comparison."""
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
    binary = predictor.resolve_ffmpeg_bin(args.ffmpeg)
    if binary is None:
        parser.error("FFmpeg binary not found")
    failed = False
    for case in CASES:
        try:
            run_case(binary, args.device, case)
            print(f"ok {case}")
        except (ValueError, OSError) as exc:
            print(f"FAIL {case} {exc}", file=sys.stderr)
            failed = True
    try:
        run_refusal(binary, args.device)
        print("ok refused frame after progressive ones")
    except (ValueError, OSError) as exc:
        print(f"FAIL refused frame {exc}", file=sys.stderr)
        failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
