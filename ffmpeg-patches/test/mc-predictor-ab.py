#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""A/B the GPU predictor pass of pelorus_mc_vulkan against the host predictors.

ADR-0260 moved the mc search predictors (per-block prev_mv and the global mean
gpred) from the host to a GPU pass that must be bit-exact with the host form
(pel_mc_build_predictors in ffmpeg-patches/files/pelorus_mc_stats.h). Any
predictor difference changes the search, so two FFmpeg builds, a baseline
without the pass and a candidate with it, run the same clips through
pelorus_mc_vulkan=meta=1 and every frame's Pelorus blob (PEL_SEC_MOTION grid
and stats) must be byte-identical.

Usage:
  mc-predictor-ab.py --self-test
  mc-predictor-ab.py --baseline FFMPEG --candidate FFMPEG [--device N] [--frames N]

A build kept by build-and-run.sh (KEEP_DIR) has its libpelorus in lib/ next
to ffmpeg; that directory is put on LD_LIBRARY_PATH for that build's runs.

Exit codes: 0 every case identical; 1 a case differs or a run failed;
2 usage error or a binary not found.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
_recipes = importlib.import_module("doc-recipes-smoke")
_maps = importlib.import_module("analyze-maps-check")
run_ffmpeg, ffmpeg_argv = _recipes.run_ffmpeg, _recipes.ffmpeg_argv
resolve_ffmpeg_bin = _recipes.resolve_ffmpeg_bin
blobs_from_log, PELORUS_UUID = _maps.blobs_from_log, _maps.PELORUS_UUID

RUN_TIMEOUT_S = 300
FRAMES = 48  # below analyze-maps-check.MAX_BLOBS (64), so no blob is dropped
SOURCES = (
    # pan right and down: positive vectors
    ("pan-rd", "testsrc2=size=1280x720:rate=30,scroll=horizontal=0.004:vertical=0.002"),
    # pan left and up: negative vectors exercise the sign-magnitude rounding
    (
        "pan-lu",
        "testsrc2=size=1280x720:rate=30,scroll=horizontal=-0.003:vertical=-0.005",
    ),
)
OPTIONS = ("bsize=8:search=24", "bsize=16:search=24", "bsize=32:search=64")
CASES = [(f"{name}-{opts}", src, opts) for name, src in SOURCES for opts in OPTIONS]


def argv_for(
    binary: Path, device: int, source: str, options: str, frames: int
) -> list[str]:
    """One run: lavfi source, upload, mc with meta=1, showinfo prints each blob.

    trim caps the source, so exactly `frames` frames enter the filter: an
    output cap (-frames:v) let showinfo print one frame past it.
    """
    return ffmpeg_argv(binary) + [
        "-hide_banner",
        "-nostdin",
        "-nostats",
        "-v",
        "info",
        "-init_hw_device",
        f"vulkan=pelorus_vk:{device}",
        "-filter_hw_device",
        "pelorus_vk",
        "-f",
        "lavfi",
        "-i",
        f"{source},trim=end_frame={frames}",
        "-vf",
        f"format=yuv420p,hwupload,pelorus_mc_vulkan=meta=1:{options},showinfo",
        "-f",
        "null",
        "-",
    ]


def env_for(binary: Path) -> dict[str, str]:
    """The run environment; a kept build's lib/ goes first on LD_LIBRARY_PATH."""
    env = dict(os.environ)
    lib = binary.parent / "lib"
    if lib.is_dir():
        old = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib}{os.pathsep}{old}" if old else str(lib)
    return env


def first_diff(a: bytes, b: bytes) -> int:
    """Offset of the first differing byte, or the shorter length."""
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n


def compare(base: list[bytes], cand: list[bytes], frames: int) -> str | None:
    """None when both runs carry `frames` identical blobs, else a one-line reason."""
    for label, blobs in (("baseline", base), ("candidate", cand)):
        if len(blobs) != frames:
            return f"{label} run printed {len(blobs)} Pelorus blobs, expected {frames}"
    for idx in range(frames):
        if base[idx] != cand[idx]:
            off = first_diff(base[idx], cand[idx])
            return f"frame {idx} differs, first difference at byte offset {off}"
    return None


def frame_blobs(log: str, frames: int) -> list[bytes]:
    """The Pelorus blobs of `log` in frame order; ValueError unless showinfo
    printed exactly one after each of the frame lines 0 to `frames` - 1, or when
    the log reader refused a Pelorus payload."""
    owners: list[int | None] = []
    refused: list[int] = []
    blobs = blobs_from_log(log, refused=refused, owners=owners)
    if refused:
        raise ValueError(f"Pelorus payload refused at log lines {refused}")
    if owners != list(range(frames)):
        raise ValueError(
            f"Pelorus blobs on frames {owners}, expected one on each of {frames}"
        )
    return blobs


def run_case(
    binaries: tuple[Path, Path], device: int, case: tuple[str, str, str], frames: int
) -> str | None:
    """Run one case on both builds; None when identical, else the reason."""
    _, source, options = case
    blobs = []
    for label, binary in zip(("baseline", "candidate"), binaries):
        res = run_ffmpeg(
            argv_for(binary, device, source, options, frames),
            RUN_TIMEOUT_S,
            env=env_for(binary),
        )
        if res.returncode != 0:
            return f"{label} run failed (exit {res.returncode}): {res.stdout[-400:]}"
        try:
            blobs.append(frame_blobs(res.stdout, frames))
        except ValueError as exc:
            return f"{label} run: {exc}"
    return compare(blobs[0], blobs[1], frames)


def toy_blob(head: bytes) -> bytes:
    """`head` (at most 12 bytes) padded to a 16-byte image whose total_size
    field (bytes 12-15) holds 16, so the log reader's length check accepts it."""
    return head.ljust(12, b"\0") + (16).to_bytes(4, "little")


def frame_line(number: int) -> str:
    """The line showinfo prints for a frame before that frame's side data."""
    return f"[Parsed_showinfo_3 @ 0x1] n:{number:4} pts:{number:7} pts_time:{number}"


def canned_log(blobs: list[bytes], foreign: bool = False, orphan: bool = False) -> str:
    """A showinfo-shaped log holding one of `blobs` per frame, optionally with
    noise lines; each payload ends with the empty line showinfo prints after
    side data."""
    lines = []
    if orphan:
        lines.append("[Parsed_showinfo_3 @ 0x1] User Data=00ff")
    for number, blob in enumerate(blobs):
        lines.append(frame_line(number))
        if foreign:
            lines.append(
                "[Parsed_showinfo_3 @ 0x1] UUID=00000000-0000-0000-0000-000000000000"
            )
            lines.append("[Parsed_showinfo_3 @ 0x1] User Data=ffff")
            lines.append("[Parsed_showinfo_3 @ 0x1] ")
        lines.append(f"[Parsed_showinfo_3 @ 0x1] UUID={PELORUS_UUID}")
        lines.append(f"[Parsed_showinfo_3 @ 0x1] User Data={blob.hex()}")
        lines.append("[Parsed_showinfo_3 @ 0x1] ")
    return "\n".join(lines) + "\n"


def refusal_of(log: str, frames: int) -> str:
    """Why frame_blobs() rejects `log`, or an empty string."""
    try:
        frame_blobs(log, frames)
    except ValueError as exc:
        return str(exc).split(" at log")[0]
    return ""


def self_test() -> int:
    """Canned logs only: no GPU, no FFmpeg."""
    frames = [toy_blob(bytes([i, 1, 2, 3, 4, 5])) for i in range(3)]
    changed = list(frames)
    changed[1] = toy_blob(bytes([1, 1, 2, 3, 9, 5]))
    expect = [
        ("equal pair", compare(frames, list(frames), 3), None),
        (
            "changed byte",
            compare(frames, changed, 3),
            "frame 1 differs, first difference at byte offset 4",
        ),
        (
            "missing frame",
            compare(frames, frames[:2], 3),
            "candidate run printed 2 Pelorus blobs, expected 3",
        ),
        (
            "foreign uuid ignored",
            blobs_from_log(canned_log(frames, foreign=True)),
            frames,
        ),
        (
            "orphan user data ignored",
            blobs_from_log(canned_log(frames, orphan=True)),
            frames,
        ),
        ("clean log accepted", refusal_of(canned_log(frames), 3), ""),
        (
            "uuid without payload",
            refusal_of(
                canned_log(frames) + f"[Parsed_showinfo_3 @ 0x1] UUID={PELORUS_UUID}\n",
                3,
            ),
            "Pelorus payload refused",
        ),
        ("six cases", len(CASES), 6),
        (
            "source capped",
            [
                a
                for a in argv_for(Path("ffmpeg"), 0, "src", "o", 5)
                if a.startswith("src")
            ],
            ["src,trim=end_frame=5"],
        ),
        (
            "no output cap",
            "-frames:v" in argv_for(Path("ffmpeg"), 0, "src", "o", 5),
            False,
        ),
    ]
    for name, got, want in expect:
        if got != want:
            print(f"self-test FAIL {name}: got {got!r}, want {want!r}")
            return 1
    print(f"self-test: {len(expect)} cases ok")
    return 0


def main() -> int:
    """Parse arguments, then run the self-test or every A/B case."""
    ap = argparse.ArgumentParser(
        description="A/B the mc GPU predictor pass against the host form"
    )
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--baseline", help="FFmpeg build without the GPU predictor pass")
    ap.add_argument("--candidate", help="FFmpeg build with the GPU predictor pass")
    ap.add_argument("--device", type=int, default=0, help="Vulkan device index")
    ap.add_argument("--frames", type=int, default=FRAMES)
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.baseline or not args.candidate or not 1 <= args.frames <= FRAMES:
        print(
            f"usage: --baseline PATH --candidate PATH [--frames 1..{FRAMES}]",
            file=sys.stderr,
        )
        return 2
    binaries = (resolve_ffmpeg_bin(args.baseline), resolve_ffmpeg_bin(args.candidate))
    if None in binaries:
        print("baseline or candidate ffmpeg not found", file=sys.stderr)
        return 2
    failed = 0
    for case in CASES:
        reason = run_case(binaries, args.device, case, args.frames)
        print(f"ok {case[0]}" if reason is None else f"DIFF {case[0]}: {reason}")
        failed += reason is not None
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
