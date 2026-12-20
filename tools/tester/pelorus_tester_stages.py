#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pelorus tester stage runners (ADR-0173, #227).

Loaded by `pelorus_tester_report.py`; not run on its own. Each runner takes the
report context and the stage spec and returns an outcome tuple
`(status, reason, log, legs)` where status is `pass`, `fail`, `not_run`,
`no_device` or `incomplete`, and legs is None or one record per encoder tried
(`pass`, `fail` or `not_run` with a reason; a QSV bitrate-control leg also names
its `rate_control`). Pass rules live in small pure functions
(`steering_verdict`, `graph_problems`, `blob_problems`, `brc_verdict`, ...) so
`self_test` can plant a failure for each rule without hardware.

Environment (read from `ctx["env"]`): `FFMPEG_BIN` (default `ffmpeg`),
`VULKAN_DEVICE` (FFmpeg Vulkan device index), `PELORUS_VALIDATE` (`auto`,
`1`, `0`; `1` fails closed when the validation layer is absent),
`PELORUS_TESTER_CACHE` (fixture cache), `PELORUS_FORMAT_MATRIX` (script path
override), `VMAF_BIN` (bench scoring).
"""

import datetime
import hashlib
import importlib.util
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent

RULES = (
    "zc_hwdownload",
    "zc_hwupload",
    "zc_scale",
    "zc_graph_nonempty",
    "zc_host_transfer",
    "zc_encoder_frames",
    "zc_decoder_frames",
    "validate_fail_closed",
    "validation_absent_not_run",
    "encoder_absent_not_run",
    "vuid_unlisted",
    "vuid_expiry",
    "vuid_reference",
    "vuid_gate_every_stage",
    "steering_effect",
    "steering_decode",
    "steering_control",
    "steering_selfreport",
    "steering_baseline_defect",
    "sd_present",
    "sd_structure",
    "sd_decode_tap",
    "sd_pts",
    "sd_carrier_masking",
    "sd_integrity_count",
    "sd_integrity_bytes",
    "sd_integrity_stripped",
    "sd_strip_carriers",
    "sd_carrier_form",
    "sd_carrier_strict",
    "sd_reference_length",
    "sd_reference_not_carrier_fail",
    "brc_bitrate",
    "brc_decode",
    "brc_extbrc_engaged",
    "brc_no_huc",
    "brc_hw_refused",
    "registration_missing",
    "suite_failure",
)

ENC_TIMEOUT_S = 180
MATRIX_TIMEOUT_S = 1800
BENCH_TIMEOUT_S = 1800
MAX_DEVICES = 8
MAX_SEI_NALS = 4096
MAX_SEI_MESSAGES = 64
STEER_FRAMES = (8, 16)
SIDEDATA_FRAMES = 4
VK_LAYER = "VK_LAYER_KHRONOS_validation"
VUID_RE = re.compile(r"VUID-[A-Za-z0-9_.-]+")
ALLOWLIST_PATH = REPO_ROOT / "ffmpeg-patches" / "test" / "vulkan-vuid-allowlist.txt"
ALLOWLIST_MAX_LINES = 500
REF_RE = re.compile(r"^(#\d+|VMAFx/[A-Za-z0-9_.-]+#\d+|https://\S+)$")
PELORUS_UUID = bytes.fromhex("e1d7c4a26b934f089a550f3c2db17e64")
# Zero-free carrier form of the blob (interop ABI 1.5, ADR-0183): this UUID, then
# the COBS-encoded blob image. NVENC writes every Pelorus blob this way.
CARRIER_UUID = bytes.fromhex("3f9b37b8fd9a4621920e9b78b55cf9b5")
def load_sibling(name):
    """Import a sibling module from tools/tester by module name."""
    path = HERE / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Import shared interop constants from tools/tester by file path (issue #500).
_CONSTS = load_sibling("pelorus_interop_consts")
PELORUS_MAGIC = _CONSTS.MAGIC
ABI_MAJOR = _CONSTS.ABI_MAJOR
HEADER_BYTES = _CONSTS.HEADER_BYTES
SEC_BANDING, SEC_VARIANCE = 1, 2
REQUIRED_SECTIONS = SEC_BANDING | SEC_VARIANCE
HEADER_FMT = "<8sHHIIHHQ"
BASE_HEADER_BYTES = struct.calcsize(HEADER_FMT)
if BASE_HEADER_BYTES > HEADER_BYTES:
    raise SystemExit("reader format longer than interop.h header: %d > %d"
                     % (BASE_HEADER_BYTES, HEADER_BYTES))
DIR_FMT = "<IIII"
FILTER_RE = re.compile(r"^Filter '([^']+)' formats:\s*$", re.M)
INSERT_RE = re.compile(r"auto-inserting filter '([^']+)' between")
TRANSFER_TYPES = ("hwdownload", "hwupload", "hwupload_cuda")
NATIVE_FILTERS = ("pelorus_deband_vulkan", "pelorus_denoise_vulkan", "pelorus_mc_vulkan")
MAX_GRAPH_LINES = 262144  # At most one line per byte of the report runner's log cap.
# Software formats used by the tester's chains and format matrix. Unknown hwmap
# destinations are not evidence of a host transfer; CUDA/VAAPI maps can stay on GPU.
HOST_FORMATS = frozenset(("yuv420p", "yuv420p10le", "yuv422p", "yuv444p", "nv12",
                          "p010le", "p016le", "rgba", "bgra", "rgb24", "gray"))
HWMAP_RE = re.compile(r"Configure hwmap (\w+) -> (\w+)\.")
SURFACE_RE = re.compile(r"\[hwupload @ (0x[0-9a-fA-F]+)\] Surface format is (\w+)\.")
HW_SURFACE_FORMATS = frozenset(("vulkan", "cuda", "vaapi", "qsv", "drm_prime"))

CODECS = {"h264": "h264", "hevc": "hevc", "av1": "obu"}
# Steering and zero-copy streams go into bitexact Matroska: the container keeps
# the AV1 sequence header (a raw OBU stream does not) and is reproducible.
MUX_ARGS = ["-fflags", "+bitexact", "-f", "matroska"]
# An AV1 encoder that fails its first encode with one of these has no AV1
# encode on this GPU or driver (NVENC before Ada, QSV before Arc).
NO_AV1_RE = re.compile(r"(?i)(no capable devices|codec not supported|unsupported|"
                       r"not supported|no usable encoding profile)")
STEER_OPTION = "pelorus_roi"
NOEFFECT_RE = re.compile(r"(continuing without ROI bias"
                         r"|regions asking for a lower QP[^\n]*clamped to \d+"
                         r"|pelorus_roi: [^\n]*\bdisabl(?:ed|ing)\b[^\n]*)")
# The steered encodes get ROI side data; the unsteered control gets none, because
# FFmpeg's stock QSV path applies ROI rectangles whatever -pelorus_roi says
# (h264_qsv on an Arc A380: research 0229).
FILTER_CHAIN = "pelorus_analyze_vulkan=roi=1"
CONTROL_CHAIN = "pelorus_analyze_vulkan=roi=0"
# Intel media driver packages; a QSV leg that fails with only the free one
# installed (a host run or a custom image: the tester-intel image ships the
# non-free one) says it may need the non-free one (ADR-0180); HEVC with the
# free driver failed on an A380 under xe without HuC (research 0229).
MEDIA_DRIVER_FREE = "intel-media-va-driver"
MEDIA_DRIVER_NONFREE = "intel-media-va-driver-non-free"
INTEL_LIBVA_DRIVER = "iHD"
# kind: vulkan = frames stay in VRAM to the encoder; hw = hwdownload to a
# hardware encoder; sw = hwdownload to a software encoder.
ENCODERS = (
    {"name": "h264_vulkan", "codec": "h264", "kind": "vulkan", "pix": "nv12", "args": ["-qp", "30"]},
    {"name": "hevc_vulkan", "codec": "hevc", "kind": "vulkan", "pix": "nv12", "args": ["-qp", "30"]},
    {"name": "av1_vulkan", "codec": "av1", "kind": "vulkan", "pix": "nv12", "args": ["-qp", "30"]},
    {"name": "h264_nvenc", "codec": "h264", "kind": "hw", "pix": "nv12",
     "args": ["-rc", "constqp", "-qp", "30"]},
    {"name": "hevc_nvenc", "codec": "hevc", "kind": "hw", "pix": "nv12",
     "args": ["-rc", "constqp", "-qp", "30"]},
    {"name": "av1_nvenc", "codec": "av1", "kind": "hw", "pix": "nv12",
     "args": ["-rc", "constqp", "-qp", "80"]},
    # QSV: -q:v selects CQP (the dense ROI path needs it); patch 0005 steers
    # h264_qsv and hevc_qsv, so av1_qsv shows as a not_run leg after its probe.
    {"name": "h264_qsv", "codec": "h264", "kind": "hw", "pix": "nv12", "args": ["-q:v", "30"]},
    {"name": "hevc_qsv", "codec": "hevc", "kind": "hw", "pix": "nv12", "args": ["-q:v", "30"]},
    {"name": "av1_qsv", "codec": "av1", "kind": "hw", "pix": "nv12", "args": ["-q:v", "30"]},
    {"name": "libsvtav1", "codec": "av1", "kind": "sw", "pix": "yuv420p",
     "args": ["-crf", "30", "-svtav1-params", "aq-mode=0"]},
    {"name": "libaom-av1", "codec": "av1", "kind": "sw", "pix": "yuv420p",
     "args": ["-crf", "30", "-cpu-used", "8"]},
)
# Encoders that can write the Pelorus blob as user-data-unregistered SEI with
# -udu_sei 1: NVENC (stock), QSV (patch 0019), Vulkan Video (patch 0020).
# "zero_free" marks the encoders that must write the zero-free carrier form
# (patch 0022, ADR-0183); every other one must write the plain blob. "strips" marks
# the encoders that may write a blob that exceeds their per-picture SEI budget
# without its per-cell maps: hevc_nvenc (patch 0022, ADR-0181) and the two QSV
# encoders (patch 0023, #286); no other encoder has a budget.
SEI_CARRIERS = (
    {"name": "hevc_nvenc", "codec": "hevc", "kind": "hw", "args": [], "strips": True,
     "zero_free": True},
    {"name": "h264_nvenc", "codec": "h264", "kind": "hw", "args": [], "zero_free": True},
    {"name": "hevc_qsv", "codec": "hevc", "kind": "hw", "args": [], "strips": True},
    {"name": "h264_qsv", "codec": "h264", "kind": "hw", "args": [], "strips": True},
    {"name": "hevc_vulkan", "codec": "hevc", "kind": "vulkan", "args": ["-qp", "30"]},
    {"name": "h264_vulkan", "codec": "h264", "kind": "vulkan", "args": ["-qp", "30"]},
)
# Cases of the side-data round trip (#284). Every case runs on every carrier; the
# flat ones make an analyze blob of mostly zero bytes, which NVENC truncates in its
# SEI NAL units; maps=0 is the small blob that always fits. "strips" on a carrier
# marks the one that may write the blob without its per-cell maps (ADR-0181).
SIDEDATA_CASES = (
    {"name": "gradient-default", "fixture": "synth-banding", "opts": ""},
    {"name": "flat-180p-maps1-cell32", "fixture": "synth-flat-180p", "opts": "maps=1:cell=32"},
    {"name": "flat-1080p-maps1-cell32", "fixture": "synth-flat-1080p", "opts": "maps=1:cell=32"},
    {"name": "flat-180p-maps0", "fixture": "synth-flat-180p", "opts": "maps=0"},
    {"name": "flat-1080p-maps0", "fixture": "synth-flat-1080p", "opts": "maps=0"},
)
# QSV bitrate-control legs of the steering stage (ADR-0180 decision 8): CBR at
# BRC_TARGET with a one-second buffer over the synth-motion fixture played
# BRC_LOOPS + 1 times (400 frames, 16 s). A leg passes when every frame decodes and
# the bitrate is within BRC_TOLERANCE of the target. cbr_extbrc asks oneVPL for its
# software bitrate control (-extbrc 1: the runtime picks each frame's QP and drives
# the driver in constant QP); cbr_hw leaves bitrate control to the hardware.
BRC_FIXTURE = "synth-motion"
BRC_TARGET = 1000000
BRC_TOLERANCE = 0.15
BRC_LOOPS = 7
BRC_RATE = ["-b:v", "1000k", "-maxrate", "1000k", "-bufsize", "1000k"]
BRC_CHAIN = "format=nv12,hwupload,pelorus_deband_vulkan,hwdownload,format=nv12"
EXTBRC_RE = re.compile(r"\bExtBRC: (\w+)")
# How the encoder reports a hardware bitrate-control encode that produced no frame
# on DG2 under xe, which loads no HuC firmware: the runtime's GPU Hang (-21) or
# device failed (-17), or an empty bitstream (ADR-0180 decision 8).
NO_HUC_RE = re.compile(r"Invalid FrameType:0\b|GPU Hang \(-21\)|device failed \(-17\)")
NO_HW_BRC_RE = re.compile(r"Selected ratecontrol mode is unsupported")
PROBLEM_RE = re.compile(r"(?i)\b(?:error|invalid|fail\w*|unsupported|hang)\b")
NO_HUC_REASON = ("hardware bitrate control needs HuC firmware, and the xe kernel driver loads "
                 "none on DG2 (Arc A-series): constant QP encodes, CBR does not")
# oneVPL honours ExtBRC for AV1 only through its EncTools look-ahead (LookAheadDepth > 0,
# vpl-gpu-rt av1ehw_base_enctools_com.h IsSwEncToolsImplicit, 25.1.4 and main); FFmpeg's
# av1_qsv sets no look-ahead by default.
AV1_EXTBRC_REASON = ("oneVPL applies -extbrc to AV1 only through its look-ahead tools, which "
                     "av1_qsv does not enable by default; on an A380 under xe the AV1 encode "
                     "with -extbrc 1 failed like hardware bitrate control")
DG2_PCI_PREFIX = "0x56"
MAX_RENDER_NODES = 64


def outcome(status, reason, log="", legs=None):
    return status, reason, log, legs


# ------------------------------------------------------------ pure rules

def validation_decision(mode, layer, need_layer, disabled=frozenset()):
    """Return (status or None, reason). None means the stage may go on."""
    if mode not in ("auto", "1", "0"):
        return "fail", "PELORUS_VALIDATE must be auto, 1 or 0, got %r" % mode
    if mode == "1" and not layer:
        if "validate_fail_closed" in disabled:
            return "not_run", "validation layer absent"
        return "fail", "PELORUS_VALIDATE=1 but %s is unavailable" % VK_LAYER
    if mode == "auto" and need_layer and not layer:
        if "validation_absent_not_run" in disabled:
            return None, ""
        return "not_run", ("%s is not installed; the matrix needs it (install it, or "
                           "set PELORUS_VALIDATE=0 to run without validation)" % VK_LAYER)
    return None, ""


def parse_allowlist(text, today, disabled=frozenset()):
    """Entries of the shared VUID allow-list that may match today.

    Line: `<VUID without prefix> | <reference> | <YYYY-MM-DD expiry>`. An entry with
    no reference, a malformed expiry or a past expiry never matches."""
    entries = []
    for line in text.splitlines()[:ALLOWLIST_MAX_LINES]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3 or not parts[0]:
            continue
        vuid, ref, expiry = parts
        if "vuid_reference" not in disabled and not REF_RE.match(ref):
            continue
        try:
            until = datetime.date.fromisoformat(expiry)
        except ValueError:
            continue
        if until < today and "vuid_expiry" not in disabled:
            continue
        entries.append({"vuid": vuid, "line": " | ".join(parts)})
    return entries


def vuid_gate(text, entries, disabled=frozenset()):
    """Split the VUIDs in a log into (unlisted, listed entry lines)."""
    by_name = {e["vuid"]: e["line"] for e in entries}
    unlisted, listed = [], []
    for found in sorted(set(VUID_RE.findall(text))):
        entry = by_name.get(found[len("VUID-"):])
        if entry is None and "vuid_unlisted" not in disabled:
            unlisted.append(found)
        elif entry is not None:
            listed.append(entry)
    return unlisted, listed


def load_allowlist(ctx):
    """Allow-list entries valid today; unreadable file means no entries (fail closed)."""
    if "allowlist" not in ctx:
        path = Path(ctx["env"].get("PELORUS_VUID_ALLOWLIST") or ALLOWLIST_PATH)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
        today = ctx.get("today") or datetime.date.today()
        ctx["allowlist"] = parse_allowlist(text, today, ctx["disabled"])
    return ctx["allowlist"]


def filter_type(name):
    """Filter type behind an instance name: Parsed_<type>_<n>, auto_<type>_<n>."""
    m = re.match(r"^(?:Parsed|auto)_(.+)_\d+$", name)
    return m.group(1) if m else name


def graph_filter_types(log):
    """Types of every filter in an ffmpeg -loglevel debug graph dump."""
    names = dict.fromkeys(FILTER_RE.findall(log) + INSERT_RE.findall(log))
    return [filter_type(n) for n in names]


def transfer_problems(log, sw_source, sw_encoder, disabled=frozenset()):
    """Classify transfers from nodes, surface formats, and format diagnostics.

    Hardware hops (hwupload instances, by address, with a hardware surface
    format) receive credit against the upload limit. A node without a surface
    diagnostic is counted as a host upload. Only explicit software hwmap
    destinations prove host access.
    """
    types = graph_filter_types(log)
    errs = []
    hops = {addr for addr, fmt in SURFACE_RE.findall(log) if fmt in HW_SURFACE_FORMATS}
    allowed_upload = int(sw_source) + len(hops)
    limits = {"hwdownload": ("zc_hwdownload", int(sw_encoder)),
              "hwupload": ("zc_hwupload", allowed_upload),
              "hwupload_cuda": ("zc_hwupload", 0), "scale": ("zc_scale", 0)}
    for ftype, (rule, allowed) in limits.items():
        count = types.count(ftype)
        if count > allowed and rule not in disabled:
            errs.append("graph has %d %s (allowed %d)" % (count, ftype, allowed))
    if "zc_host_transfer" in disabled:
        return errs
    lines = log.splitlines()
    if len(lines) > MAX_GRAPH_LINES:
        return errs + ["graph log exceeds transfer classifier line bound"]
    current = ""
    for line in lines[:MAX_GRAPH_LINES]:
        text = re.sub(r"^\[[^\]]+\] ?", "", line)
        node = FILTER_RE.fullmatch(text)
        if node:
            current = node.group(1)
        formats = re.fullmatch(r"\s+Pixel formats: (.+)", text)
        if formats and filter_type(current).endswith("_vulkan"):
            pixels = formats.group(1).split()
            if pixels and "vulkan" not in pixels:
                errs.append("%s has non-Vulkan Pixel formats: %s (host transfer)" %
                            (current, " ".join(pixels)))
        mapping = HWMAP_RE.search(text)
        if mapping and mapping.group(2) in HOST_FORMATS:
            errs.append("hwmap to system memory: " + mapping.group(0))
    return errs


def decoder_frames_problems(log, fmt, disabled=frozenset()):
    """Require the decoder's hardware format on the hop into Vulkan."""
    if fmt == "raw" or "zc_decoder_frames" in disabled:
        return []
    if fmt == "vaapi" and "Configure hwmap vaapi -> vulkan." in log:
        return []
    if fmt == "cuda" and any(surface == fmt for _, surface in SURFACE_RE.findall(log)):
        return []
    return ["decoder did not hand %s frames to the chain (host frames)" % fmt]


def encoder_frames_problems(log, encoder, hw_format, disabled=frozenset()):
    """Stage 7: require hardware frames context at the encoder."""
    if "zc_encoder_frames" in disabled:
        return []
    target = "Using input frames context (format %s) with %s encoder." % (hw_format, encoder)
    if target in log:
        return []
    return ["encoder %s did not receive %s frames (host frames)" % (encoder, hw_format)]


def graph_problems(log, sw_source, sw_encoder, expect=(), disabled=frozenset()):
    """Stage 7 pass rule: no unexpected transfer or scale in the filter graph.

    A software source may add one hwupload, a software encoder one hwdownload;
    anything beyond that, and any scale, is a host round trip."""
    types = graph_filter_types(log)
    if not types and "zc_graph_nonempty" not in disabled:
        return ["no filter graph in the debug log; the assertion has nothing to check"]
    errs = ["graph lacks expected filter %s" % e for e in expect
            if types and e not in types and "zc_graph_nonempty" not in disabled]
    return errs + transfer_problems(log, sw_source, sw_encoder, disabled)


def frames_from_size(size, width, height):
    """Frame count of a raw yuv420p dump; -1 when the size is not whole frames."""
    frame = width * height * 3 // 2
    return size // frame if frame and size % frame == 0 else -1


def steering_verdict(h, counts, notes="", disabled=frozenset(), errs=None):
    """Return (status, reason): pass, fail, or not_run for an inconclusive control.

    `h` maps none8, none8b, roi8, none16, roi16 to bitstream digests; `counts`
    maps the same keys (except none8b) to decoded frame numbers; `notes` is the
    steered encodes' log, searched for the encoder's own statement that it
    ignores the steering data (named in the reason, never silent); `errs` maps a
    key to the decoder's error line. An unsteered baseline that does not decode
    is an encoder or driver defect, a named not_run; a steered stream that does
    not decode is a failure."""
    errs = errs or {}
    want = {"none8": 8, "roi8": 8, "none16": 16, "roi16": 16}
    broken = [k for k in ("none8", "none16") if counts.get(k) != want[k]]
    if broken and "steering_baseline_defect" not in disabled:
        return "not_run", ("baseline output does not decode (encoder/driver defect): %s decoded "
                        "%s frames, expected %d; %s" % (broken[0], counts.get(broken[0]),
                                                       want[broken[0]], errs.get(broken[0], "no decoder output")))
    for key, n in want.items():
        if counts.get(key) != n and "steering_decode" not in disabled:
            return "fail", "%s decoded %s frames, expected %d" % (key, counts.get(key), n)
    if h["none8"] != h["none8b"] and "steering_control" not in disabled:
        return "not_run", "baseline encode is not deterministic; steering test inconclusive"
    same = [k for k in ("8", "16") if h["roi" + k] == h["none" + k]]
    said = NOEFFECT_RE.search(notes)
    if same and said and "steering_selfreport" not in disabled:
        return "not_run", "encoder reports it ignores the steering data: " + said.group(0)
    if same and "steering_effect" not in disabled:
        return "fail", "steering did not change the %s-frame bitstream" % "/".join(same)
    return "pass", "steering changes the bitstream at 8 and 16 frames; both decode"


def aggregate_legs(results, disabled=frozenset()):
    """results: list of (encoder, codec, state, note[, rate_control]). Return an outcome with one leg each.

    A bitrate-control leg (rate_control set) can fail the stage but never pass it alone."""
    parts = {"pass": [], "fail": [], "not_run": []}
    legs = []
    for name, codec, state, note, *rate in results:
        label = " ".join([name] + rate[:1])
        parts[state].append("%s (%s)" % (label, note) if note else label)
        legs.append({"encoder": name, "codec": codec, "status": state,
                     "reason": "" if state == "pass" else (note or "no reason given")[:400]})
        if rate:
            legs[-1]["rate_control"] = rate[0]
    text = "; ".join("%s: %s" % (k, ", ".join(v)) for k, v in parts.items() if v)
    if parts["fail"]:
        return outcome("fail", text, legs=legs)
    if not any(l["status"] == "pass" and "rate_control" not in l for l in legs):
        if "encoder_absent_not_run" in disabled:
            return outcome("pass", text, legs=legs)
        return outcome("not_run", "no usable encoder; " + text, legs=legs)
    return outcome("pass", text, legs=legs)


def brc_verdict(size, decoded, expected, fps, disabled=frozenset()):
    """Pass rule of a bitrate-control leg: every frame decodes and the bitrate of
    `size` bytes over `expected` frames is within BRC_TOLERANCE of BRC_TARGET."""
    if decoded != expected and "brc_decode" not in disabled:
        return "fail", "decoded %s of %d frames" % (decoded, expected)
    rate = size * 8.0 * fps / expected if expected else 0.0
    off = rate / BRC_TARGET - 1.0
    text = "%.0f kb/s, %+.1f%% off the %d kb/s target" % (rate / 1000, off * 100, BRC_TARGET // 1000)
    if abs(off) > BRC_TOLERANCE and "brc_bitrate" not in disabled:
        return "fail", "%s (allowed: within %d%%)" % (text, round(BRC_TOLERANCE * 100))
    return "pass", "%s; %d frames decode" % (text, expected)


def extbrc_problems(log, disabled=frozenset()):
    """An -extbrc 1 encode must report the runtime's software bitrate control as on."""
    seen = EXTBRC_RE.search(log)
    if "brc_extbrc_engaged" in disabled or (seen and seen.group(1) == "ON"):
        return []
    return ["-extbrc 1 was set but the encoder reports %s" % (
        seen.group(0) if seen else "no ExtBRC state")]


def hw_brc_failure(line, host, disabled=frozenset()):
    """(status, reason) of a hardware-CBR encode that failed while constant QP encodes.

    `host` is intel_render_host(): the no-HuC signature is a named not_run only on a
    DG2 bound to xe (or, unconfirmed, when the kernel driver cannot be read); a driver
    that refuses the mode is a named not_run; anything else is a fail."""
    if NO_HUC_RE.search(line) and "brc_no_huc" not in disabled:
        if host == "xe-dg2":
            return "not_run", "%s: %s" % (NO_HUC_REASON, line)
        if host == "unknown":
            return "not_run", ("hardware CBR fails as on DG2 under xe without HuC firmware, but "
                               "the GPU's kernel driver could not be read, so that cause is not "
                               "confirmed: " + line)
    if NO_HW_BRC_RE.search(line) and "brc_hw_refused" not in disabled:
        return "not_run", "the media driver offers no hardware bitrate control here: " + line
    return "fail", "hardware CBR fails while constant QP encodes: " + line


# ------------------------------------------------------------- SEI parsing

def split_nals(data):
    """Annex B NAL units (without start codes); bounded by MAX_SEI_NALS * 64."""
    marks = [m.start() for m in re.finditer(b"\x00\x00\x01", data)]
    nals = []
    for i, pos in enumerate(marks[:MAX_SEI_NALS * 64]):
        end = marks[i + 1] if i + 1 < len(marks) else len(data)
        nals.append(data[pos + 3:end].rstrip(b"\x00"))
    return nals


def nal_kind(nal, codec):
    """Return ('sei'|'vcl'|'other', payload offset)."""
    if not nal:
        return "other", 0
    if codec == "hevc":
        t = (nal[0] >> 1) & 0x3F
        return ("sei" if t in (39, 40) else "vcl" if t < 32 else "other"), 2
    t = nal[0] & 0x1F
    return ("sei" if t == 6 else "vcl" if t in (1, 5) else "other"), 1


def sei_varint(rbsp, pos):
    """0xFF-extended SEI value at pos: (value, next pos), or (None, end)."""
    val = 0
    for i in range(pos, len(rbsp)):
        val += rbsp[i]
        if rbsp[i] != 255:
            return val, i + 1
    return None, len(rbsp)


def sei_messages(rbsp):
    """Yield (payload type, payload bytes) of one SEI RBSP; bounded."""
    pos = 0
    for _ in range(MAX_SEI_MESSAGES):
        if pos >= len(rbsp) - 1:
            return
        ptype, pos = sei_varint(rbsp, pos)
        size, pos = sei_varint(rbsp, pos)
        if ptype is None or size is None:
            return
        yield ptype, rbsp[pos:pos + size]
        pos += size


def unescape_nal(body):
    """RBSP of a NAL unit body: each emulation prevention byte (0x03 after two zeros) removed."""
    out, zeros = bytearray(), 0
    for byte in body:
        if zeros >= 2 and byte == 3:
            zeros = 0
            continue
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


PAYLOAD_FORMS = {PELORUS_UUID: "blob", CARRIER_UUID: "carrier"}


def pelorus_blobs_per_frame(data, codec):
    """List, per coded picture, of the (form, bytes after the UUID) of the Pelorus payloads
    in its SEI NAL units; form is "blob" or "carrier" (decode with unwrap_payloads)."""
    frames, pending = [], []
    for nal in split_nals(data)[:MAX_SEI_NALS]:
        kind, skip = nal_kind(nal, codec)
        if kind == "sei":
            rbsp = unescape_nal(nal[skip:])
            pending.extend((PAYLOAD_FORMS[pl[:16]], pl[16:]) for t, pl in sei_messages(rbsp)
                           if t == 5 and pl[:16] in PAYLOAD_FORMS)
        elif kind == "vcl":
            frames.append(pending)
            pending = []
    return frames


def uncobs(data, strict=True):
    """Decode a carrier body (COBS, no delimiter) as pel_blob_unwrap() does: (image, None) or
    (None, why). Strict: no zero byte, no block past the end, no empty final block after a
    full one, an image at least as long as the header. strict=False (rule sd_carrier_strict
    off) keeps only what is needed to make progress."""
    out, pos, prev = bytearray(), 0, 0
    while pos < len(data):  # bounded: pos grows by the code byte, which is at least 1
        code = data[pos]
        if code == 0:
            return None, "zero code byte at offset %d" % pos
        if strict and code - 1 > len(data) - pos - 1:
            return None, "block at offset %d runs past the end" % pos
        if strict and pos + code == len(data) and code == 1 and prev == 0xFF:
            return None, "empty final block after a full one (non-canonical)"
        block = data[pos + 1:pos + code]
        if strict and 0 in block:
            return None, "zero byte in the block at offset %d" % pos
        out += block
        pos += code
        if code != 0xFF and pos < len(data):
            out.append(0)
        prev = code
    if strict and len(out) < HEADER_BYTES:
        return None, "decoded image of %d bytes is shorter than the header" % len(out)
    return bytes(out), None


def form_problem(wrong, total, zero_free, label):
    """NVENC must write the zero-free carrier, every other encoder the plain blob; one
    problem names how many of the Pelorus payloads are in the wrong form."""
    if not wrong:
        return None
    if zero_free:
        return ("%s: %d of %d Pelorus payloads in the plain blob form; NVENC truncates zero "
                "runs, so it must write the zero-free carrier (ADR-0183)" % (label, wrong, total))
    return ("%s: %d of %d Pelorus payloads in the zero-free carrier form, which only NVENC "
            "writes (ADR-0183)" % (label, wrong, total))


def unwrap_payloads(frames, zero_free, label, disabled=frozenset()):
    """(blob images per picture, problems) from per-picture (form, payload) lists: a carrier
    is decoded strictly; payloads in the wrong form for this encoder are one problem."""
    images, errs, wrong, total = [], [], 0, 0
    strict = "sd_carrier_strict" not in disabled
    for idx, payloads in enumerate(frames):
        pic = []
        for form, data in payloads[:MAX_SEI_MESSAGES]:
            total += 1
            wrong += (form == "carrier") != bool(zero_free)
            if form == "carrier":
                data, why = uncobs(data, strict)
                if data is None:
                    errs.append("%s picture %d: malformed zero-free carrier: %s" % (label, idx, why))
                    data = b""
            pic.append(data)
        images.append(pic)
    bad = form_problem(wrong, total, zero_free, label)
    if bad and "sd_carrier_form" not in disabled:
        errs.insert(0, bad)
    return images, errs


def header_errors(fields, length):
    magic, major, _minor, total, _mask, _count, hsize, _pts = fields
    errs = []
    if magic != PELORUS_MAGIC or major != ABI_MAJOR or hsize < HEADER_BYTES or hsize % 8:
        errs.append("header magic/abi/size wrong (abi_major %d)" % major)
    if total != length:
        errs.append("total_size %d != blob length %d" % (total, length))
    return errs


def directory_errors(blob, fields):
    _magic, _major, _minor, total, mask, count, hsize, _pts = fields
    ids, errs, dir_end = 0, [], hsize + 16 * count
    for i in range(min(count, 32)):
        raw = blob[hsize + 16 * i:hsize + 16 * i + 16]
        if len(raw) < 16:
            return errs + ["section directory truncated"]
        sid, off, size, _sm = struct.unpack(DIR_FMT, raw)
        ids |= sid
        if off < dir_end or off + size > total:
            errs.append("section %#x lies outside the blob" % sid)
    if ids != mask:
        errs.append("section_mask %#x != directory ids %#x" % (mask, ids))
    if (mask & REQUIRED_SECTIONS) != REQUIRED_SECTIONS:
        errs.append("banding and variance sections missing")
    return errs


def blob_problems(blob, disabled=frozenset()):
    """Structural check of one PelorusSideData blob; returns (problems, pts)."""
    if len(blob) < HEADER_BYTES:
        return ["blob shorter than the %d-byte header" % HEADER_BYTES], -1
    fields = struct.unpack(HEADER_FMT, blob[:BASE_HEADER_BYTES])
    errs = header_errors(fields, len(blob)) + directory_errors(blob, fields)
    return ([] if "sd_structure" in disabled else errs), fields[7]


def sidedata_problems(frames, n_expected, disabled=frozenset()):
    """Stage 6 pass rule over the blobs read back from the encoded bitstream."""
    present = [f for f in frames if f]
    if len(frames) != n_expected or len(present) != n_expected:
        if "sd_present" not in disabled:
            return ["%d of %d coded pictures carry a Pelorus blob (%d pictures)"
                    % (len(present), n_expected, len(frames))]
    errs, pts = [], []
    for idx, blobs in enumerate(frames):
        for blob in blobs[:8]:
            bad, p = blob_problems(blob, disabled)
            errs.extend("picture %d: %s" % (idx, b) for b in bad)
            pts.append(p)
    if len(set(pts)) != len(pts) and "sd_pts" not in disabled:
        errs.append("frame_pts echoes are not distinct: desynchronised side data")
    return errs


def decode_tap_problems(showinfo_text, n_expected, disabled=frozenset()):
    """Decoder must hand the blob back as frame side data on every picture."""
    if "sd_decode_tap" in disabled:
        return []
    frames = len(re.findall(r"\bn:\s*\d+\s+pts:", showinfo_text))
    uuids = showinfo_text.count(PELORUS_UUID_TEXT) + showinfo_text.count(CARRIER_UUID_TEXT)
    if frames != n_expected or uuids < n_expected:
        return ["decode tap saw %d frames with %d Pelorus blobs, expected %d each"
                % (frames, uuids, n_expected)]
    return []


# Integrity of the blob through the encoder (#284). The analyze filter attaches a
# blob to every frame; what the encoder writes and the decoder hands back must
# equal it byte for byte. The one legitimate difference is the maps-stripped form
# hevc_nvenc (patch 0022, ADR-0181) and hevc_qsv and h264_qsv (patch 0023) write
# when the blob does not fit their per-picture SEI budget. The offsets below mirror
# ffmpeg-patches/files/pelorus_sei_fit.h.
SEI_STRIPPABLE = 0xDF
SEI_MAX_SECTIONS = 32
SEI_DIR_ENTRY = 16
# (section bit, byte offset in the section of a uint32 map offset; the size follows)
SEI_MAP_FIELDS = ((1 << 0, 8), (1 << 1, 12), (1 << 1, 20), (1 << 4, 20), (1 << 6, 0))
PELORUS_UUID_TEXT = "UUID=e1d7c4a2-6b93-4f08-9a55-0f3c2db17e64"
CARRIER_UUID_TEXT = "UUID=3f9b37b8-fd9a-4621-920e-9b78b55cf9b5"
SHOWINFO_FRAME_RE = re.compile(r"\bn:\s*(\d+)\s+pts:")
SHOWINFO_DATA_RE = re.compile(r"User Data=([0-9a-fA-F]*)")


def showinfo_payloads(text):
    """Pelorus payloads per frame of a showinfo log, one list per `n:` line, each a
    (form, bytes after the UUID) pair: "blob" or "carrier" (ADR-0183).

    A frame can carry other user data SEI (h264_vulkan writes an encoder-version one on
    the first picture); only messages with a Pelorus UUID count."""
    frames, form = [], None
    for line in text.splitlines()[:200000]:
        if SHOWINFO_FRAME_RE.search(line):
            frames.append([])
            form = None
        elif "UUID=" in line:
            form = "blob" if PELORUS_UUID_TEXT in line else \
                "carrier" if CARRIER_UUID_TEXT in line else None
        else:
            hit = SHOWINFO_DATA_RE.search(line)
            if hit and frames and form:
                hexed = hit.group(1)
                frames[-1].append((form, bytes.fromhex(hexed[:len(hexed) & ~1])))
    return frames


def showinfo_blobs(text):
    """Pelorus blobs in the plain form (UUID excluded) per frame of a showinfo log: what
    the analyze filter attaches, read at the encoder's input."""
    return [[data for form, data in frame if form == "blob"] for frame in showinfo_payloads(text)]


def stripped_form(blob):
    """The blob without its per-cell maps, as hevc_nvenc writes it (pel_sei_scalar_len
    and pel_sei_strip_maps in pelorus_sei_fit.h): everything up to the end of the last
    section, map offset and size fields zeroed, total_size set to the new end. None when
    the blob is not a strippable ABI 1.x blob or nothing follows its sections."""
    if len(blob) < HEADER_BYTES or blob[:8] != PELORUS_MAGIC \
            or struct.unpack_from("<H", blob, 8)[0] != ABI_MAJOR:
        return None
    total, mask, count, hsize = struct.unpack_from("<IIHH", blob, 12)
    dir_end = hsize + count * SEI_DIR_ENTRY
    if mask & ~SEI_STRIPPABLE or total > len(blob) or hsize < HEADER_BYTES \
            or count > SEI_MAX_SECTIONS or dir_end > total:
        return None
    end, entries = dir_end, []
    for i in range(count):
        sid, off, size, _ = struct.unpack_from(DIR_FMT, blob, hsize + i * SEI_DIR_ENTRY)
        if not sid & SEI_STRIPPABLE or sid & (sid - 1) or off < dir_end \
                or size > total or off > total - size:
            return None
        entries.append((sid, off, size))
        end = max(end, off + size)
    if end >= total:
        return None
    out = bytearray(blob[:end])
    for sid, off, size in entries:
        for field_sid, at in SEI_MAP_FIELDS:
            if field_sid == sid and at + 8 <= size:
                out[off + at:off + at + 8] = bytes(8)
    struct.pack_into("<I", out, 12, end)
    return bytes(out)


def first_difference(a, b):
    """Offset of the first byte where a and b differ (the shorter length when one is a prefix)."""
    n = min(len(a), len(b))
    return next((i for i in range(n) if a[i] != b[i]), n)


def blob_pts(blob):
    """frame_pts echo of a blob, or None when the blob is too short to hold one."""
    return struct.unpack_from("<Q", blob, 24)[0] if len(blob) >= 32 else None


def pictures_by_pts(frames):
    """Pictures in display order: sorted by the frame_pts echo of their first blob,
    pictures without a blob last (a stream lists pictures in decode order)."""
    return sorted(frames, key=lambda f: (not f or blob_pts(f[0]) is None,
                                         blob_pts(f[0]) or 0 if f else 0))


def strips_allowed(car, disabled=frozenset()):
    """True where the maps-stripped blob is an accepted form: the carriers marked "strips".

    With sd_strip_carriers off, every carrier may strip."""
    return bool(car.get("strips", False)) or "sd_strip_carriers" in disabled


def blob_matches(want, got, strips, disabled):
    """(ok, stripped): got equals want, or is its maps-stripped form on a carrier that strips.

    With sd_integrity_stripped off, any shorter blob that parses counts as stripped."""
    if got == want:
        return True, False
    if not strips:
        return False, False
    if "sd_integrity_stripped" in disabled:
        return (len(got) < len(want) and not blob_problems(got)[0]), True
    return got == stripped_form(want), True


def integrity_problems(want, got, label, strips=False, disabled=frozenset()):
    """Compare what the analyze filter wrote (want) with what came back (got), per picture.

    Returns (problems, number of pictures carrying the maps-stripped form). A problem
    names the picture, the sizes and the first differing offset."""
    errs, stripped = [], 0
    if len(got) != len(want) and "sd_integrity_count" not in disabled:
        errs.append("%s: %d pictures, expected %d" % (label, len(got), len(want)))
    for idx, (w, g) in enumerate(zip(want, got)):
        if len(g) != len(w):
            if "sd_integrity_count" not in disabled:
                errs.append("%s picture %d: %d blobs, expected %d%s" % (
                    label, idx, len(g), len(w), " (blob missing)" if not g else ""))
            continue
        for wb, gb in zip(w, g):
            ok, was_stripped = blob_matches(wb, gb, strips, disabled)
            if ok:
                stripped += was_stripped
            elif "sd_integrity_bytes" not in disabled:
                errs.append("%s picture %d: blob %d bytes, expected %d, first difference at "
                            "offset %d%s" % (label, idx, len(gb), len(wb), first_difference(wb, gb),
                                             "" if strips or gb != stripped_form(wb)
                                             else " (maps stripped; this carrier does not strip)"))
    return errs, stripped


# ---------------------------------------------------------------- helpers

def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def first_line(text):
    lines = [l for l in text.splitlines() if l.strip() and "MESA:" not in l]
    return (lines[-1] if lines else "no output")[:200]


def encoder_error_line(text, name):
    """The first two lines FFmpeg logged for this encoder, else the last line of the log."""
    own = [l.split("]", 1)[-1].strip() for l in text.splitlines()[:2000] if "[%s @" % name in l]
    return ("%s: %s" % (name, "; ".join(own[:2])) if own else first_line(text))[:200]


def encoder_problem_line(text, name):
    """First line the encoder logged that names a problem; for a verbose log, where
    the encoder's first lines are its settings."""
    tag = "[%s @" % name
    own = [l.split("]", 1)[-1].strip() for l in text.splitlines()[:5000]
           if tag in l and PROBLEM_RE.search(l.split("]", 1)[-1])]
    return ("%s: %s" % (name, own[0]))[:200] if own else first_line(text)


def render_nodes(dev_root="/dev", sys_root="/sys"):
    """Bounded list of (node_name, vendor_hex) for render nodes under dev_root/dri."""
    try:
        dri = Path(dev_root, "dri")
        nodes = sorted(p.name for p in dri.iterdir() if p.name.startswith("renderD"))
    except OSError:
        return []
    result = []
    for node in nodes[:MAX_RENDER_NODES]:
        base = Path(sys_root, "class", "drm", node, "device")
        try:
            vendor = (base / "vendor").read_text(encoding="ascii").strip().lower()
            result.append((node, vendor))
        except (OSError, UnicodeDecodeError):
            continue
    return result


def intel_render_host(dev_root="/dev", sys_root="/sys"):
    """'xe-dg2' when an Intel DG2 render node (PCI id 0x56xx, linux
    include/drm/intel/pciids.h) under dev_root/dri is bound to xe; 'unknown' when no
    Intel render node can be read from sys_root; else 'other'."""
    intel_nodes = [node for node, vendor in render_nodes(dev_root, sys_root) if vendor == "0x8086"]
    if not intel_nodes:
        return "unknown"
    for node in intel_nodes:
        base = Path(sys_root, "class", "drm", node, "device")
        try:
            device = (base / "device").read_text(encoding="ascii").strip().lower()
            driver = (base / "driver").resolve().name
        except (OSError, UnicodeDecodeError):
            continue
        if device.startswith(DG2_PCI_PREFIX) and driver == "xe":
            return "xe-dg2"
    return "other"


def unusable(enc, text, why):
    """not_run leg for an encoder whose first encode failed; names a missing AV1 encoder.

    Only the encoder's own lines decide "no AV1 encode": another component's
    "not supported" (a VA-API probe, a filter) is no statement about AV1."""
    line = encoder_error_line(text, enc["name"]) if text else why
    if enc["codec"] == "av1" and NO_AV1_RE.search(line):
        return "not_run", "no AV1 encode on this GPU or driver: " + line
    return "not_run", "not usable on this host: " + line


def installed_media_drivers(ctx):
    """{package: version} of the Intel media drivers dpkg lists as installed; cached.

    Empty outside a Debian image (no dpkg-query): then no leg names a driver."""
    if "media_drivers" not in ctx:
        code, text, _ = ctx["run"](["dpkg-query", "-W", "-f", "${Package} ${Version} ${db:Status-Abbrev}\n",
                                    MEDIA_DRIVER_FREE, MEDIA_DRIVER_NONFREE], 30, ctx["env"])
        found = {}
        for line in text.splitlines()[:16] if code is not None else []:
            parts = line.split()
            if len(parts) >= 3 and parts[0] in (MEDIA_DRIVER_FREE, MEDIA_DRIVER_NONFREE) and parts[2] == "ii":
                found[parts[0]] = parts[1]
        ctx["media_drivers"] = found
    return ctx["media_drivers"]


def free_driver_leg(ctx, enc, state, note):
    """A QSV leg that cannot encode with only the free media driver names the driver it lacks."""
    drivers = installed_media_drivers(ctx) if enc["name"].endswith("_qsv") else {}
    if (state != "not_run" or note.startswith("no AV1 encode") or MEDIA_DRIVER_FREE not in drivers
            or MEDIA_DRIVER_NONFREE in drivers):
        return state, note
    return "not_run", ("%s did not encode with the free %s %s; it may need %s, which is not "
                       "installed (the tester-intel image ships it, ADR-0180; HEVC with the "
                       "free driver failed on an A380 under xe without HuC): %s" % (
                           enc["name"], MEDIA_DRIVER_FREE, drivers[MEDIA_DRIVER_FREE],
                           MEDIA_DRIVER_NONFREE, note))[:400]


def encoder_has_option(ctx, name, option):
    """Whether `ffmpeg -h encoder=<name>` lists -<option>; cached per encoder."""
    helps = ctx["ff"].setdefault("help", {})
    if name not in helps:
        code, text, _ = ctx["run"]([ctx["ff"]["bin"], "-hide_banner", "-h", "encoder=" + name],
                                   60, ctx["env"])
        helps[name] = text if code == 0 else ""
    return re.search(r"^\s*-%s\b" % re.escape(option), helps[name], re.M) is not None


def ffmpeg_info(ctx):
    """Cache the binary path, filters, encoders, hardware accelerators and bitstream filters."""
    if "ff" in ctx:
        return ctx["ff"]
    binary = shutil.which(ctx["env"].get("FFMPEG_BIN", "ffmpeg"))
    info = {
        "bin": binary,
        "filters": set(),
        "encoders": set(),
        "hwaccels": set(),
        "bsfs": set(),
    }
    for key in ("filters", "encoders", "hwaccels"):
        if binary:
            code, text, _ = ctx["run"](
                [binary, "-hide_banner", "-" + key], 60, ctx["env"]
            )
            rows = [l.split() for l in text.splitlines()[:5000]] if code == 0 else []
            if key == "hwaccels":
                info[key] = {r[0] for r in rows if len(r) == 1}
            else:
                info[key] = {r[1] for r in rows if len(r) > 1}
    if binary:
        code, text, _ = ctx["run"]([binary, "-hide_banner", "-bsfs"], 60, ctx["env"])
        if code == 0:
            info["bsfs"] = {l.strip().split()[0] for l in text.splitlines()[:5000]
                            if l.strip() and not l.startswith("Bitstream filters")}
    ctx["ff"] = info
    return info


def validation_layer(ctx):
    if "layer" not in ctx:
        code, text, _ = ctx["run"](["vulkaninfo"], 120, ctx["env"])
        ctx["layer"] = code == 0 and VK_LAYER in text
    return ctx["layer"]


def gpu_prologue(ctx, need_layer=False):
    """Common checks; returns an outcome to stop with, or None to go on."""
    mode = ctx["env"].get("PELORUS_VALIDATE", "auto")
    layer = validation_layer(ctx) if mode != "0" else False
    status, reason = validation_decision(mode, layer, need_layer, ctx["disabled"])
    if status:
        return outcome(status, reason)
    info = ffmpeg_info(ctx)
    if not info["bin"]:
        return outcome("not_run", "ffmpeg not found (set FFMPEG_BIN)")
    if "pelorus_analyze_vulkan" not in info["filters"]:
        return outcome("not_run", "this FFmpeg has no Pelorus filters; patched build required")
    return None


def device_indices(ctx):
    forced = ctx["env"].get("VULKAN_DEVICE", "")
    if forced.isdigit():
        return [int(forced)]
    hw = [i for i, d in enumerate(ctx["devices"]) if ctx["is_hardware"](d)]
    return hw[:MAX_DEVICES]


def ffrun(ctx, argv, timeout_s=ENC_TIMEOUT_S, env=None):
    """Run FFmpeg. With PELORUS_VALIDATE=1 the layer is on and every VUID is gated."""
    merged_env = dict(ctx["env"])
    if env:
        merged_env.update(env)
    validating = merged_env.get("PELORUS_VALIDATE") == "1"
    if validating:
        merged_env["VK_INSTANCE_LAYERS"] = VK_LAYER
    code, text, err = ctx["run"]([ffmpeg_info(ctx)["bin"]] + argv, timeout_s, merged_env)
    if validating:
        bad, ok = vuid_gate(text, load_allowlist(ctx), ctx["disabled"])
        ctx.setdefault("vuids", set()).update(bad)
        ctx.setdefault("vuid_hits", set()).update(ok)
    return code, text, err


def finish(ctx, result):
    """Gate Vulkan validation messages: an unlisted VUID fails the stage.

    A listed VUID passes through the shared allow-list and the reason names the
    entry (VUID, reference, expiry)."""
    bad, hits = ctx.pop("vuids", set()), ctx.pop("vuid_hits", set())
    status, reason, log, legs = result
    if bad and status != "no_device" and "vuid_gate_every_stage" not in ctx["disabled"]:
        return outcome("fail", ("%s; unlisted Vulkan validation VUIDs: %s" % (
            reason, ", ".join(sorted(bad)[:4])))[:900], log, legs)
    if hits:
        reason = "%s; allow-listed VUIDs: %s" % (reason, "; ".join(sorted(hits)[:3]))
    return outcome(status, reason[:900], log, legs)


def fixture_for(ctx, name):
    """(path, dims, outcome to stop with)."""
    fx = ctx["fixtures"]
    entries, err = fx.load_lock()
    entry = next((e for e in entries if e.get("name") == name), None)
    if err or entry is None:
        return None, None, outcome("incomplete", err or "fixture %s not in the lock" % name)
    cache = Path(ctx["env"].get("PELORUS_TESTER_CACHE") or fx.default_cache())
    run = lambda argv, t: ctx["run"](argv, t, ctx["env"])
    path, errs, absent = fx.ensure_offline(entry, cache, ffmpeg_info(ctx)["bin"], run)
    if path is None:
        return None, None, outcome("not_run" if absent else "fail", "; ".join(errs))
    return str(path), entry, None


def input_args(entry, path):
    return ["-f", "rawvideo", "-pix_fmt", entry["pixfmt"], "-s",
            "%dx%d" % (entry["width"], entry["height"]), "-framerate",
            str(entry["fps"]), "-i", path]


def chain_for(enc, steered=True):
    head = "format=%s,hwupload,%s" % (enc["pix"], FILTER_CHAIN if steered else CONTROL_CHAIN)
    if enc["kind"] == "vulkan":
        return head
    return "%s,hwdownload,format=%s" % (head, enc["pix"])


def encoder_env(enc):
    """Environment overrides needed by `enc` (QSV requires Intel iHD under libva)."""
    return {"LIBVA_DRIVER_NAME": INTEL_LIBVA_DRIVER} if enc["name"].endswith("_qsv") else {}


def encode(ctx, enc, dev, entry, src, frames, steered, out):
    """One encode; returns (ok, error line, log text)."""
    argv = ["-hide_banner", "-loglevel", "verbose" if steered else "error", "-y",
            "-init_hw_device", "vulkan=vk:%d" % dev, "-filter_hw_device", "vk"]
    argv += input_args(entry, src) + ["-frames:v", str(frames), "-vf", chain_for(enc, steered)]
    argv += ["-c:v", enc["name"]] + enc["args"]
    argv += ["-pelorus_roi", "1"] if steered else []
    argv += MUX_ARGS + [str(out)]
    code, text, err = ffrun(ctx, argv, env=encoder_env(enc))
    ok = code == 0 and Path(out).is_file() and Path(out).stat().st_size > 0
    return ok, err or first_line(text), text


def decoded_frames(ctx, stream, entry, out_raw):
    """Decode a stream to raw yuv420p; returns (frame count or -1, decoder error line)."""
    argv = ["-hide_banner", "-loglevel", "error", "-y", "-i", str(stream), "-f",
            "rawvideo", "-pix_fmt", "yuv420p", str(out_raw)]
    code, text, err = ffrun(ctx, argv)
    failed = [l.strip() for l in text.splitlines() if re.search(r"(?i)fail|corrupt|error|invalid", l)]
    line = (failed[0] if failed else first_line(text))[:160]
    if code != 0 or not Path(out_raw).is_file():
        return -1, err or line
    count = frames_from_size(Path(out_raw).stat().st_size, entry["width"], entry["height"])
    return count, line if count < 0 or failed else ""


def stage_dir(ctx, sid):
    d = Path(ctx["work"]) / sid
    d.mkdir(parents=True, exist_ok=True)
    return d


# -------------------------------------------------------- libpelorus suite

SUITE_TIMEOUT_S = 300


def find_build_dir(ctx):
    if "PELORUS_BUILD_DIR" in ctx["env"]:
        candidate = Path(ctx["env"]["PELORUS_BUILD_DIR"])
        return candidate if candidate.is_dir() and (candidate / "build.ninja").is_file() else None
    for name in ("build", "build-release"):
        candidate = REPO_ROOT / name
        if candidate.is_dir() and (candidate / "build.ninja").is_file():
            return candidate
    for opt_path in (Path("/opt/pelorus/build"), Path("/opt/pelorus-build")):
        if opt_path.is_dir() and (opt_path / "build.ninja").is_file():
            return opt_path
    return None


def run_libpelorus_suite(ctx, spec):
    """Run the fast test suite via Meson or test runner stub; report not_run when absent."""
    custom = ctx["env"].get("PELORUS_SUITE_CMD") or ctx["env"].get("PELORUS_SUITE_SCRIPT")
    if custom:
        code, text, err = ctx["run"]([custom], SUITE_TIMEOUT_S, ctx["env"])
        if err:
            return outcome("incomplete", err, text)
        if code != 0 and "suite_failure" not in ctx.get("disabled", frozenset()):
            return outcome("fail", "fast suite exit code %s" % code, text)
        return outcome("pass", "fast suite passed (%s)" % Path(custom).name, text)

    build_dir = find_build_dir(ctx)
    if build_dir is not None:
        meson = shutil.which(ctx["env"].get("MESON_BIN", "meson"))
        if not meson:
            return outcome("not_run", "meson binary not found to run fast suite in %s" % build_dir)
        argv = [meson, "test", "-C", str(build_dir), "--suite=fast", "--print-errorlogs"]
        code, text, err = ctx["run"](argv, SUITE_TIMEOUT_S, ctx["env"])
        if err:
            return outcome("incomplete", err, text)
        if code != 0 and "suite_failure" not in ctx.get("disabled", frozenset()):
            return outcome("fail", "fast suite exit code %s" % code, text)
        return outcome("pass", "fast suite passed (%s)" % build_dir.name, text)

    test_dir = ctx["env"].get("PELORUS_TEST_BIN_DIR")
    if test_dir and Path(test_dir).is_dir():
        binaries = sorted(p for p in Path(test_dir).iterdir() if p.is_file() and os.access(p, os.X_OK))
        if binaries:
            logs = []
            for b in binaries:
                code, text, err = ctx["run"]([str(b)], 60, ctx["env"])
                logs.append("=== %s ===\n%s" % (b.name, text))
                if err:
                    return outcome("incomplete", "%s: %s" % (b.name, err), "\n".join(logs))
                if code != 0 and "suite_failure" not in ctx.get("disabled", frozenset()):
                    return outcome("fail", "%s failed with exit code %s" % (b.name, code), "\n".join(logs))
            return outcome("pass", "all %d installed test binaries passed" % len(binaries), "\n".join(logs))

    return outcome("not_run", "fast suite artefact is absent (no Meson build directory or test binary found)")


# ------------------------------------------------------------ registration

def expected_pelorus_registrations(patches_dir=None):
    """Expected filter and BSF registration names derived from ffmpeg-patches/files."""
    if patches_dir is None:
        patches_dir = REPO_ROOT / "ffmpeg-patches" / "files"
    path = Path(patches_dir)
    filters = set()
    bsfs = set()
    if path.is_dir():
        for p in sorted(path.glob("vf_pelorus_*.c")):
            for m in re.finditer(r'\.p\.name\s*=\s*"([^"]+)"', p.read_text(encoding="utf-8")):
                filters.add(m.group(1))
        for p in sorted(path.glob("*_pelorus_fgs_bsf.c")):
            for m in re.finditer(r'\.p\.name\s*=\s*"([^"]+)"', p.read_text(encoding="utf-8")):
                bsfs.add(m.group(1))
        if not bsfs:
            for p in sorted(path.glob("*pelorus*bsf.c")):
                for m in re.finditer(r'\.p\.name\s*=\s*"([^"]+)"', p.read_text(encoding="utf-8")):
                    bsfs.add(m.group(1))
    return filters, bsfs


def run_registration(ctx, spec):
    """Ask kit FFmpeg for -filters and -bsfs; fail when any Pelorus registration is missing."""
    info = ffmpeg_info(ctx)
    if not info.get("bin"):
        return outcome("not_run", "ffmpeg not found (set FFMPEG_BIN)")
    exp_filters, exp_bsfs = expected_pelorus_registrations(
        ctx["env"].get("PELORUS_PATCHES_FILES"))
    if not exp_filters and not exp_bsfs:
        return outcome("not_run", "cannot find Pelorus filter/BSF sources to determine expected registrations")

    missing_filters = sorted(exp_filters - info["filters"])
    missing_bsfs = sorted(exp_bsfs - info.get("bsfs", set()))
    missing = missing_filters + missing_bsfs

    if missing and "registration_missing" not in ctx.get("disabled", frozenset()):
        lines = []
        if missing_filters:
            lines.append("missing filters: " + ", ".join(missing_filters))
        if missing_bsfs:
            lines.append("missing bitstream filters: " + ", ".join(missing_bsfs))
        reason = "; ".join(lines)
        log = "Missing Pelorus registrations:\n" + "\n".join("  " + m for m in missing)
        return outcome("fail", reason, log)

    total = len(exp_filters) + len(exp_bsfs)
    reason = "all %d Pelorus registrations present (%d filters, %d BSF)" % (
        total, len(exp_filters), len(exp_bsfs))
    log = ("Registered Pelorus filters:\n" + "\n".join("  " + f for f in sorted(exp_filters))
           + "\n\nRegistered Pelorus bitstream filters:\n" + "\n".join("  " + b for b in sorted(exp_bsfs)))
    return outcome("pass", reason, log)


# ------------------------------------------------------------ format matrix

def run_format_matrix(ctx, spec):
    stop = gpu_prologue(ctx, need_layer=True)
    if stop:
        return stop
    script = Path(ctx["env"].get("PELORUS_FORMAT_MATRIX") or
                  REPO_ROOT / "ffmpeg-patches" / "test" / "vulkan-format-matrix.sh")
    bash = shutil.which("bash")
    if not script.is_file() or not bash:
        return outcome("not_run", "format matrix script or bash not found: %s" % script.name)
    env = dict(ctx["env"], FFMPEG_BIN=ffmpeg_info(ctx)["bin"],
               OUTPUT_ROOT=str(stage_dir(ctx, "format_matrix")))
    devs = device_indices(ctx)
    if devs and "VULKAN_DEVICE" not in env:
        env["VULKAN_DEVICE"] = str(devs[0])
    code, text, err = ctx["run"]([bash, str(script)], MATRIX_TIMEOUT_S, env)
    if err:
        return outcome("incomplete", err, text)
    if code == 77:
        return outcome("no_device", "matrix script found no usable Vulkan device; " +
                       ctx.get("no_device_reason", "start the container with a GPU device"), text)
    mode = env.get("PELORUS_VALIDATE", "auto")
    note = "validation off (PELORUS_VALIDATE=0)" if mode == "0" else "validation layer on"
    if code != 0:
        return outcome("fail", "format matrix exit code %s" % code, text)
    return outcome("pass", "format matrix passed on device %s; %s" % (
        env.get("VULKAN_DEVICE", "default"), note), text)


# ----------------------------------------------------------- steering smoke

def steer_one(ctx, enc, devs, entry, src, work):
    """Run the five encodes of one encoder; returns (state, note)."""
    dev, outs, logs, why, text = None, {}, [], "no device", ""
    plan = (("none8", 8, False), ("none8b", 8, False), ("roi8", 8, True),
            ("none16", 16, False), ("roi16", 16, True))
    for dev_try in (devs if enc["kind"] == "vulkan" else devs[:1]):
        ok, why, text = encode(ctx, enc, dev_try, entry, src, 8, False, work / "probe.mkv")
        if ok:
            dev = dev_try
            break
    if dev is None:
        return free_driver_leg(ctx, enc, *unusable(enc, text, why))
    if not encoder_has_option(ctx, enc["name"], STEER_OPTION):
        return "not_run", ("%s encodes on device %d but has no -%s option in this FFmpeg; "
                           "the patch stack does not steer it" % (enc["name"], dev, STEER_OPTION))
    for key, frames, steered in plan:
        outs[key] = work / ("%s-%s.mkv" % (enc["name"], key))
        ok, why, text = encode(ctx, enc, dev, entry, src, frames, steered, outs[key])
        logs.append(text if steered else "")
        if not ok:
            return "fail", "%s encode failed: %s" % (key, why)
    return steer_judge(ctx, outs, "\n".join(logs), entry, work, dev)


def steer_judge(ctx, outs, notes, entry, work, dev):
    try:
        hashes = {k: digest(p) for k, p in outs.items()}
    except OSError as exc:
        return "fail", "cannot read an encoder output: %s" % exc.strerror
    decoded = {k: decoded_frames(ctx, p, entry, work / (k + ".raw"))
               for k, p in outs.items() if k != "none8b"}
    counts = {k: n for k, (n, _) in decoded.items()}
    errs = {k: e for k, (_, e) in decoded.items()}
    state, why = steering_verdict(hashes, counts, notes, ctx["disabled"], errs)
    return state, "%s on device %d" % (why, dev) if state == "pass" else why


def run_steering(ctx, spec):
    stop = gpu_prologue(ctx)
    if stop:
        return stop
    src, entry, stop = fixture_for(ctx, "synth-banding")
    if stop:
        return stop
    devs, work, results = device_indices(ctx), stage_dir(ctx, "steering_smoke"), []
    have = ffmpeg_info(ctx)["encoders"]
    for enc in ENCODERS:
        if enc["name"] not in have:
            results.append((enc["name"], enc["codec"], "not_run", "not built into this FFmpeg"))
        elif devs:
            results.append((enc["name"], enc["codec"]) + steer_one(ctx, enc, devs, entry, src, work))
    if devs:
        results += brc_legs(ctx, devs[0], work)
    return finish(ctx, aggregate_legs(results, ctx["disabled"]))


# ------------------------------------------------- QSV bitrate-control legs

def brc_legs(ctx, dev, work):
    """cbr_extbrc and cbr_hw legs for each QSV encoder this FFmpeg has (ADR-0180 decision 8)."""
    have = ffmpeg_info(ctx)["encoders"]
    qsv = [e for e in ENCODERS if e["name"].endswith("_qsv") and e["name"] in have]
    if not qsv:
        return []
    src, entry, stop = fixture_for(ctx, BRC_FIXTURE)
    results = []
    for enc in qsv:
        for mode, leg in (("cbr_extbrc", extbrc_leg), ("cbr_hw", hw_brc_leg)):
            if stop:
                state = "fail" if stop[0] == "fail" else "not_run"
                results.append((enc["name"], enc["codec"], state, stop[1], mode))
            else:
                results.append((enc["name"], enc["codec"]) + leg(ctx, enc, dev, entry, src, work) + (mode,))
    return results


def brc_encode(ctx, enc, dev, entry, src, out, rate_args):
    """One encode of the looped bitrate fixture through pelorus_deband_vulkan; (ok, why, log)."""
    frames = entry["frames"] * (BRC_LOOPS + 1)
    argv = ["-hide_banner", "-loglevel", "verbose", "-y", "-init_hw_device", "vulkan=vk:%d" % dev,
            "-filter_hw_device", "vk", "-stream_loop", str(BRC_LOOPS)] + input_args(entry, src)
    argv += ["-frames:v", str(frames), "-vf", BRC_CHAIN, "-c:v", enc["name"]] + rate_args
    argv += ["-f", CODECS[enc["codec"]], str(out)]
    code, text, err = ffrun(ctx, argv, env=encoder_env(enc))
    ok = code == 0 and Path(out).is_file() and Path(out).stat().st_size > 0
    return ok, err or (encoder_problem_line(text, enc["name"]) if text else "no output"), text


def decoded_count(ctx, stream):
    """Frames FFmpeg decodes from `stream` (framecrc lines): (count or -1, first error line)."""
    code, text, err = ffrun(ctx, ["-hide_banner", "-loglevel", "error", "-i", str(stream),
                                  "-f", "framecrc", "-"])
    lines = text.splitlines()[:100000]
    count = sum(1 for l in lines if re.match(r"^0,\s*-?\d+,", l))
    errors = [l.strip() for l in lines if l.strip() and not l.startswith(("0,", "#"))]
    if code != 0:
        return -1, (err or (errors[0] if errors else first_line(text)))[:160]
    return count, (errors[0] if errors else "")[:160]


def brc_judge(ctx, entry, out):
    """Bitrate and decode verdict of an encoded bitrate-control stream."""
    decoded, why = decoded_count(ctx, out)
    state, note = brc_verdict(Path(out).stat().st_size, decoded, entry["frames"] * (BRC_LOOPS + 1),
                              entry["fps"], ctx["disabled"])
    return state, ("%s; decoder: %s" % (note, why) if why and state == "fail" else note)


def brc_baseline(ctx, enc, dev, entry, src, work):
    """The encoder's constant-QP encode of the same input, (ok, why, log); cached per encoder."""
    cache = ctx.setdefault("brc_baseline", {})
    if enc["name"] not in cache:
        out = work / ("brc-%s-cqp.%s" % (enc["name"], CODECS[enc["codec"]]))
        cache[enc["name"]] = brc_encode(ctx, enc, dev, entry, src, out, enc["args"])
    return cache[enc["name"]]


def extbrc_leg(ctx, enc, dev, entry, src, work):
    """CBR with -extbrc 1: oneVPL's software bitrate control."""
    if enc["codec"] == "av1":
        return "not_run", AV1_EXTBRC_REASON
    if not encoder_has_option(ctx, enc["name"], "extbrc"):
        return "not_run", "%s has no -extbrc option in this FFmpeg" % enc["name"]
    out = work / ("brc-%s-extbrc.%s" % (enc["name"], CODECS[enc["codec"]]))
    ok, why, text = brc_encode(ctx, enc, dev, entry, src, out, BRC_RATE + ["-extbrc", "1"])
    if not ok:
        base_ok, base_why, _ = brc_baseline(ctx, enc, dev, entry, src, work)
        if not base_ok:
            return free_driver_leg(ctx, enc, *unusable(enc, "", base_why))
        return "fail", "CBR with -extbrc 1 fails while constant QP encodes: " + why
    errs = extbrc_problems(text, ctx["disabled"])
    return ("fail", errs[0]) if errs else brc_judge(ctx, entry, out)


def hw_brc_leg(ctx, enc, dev, entry, src, work):
    """CBR with the hardware's own bitrate control."""
    out = work / ("brc-%s-hw.%s" % (enc["name"], CODECS[enc["codec"]]))
    ok, why, _ = brc_encode(ctx, enc, dev, entry, src, out, BRC_RATE)
    if ok:
        return brc_judge(ctx, entry, out)
    base_ok, base_why, _ = brc_baseline(ctx, enc, dev, entry, src, work)
    if not base_ok:
        return free_driver_leg(ctx, enc, *unusable(enc, "", base_why))
    if "intel_host" not in ctx:
        ctx["intel_host"] = intel_render_host()
    return hw_brc_failure(why, ctx["intel_host"], ctx["disabled"])


# ------------------------------------------------------ side-data round trip

def sidedata_cases(ctx):
    """[(case, source path, fixture entry)] for the round trip, or an outcome to stop with."""
    cases = []
    for case in SIDEDATA_CASES:
        src, entry, stop = fixture_for(ctx, case["fixture"])
        if stop:
            return None, stop
        cases.append((case, src, entry))
    return cases, None


def run_sidedata(ctx, spec):
    stop = gpu_prologue(ctx)
    if stop:
        return stop
    cases, stop = sidedata_cases(ctx)
    if stop:
        return stop
    work, devs = stage_dir(ctx, "sidedata_roundtrip"), device_indices(ctx)
    have, results, refs = ffmpeg_info(ctx)["encoders"], [], {}
    for car in SEI_CARRIERS:
        if car["name"] not in have:
            results.append((car["name"], car["codec"], "not_run", "not built into this FFmpeg"))
        elif devs:
            results.append((car["name"], car["codec"]) + carrier_roundtrip(ctx, car, devs, cases, work, refs))
    harness = [r for r in results if r[2] == "incomplete"]
    results = [r for r in results if r[2] != "incomplete"]
    status, reason, log, legs = aggregate_legs(results, ctx["disabled"])
    if harness and status != "fail":
        return finish(ctx, outcome("incomplete", "; ".join("%s: %s" % (r[0], r[3]) for r in harness)[:1000]))
    if status == "not_run":
        reason = "no encoder carries SEI unregistered here; " + reason
    return finish(ctx, outcome(status, reason, log, legs))


def analyze_filter(opts):
    return "pelorus_analyze_vulkan" + ("=" + opts if opts else "")


def carrier_encode(ctx, car, devs, entry, src, out, sidedata=True, opts=""):
    """Encode on the first device that works; returns (dev, why).

    With sidedata the analyze filter runs and -udu_sei 1 is set; without, the
    baseline keeps the same input, deband and encoder but carries neither."""
    head = "format=nv12,hwupload," + (analyze_filter(opts) + "," if sidedata else "") \
        + "pelorus_deband_vulkan"
    chain = head if car["kind"] == "vulkan" else head + ",hwdownload,format=nv12"
    why = "no device"
    for dev in (devs if car["kind"] == "vulkan" else devs[:1]):
        argv = ["-hide_banner", "-loglevel", "error", "-y", "-init_hw_device",
                "vulkan=vk:%d" % dev, "-filter_hw_device", "vk"]
        argv += input_args(entry, src) + ["-frames:v", str(SIDEDATA_FRAMES), "-vf", chain]
        argv += ["-c:v", car["name"]] + car["args"] + (["-udu_sei", "1"] if sidedata else [])
        argv += ["-f", car["codec"], str(out)]
        code, text, err = ffrun(ctx, argv, env=encoder_env(car))
        if code == 0 and Path(out).is_file() and Path(out).stat().st_size > 0:
            return dev, ""
        why = (encoder_error_line(text, car["name"]) if text else err)[:160] or first_line(text)[:160]
    return None, why


def carrier_failure(ctx, car, devs, entry, src, work, why):
    """Classify a failed side-data encode against a baseline encode of the same input.

    not_run only when the baseline fails too (the host cannot encode); a baseline
    that encodes makes the side data the cause, which is a fail (ADR-0173)."""
    if "sd_carrier_masking" in ctx["disabled"]:
        return free_driver_leg(ctx, car, "not_run", "cannot encode on this host: " + why)
    base = work / ("sd-base-%s.%s" % (car["name"], car["codec"]))
    dev, base_why = carrier_encode(ctx, car, devs, entry, src, base, sidedata=False)
    if dev is None:
        return free_driver_leg(ctx, car, "not_run", "cannot encode on this host: " + base_why)
    return "fail", ("%s encodes without the side data but fails with it (device %d): %s" % (
        car["name"], dev, why))[:400]


def reference_problems(frames, n_expected, disabled=frozenset()):
    """Why a reference parsed from a showinfo log cannot be trusted, or []. Each picture
    must hold exactly one blob as long as the total_size in its own header: a log line
    interleaved into the hex dump (the stats line, tool 0.4.8 and earlier) or cut off by
    the capture leaves a shorter blob that passes for a complete one."""
    if "sd_reference_length" in disabled:
        return []
    errs = []
    if len(frames) != n_expected or not all(len(f) == 1 for f in frames):
        errs.append("%s blobs on %d frames, expected one on each of %d" % (
            [len(f) for f in frames], len(frames), n_expected))
    for idx, blobs in enumerate(frames):
        for blob in blobs[:1]:
            if len(blob) < HEADER_BYTES:
                errs.append("picture %d: %d bytes, shorter than the header" % (idx, len(blob)))
                continue
            total = struct.unpack(HEADER_FMT, blob[:BASE_HEADER_BYTES])[3]
            if total != len(blob):
                errs.append("picture %d: parsed %d bytes, header total_size %d" % (idx, len(blob), total))
    return errs


def reference_run(ctx, dev, case, entry, src):
    """(frames, problem): one showinfo run of the encode chain without an encoder.
    -nostats keeps the progress line, which another thread writes into the middle of the
    hex dump, out of the log."""
    chain = "format=nv12,hwupload,%s,pelorus_deband_vulkan,hwdownload,format=nv12,showinfo" \
        % analyze_filter(case["opts"])
    argv = ["-hide_banner", "-nostats", "-loglevel", "info", "-init_hw_device", "vulkan=vk:%d" % dev,
            "-filter_hw_device", "vk"] + input_args(entry, src)
    argv += ["-frames:v", str(SIDEDATA_FRAMES), "-vf", chain, "-f", "null", "-"]
    code, text, err = ffrun(ctx, argv)
    if code != 0:
        return None, "reference run of the chain without an encoder gave " + (err or first_line(text))
    # The null muxer's graph can emit one frame more than -frames:v lets the encoder take.
    frames = showinfo_blobs(text)[:SIDEDATA_FRAMES]
    errs = reference_problems(frames, SIDEDATA_FRAMES, ctx["disabled"])
    return (None, "; ".join(errs[:3])) if errs else (frames, "")


def written_blobs(ctx, refs, dev, case, entry, src):
    """(per-frame blobs the analyze filter attaches, problem): the same chain as the
    encode, read at the encoder's input through showinfo. Cached per case and device.
    A reference that fails its own length check is read once more; a second failure
    leaves frames None, which is a harness error and never a carrier verdict."""
    key = (case["name"], dev)
    if key not in refs:
        frames, why = reference_run(ctx, dev, case, entry, src)
        if frames is None:
            frames, why = reference_run(ctx, dev, case, entry, src)
        refs[key] = (frames, why)
    return refs[key]


def carrier_case(ctx, car, devs, case, entry, src, work, refs):
    """One case on one carrier: encode, read the blobs back from the stream and through
    the decode tap, and compare each with the blob the analyze filter wrote."""
    out = work / ("sd-%s-%s.%s" % (car["name"], case["name"], car["codec"]))
    dev, why = carrier_encode(ctx, car, devs, entry, src, out, opts=case["opts"])
    if dev is None:
        return carrier_failure(ctx, car, devs, entry, src, work, why)
    want, why = written_blobs(ctx, refs, dev, case, entry, src)
    if want is None:
        return ("fail" if "sd_reference_not_carrier_fail" in ctx["disabled"] else "incomplete",
                "reference unusable (harness error, not a carrier result): " + why)
    disabled = ctx["disabled"]
    strips, zero_free = strips_allowed(car, disabled), car.get("zero_free", False)
    frames, errs = unwrap_payloads(pelorus_blobs_per_frame(out.read_bytes(), car["codec"]),
                                   zero_free, "stream", disabled)
    more, stripped = integrity_problems(want, pictures_by_pts(frames), "stream", strips, disabled)
    errs += more + sidedata_problems(frames, SIDEDATA_FRAMES, disabled)
    code, tap, err = ffrun(ctx, ["-hide_banner", "-nostats", "-loglevel", "info", "-i", str(out),
                                 "-vf", "showinfo", "-f", "null", "-"])
    if code == 0:
        decoded, form_errs = unwrap_payloads(showinfo_payloads(tap), zero_free, "decoded", disabled)
        more, stripped = integrity_problems(want, decoded, "decoded", strips, disabled)
        errs += form_errs + more + decode_tap_problems(tap, SIDEDATA_FRAMES, disabled)
    else:
        errs.append("decode of the encoded stream failed: " + (err or first_line(tap)))
    if errs:
        return "fail", "; ".join(errs[:3])
    return "pass", "%d frames, blob in stream and decode tap equal to the written blob%s%s, device %d" % (
        SIDEDATA_FRAMES, " as zero-free carriers" if zero_free else "",
        " (maps stripped on %d, ADR-0181)" % stripped if stripped else "", dev)


def carrier_roundtrip(ctx, car, devs, cases, work, refs=None):
    """Every case on one carrier; one leg: fail if any case fails, pass if one passes."""
    refs = {} if refs is None else refs
    done = [(case["name"],) + carrier_case(ctx, car, devs, case, entry, src, work, refs)
            for case, src, entry in cases]
    failed = [d for d in done if d[1] == "fail"]
    passed = [d for d in done if d[1] == "pass"]
    broken = [d for d in done if d[1] == "incomplete"]
    if failed:
        return "fail", "; ".join("%s: %s" % (d[0], d[2]) for d in failed)[:400]
    if broken:
        return "incomplete", "; ".join("%s: %s" % (d[0], d[2]) for d in broken)[:400]
    if not passed:
        return "not_run", done[0][2]
    return "pass", "; ".join("%s: %s" % (d[0], d[2]) for d in passed[:1]) \
        + "; %d of %d cases pass" % (len(passed), len(done))


# --------------------------------------------------------------- zero-copy

def find_native_pair(ctx, entry, src, work):
    """First (device, encoder, decoded-ok stream) where Vulkan encodes and decodes."""
    have = ffmpeg_info(ctx)["encoders"]
    for dev in device_indices(ctx):
        for enc in ENCODERS:
            if enc["kind"] != "vulkan" or enc["name"] not in have:
                continue
            stream = work / ("native-%s-%d.mkv" % (enc["name"], dev))
            ok, _, _ = encode(ctx, enc, dev, entry, src, 4, False, stream)
            if ok and native_run(ctx, enc, dev, stream, work, 1)[0] == 0:
                return dev, enc, stream
    return None


def native_run(ctx, enc, dev, stream, work, frames):
    """Vulkan decode -> Pelorus filters -> Vulkan encode with a debug graph dump."""
    argv = ["-hide_banner", "-loglevel", "debug", "-y", "-init_hw_device",
            "vulkan=vk:%d" % dev, "-filter_hw_device", "vk", "-hwaccel", "vulkan",
            "-hwaccel_device", "vk", "-hwaccel_output_format", "vulkan", "-i", str(stream),
            "-frames:v", str(frames), "-vf", ",".join(NATIVE_FILTERS), "-c:v", enc["name"]]
    argv += enc["args"] + MUX_ARGS + [str(work / "native-out.mkv")]
    code, text, _ = ffrun(ctx, argv)
    return code, text


def sw_leg(ctx, dev, entry, src, work):
    """Software source -> hwupload -> Pelorus filters -> hwdownload -> software encoder."""
    have = ffmpeg_info(ctx)["encoders"]
    enc = next((e for e in ENCODERS if e["kind"] == "sw" and e["name"] in have), None)
    if enc is None:
        return "skip", "no software encoder built in"
    chain = "format=yuv420p,hwupload,%s,hwdownload,format=yuv420p" % ",".join(NATIVE_FILTERS)
    argv = ["-hide_banner", "-loglevel", "debug", "-y", "-init_hw_device",
            "vulkan=vk:%d" % dev, "-filter_hw_device", "vk"]
    argv += input_args(entry, src) + ["-frames:v", "2", "-vf", chain, "-c:v", enc["name"]]
    argv += enc["args"] + MUX_ARGS + [str(work / "sw-out.mkv")]
    code, text, err = ffrun(ctx, argv)
    if code != 0:
        return "fail", "software-encoder leg did not run: " + (err or first_line(text))
    errs = graph_problems(text, True, True, NATIVE_FILTERS, ctx["disabled"])
    return ("fail", "; ".join(errs)) if errs else ("pass", "one hwupload, one hwdownload only")


def first_error_line(text, err=""):
    """First error line FFmpeg logged, else last line of output."""
    if err:
        return err[:200]
    for line in text.splitlines():
        if re.search(r"\[(?:error|fatal)\]|\bError\b", line):
            return line.strip()[:200]
    return first_line(text)


VAAPI_CHAIN = (
    "pelorus_denoise_vulkan,pelorus_mc_vulkan,pelorus_deband_vulkan=tiling=drm,"
    "hwmap=derive_device=vaapi,format=vaapi"
)


def nvenc_leg(name, source, filters):
    """Keep the NVENC output hop and rate control identical for both sources."""
    return {
        "name": name,
        "input": source,
        "codec": "h264",
        "vendor": "0x10de",
        "enc": "h264_nvenc",
        "hw_fmt": "cuda",
        "device_kind": "vulkan",
        "env": {},
        "filters": filters + ",hwupload=derive_device=cuda",
        "args": ["-rc", "constqp", "-qp", "30"],
    }


def vaapi_leg(name, vendor, driver, source):
    """Use the same DRM mapping and encoder for raw and VAAPI inputs."""
    head = "format=nv12,hwupload," if source == "raw" else "hwmap=derive_device=vulkan,"
    return {
        "name": name,
        "input": source,
        "codec": "h264",
        "vendor": vendor,
        "enc": "h264_vaapi",
        "hw_fmt": "vaapi",
        "device_kind": "render_node",
        "env": {"LIBVA_DRIVER_NAME": driver},
        "filters": head + VAAPI_CHAIN,
        "args": ["-rc_mode", "CQP", "-qp", "30"],
    }


VENDOR_LEGS = (
    nvenc_leg("h264_nvenc", "raw", "format=nv12,hwupload," + ",".join(NATIVE_FILTERS)),
    vaapi_leg("h264_vaapi-intel", "0x8086", INTEL_LIBVA_DRIVER, "raw"),
    {
        "name": "h264_qsv-intel",
        "codec": "h264",
        "vendor": "0x8086",
        "enc": "h264_qsv",
        "hw_fmt": "qsv",
        "device_kind": "render_node",
        "env": {"LIBVA_DRIVER_NAME": INTEL_LIBVA_DRIVER},
        "input": "raw",
        "filters": "format=nv12,hwupload,"
        + VAAPI_CHAIN
        + ",hwmap=derive_device=qsv,format=qsv",
        "args": ["-q:v", "30"],
    },
    vaapi_leg("h264_vaapi-amd", "0x1002", "radeonsi", "raw"),
    vaapi_leg("h264_vaapi-intel-vaapi-in", "0x8086", INTEL_LIBVA_DRIVER, "vaapi"),
    vaapi_leg("h264_vaapi-amd-vaapi-in", "0x1002", "radeonsi", "vaapi"),
    nvenc_leg(
        "h264_nvenc-cuda-in",
        "cuda",
        "hwupload=derive_device=vulkan,pelorus_denoise_vulkan,"
        "pelorus_mc_vulkan,pelorus_deband_vulkan",
    ),
)


def nv12_input_args(entry, path):
    return ["-f", "rawvideo", "-pix_fmt", "nv12", "-s",
            "%dx%d" % (entry["width"], entry["height"]), "-framerate",
            str(entry["fps"]), "-i", str(path)]


def ensure_nv12_fixture(ctx, entry, src, nv12_file):
    """Prepare the shared four-frame raw source for vendor encodes."""
    if nv12_file.is_file():
        return True, ""
    argv = ["-hide_banner", "-y"] + input_args(entry, src) + [
        "-frames:v", "4", "-pix_fmt", "nv12", "-f", "rawvideo", str(nv12_file)]
    code, text, err = ffrun(ctx, argv)
    if code != 0 or not nv12_file.is_file():
        return False, "failed to prepare raw nv12 fixture: " + (err or first_line(text))
    return True, ""


def vendor_leg_device(ctx, vcfg):
    """(device_args, skip_reason) for a vendor leg."""
    if vcfg["device_kind"] == "vulkan":
        is_hardware = ctx.get("is_hardware", lambda _: True)
        matches = (
            i
            for i, d in enumerate(ctx["devices"])
            if d.get("vendor_id", "").lower() == vcfg["vendor"] and is_hardware(d)
        )
        idx = next(matches, None)
        if idx is None:
            return None, "no_device: no Vulkan device with vendor %s" % vcfg["vendor"]
        cuda = []
        if vcfg["input"] == "cuda":
            count = 1 + sum(1 for _ in matches)
            if count > 1:
                return None, (
                    "no_device: %d NVIDIA Vulkan devices; CUDA device 0 cannot be "
                    "paired with one of them without device UUIDs" % count
                )
            cuda = ["-init_hw_device", "cuda=cu:0"]
        return cuda + [
            "-init_hw_device",
            "vulkan=vk:%d,disable_multiplane=1" % idx,
            "-filter_hw_device",
            "vk",
        ], None
    nodes = ctx.get("render_nodes", render_nodes)()
    node = next((n for n, v in nodes if v == vcfg["vendor"]), None)
    if node is None:
        return None, "no_device: no render node with vendor %s" % vcfg["vendor"]
    return ["-init_hw_device", "vaapi=va:/dev/dri/%s" % node,
            "-init_hw_device", "vulkan=vk@va", "-filter_hw_device", "vk"], None


def vendor_decode_args(ctx, vcfg, dev_argv, raw_args, work):
    """Encode outside the measured graph and return the hardware decode arguments or an error."""
    stream = work / ("zc-%s-in.mkv" % vcfg["name"])
    vaapi = vcfg["input"] == "vaapi"
    argv = ["-hide_banner", "-y"]
    if vaapi:
        # The first device is the selected VAAPI render node. No Vulkan filters here.
        argv += dev_argv[:2] + ["-filter_hw_device", "va"]
    argv += raw_args + ["-frames:v", "4"]
    if vaapi:
        argv += ["-vf", "format=nv12,hwupload"]
    argv += ["-c:v", vcfg["enc"]]
    argv += ["-qp", "25"] if vaapi else ["-gpu", "0"] + vcfg["args"]
    code, text, err = ffrun(ctx, argv + MUX_ARGS + [str(stream)], env=vcfg["env"])
    if code != 0 or not stream.is_file():
        return None, first_error_line(text, err)
    source = vcfg["input"]
    return [
        "-hwaccel",
        source,
        "-hwaccel_device",
        "va" if vaapi else "cu",
        "-hwaccel_output_format",
        source,
        "-i",
        str(stream),
    ], ""


def run_vendor_leg(ctx, vcfg, entry, src, nv12_file, work):
    """Run one vendor zero-copy leg. Returns (status, reason)."""
    dev_argv, no_dev = vendor_leg_device(ctx, vcfg)
    if no_dev:
        return "not_run", no_dev
    info = ffmpeg_info(ctx)
    if vcfg["enc"] not in info["encoders"]:
        return "not_run", "encoder_absent: %s not in this FFmpeg's encoders" % vcfg["enc"]
    source = vcfg["input"]
    raw = source == "raw"
    if not raw and source not in info.get("hwaccels", set()):
        return "not_run", "hwaccel_absent: %s not in this FFmpeg's hwaccels" % source
    ok, err_msg = ensure_nv12_fixture(ctx, entry, src, nv12_file)
    if not ok:
        return "fail", err_msg if raw else "input stream: " + err_msg
    inputs = nv12_input_args(entry, nv12_file)
    if not raw:
        inputs, error = vendor_decode_args(ctx, vcfg, dev_argv, inputs, work)
        if error:
            return "fail", "input stream: " + error
    argv = ["-hide_banner", "-loglevel", "debug", "-y"] + dev_argv
    argv += inputs + ["-frames:v", "2" if raw else "4", "-vf", vcfg["filters"]]
    argv += ["-c:v", vcfg["enc"]] + vcfg["args"] + MUX_ARGS + [str(work / ("zc-%s.mkv" % vcfg["name"]))]
    code, text, err = ffrun(ctx, argv, env=vcfg["env"])
    if code != 0:
        return "fail", first_error_line(text, err)
    errs = graph_problems(text, raw, False, NATIVE_FILTERS, ctx["disabled"])
    errs += decoder_frames_problems(text, source, ctx["disabled"])
    errs += encoder_frames_problems(text, vcfg["enc"], vcfg["hw_fmt"], ctx["disabled"])
    return ("fail", "; ".join(errs)) if errs else ("pass", "")


def zero_copy_verdict(legs):
    """(status, reason) aggregated across all zero_copy_chain legs."""
    parts = {"pass": [], "fail": [], "not_run": []}
    for leg in legs:
        label = "%s (%s)" % (leg["encoder"], leg["reason"]) if leg["status"] != "pass" and leg["reason"] else leg["encoder"]
        parts[leg["status"]].append(label)
    reason = "; ".join("%s: %s" % (k, ", ".join(v)) for k, v in parts.items() if v)
    if parts["fail"]:
        return "fail", reason
    native_passed = bool(legs) and legs[0]["status"] == "pass"
    vendor_passed = any(l["status"] == "pass" for l in legs[2:])
    if native_passed or vendor_passed:
        return "pass", reason
    return "not_run", reason


def run_zero_copy(ctx, spec):
    stop = gpu_prologue(ctx)
    if stop:
        return stop
    src, entry, stop = fixture_for(ctx, "synth-banding")
    if stop:
        return stop
    work, devs = stage_dir(ctx, "zero_copy_chain"), device_indices(ctx)
    if not devs:
        return outcome("no_device", "no hardware Vulkan device index known; " +
                       ctx.get("no_device_reason", "start the container with a GPU device"))
    legs = []
    pair = find_native_pair(ctx, entry, src, work)
    if pair is None:
        legs.append({"encoder": "native", "codec": "h264", "status": "not_run",
                     "reason": "no device with Vulkan Video decode and encode"})
    else:
        dev, enc, stream = pair
        code, text = native_run(ctx, enc, dev, stream, work, 4)
        nerrs = graph_problems(text, False, False, NATIVE_FILTERS, ctx["disabled"]) if code == 0 \
            else ["native leg exit code %s" % code]
        if code == 0:
            nerrs += encoder_frames_problems(text, enc["name"], "vulkan", ctx["disabled"])
        nstatus = "fail" if nerrs else "pass"
        legs.append({"encoder": enc["name"], "codec": enc["codec"], "status": nstatus,
                     "reason": "; ".join(nerrs) if nerrs else ""})

    have = ffmpeg_info(ctx)["encoders"]
    sw_enc = next((e for e in ENCODERS if e["kind"] == "sw" and e["name"] in have), None)
    sw_state, sw_why = sw_leg(ctx, devs[0], entry, src, work)
    sw_status = "not_run" if sw_state == "skip" else sw_state
    sw_name = sw_enc["name"] if sw_enc else "software"
    sw_codec = sw_enc["codec"] if sw_enc else "av1"
    legs.append({"encoder": sw_name, "codec": sw_codec, "status": sw_status,
                 "reason": "" if sw_status == "pass" else sw_why})

    nv12_file = work / "synth-nv12.raw"
    for vcfg in VENDOR_LEGS:
        vstate, vwhy = run_vendor_leg(ctx, vcfg, entry, src, nv12_file, work)
        legs.append({"encoder": vcfg["name"], "codec": vcfg["codec"], "status": vstate,
                     "reason": "" if vstate == "pass" else vwhy})

    status, reason = zero_copy_verdict(legs)
    return finish(ctx, outcome(status, reason, legs=legs))


# ------------------------------------------------------------------- bench

def run_bench(ctx, spec):
    stop = gpu_prologue(ctx)
    if stop:
        return stop
    script = REPO_ROOT / "scripts" / "bench" / "run-bench.py"
    vmaf = shutil.which(ctx["env"].get("VMAF_BIN", "vmaf"))
    have = ffmpeg_info(ctx)["encoders"]
    enc = next((e for e in ("hevc_nvenc", "av1_nvenc") if e in have), None)
    missing = [n for n, ok in (("run-bench.py", script.is_file()), ("vmaf binary", vmaf),
                               ("hevc_nvenc or av1_nvenc", enc)) if not ok]
    if missing:
        return outcome("not_run", "bench needs: " + ", ".join(missing))
    src, entry, stop = fixture_for(ctx, "synth-banding")
    if stop:
        return stop
    work, devs = stage_dir(ctx, "bench"), device_indices(ctx)
    argv = [sys.executable, "-I", str(script), "--ffmpeg", ffmpeg_info(ctx)["bin"],
            "--vmaf", vmaf, "--src", src, "--width", str(entry["width"]), "--height",
            str(entry["height"]), "--pixfmt", entry["pixfmt"], "--frames", str(entry["frames"]),
            "--fps", str(entry["fps"]), "--encoder", enc, "--preset", "p5", "--filter",
            "pelorus_deband_vulkan=range=15:thry=0.012", "--device", "vk:%d" % (devs or [0])[0],
            "--cq", "28", "34", "40", "46", "--out", str(work)]
    code, text, err = ctx["run"](argv, BENCH_TIMEOUT_S, ctx["env"])
    result = work / "result.json"
    if err or code != 0 or not result.is_file():
        return outcome("fail", "non-gating: bench did not finish: %s" % (err or "exit %s" % code), text)
    return outcome("pass", "non-gating performance data for %s, 4-point ladder; "
                   "see log tail" % enc, text)


RUNNERS = {
    "libpelorus_suite": run_libpelorus_suite,
    "registration": run_registration,
    "format_matrix": run_format_matrix,
    "steering_smoke": run_steering,
    "sidedata_roundtrip": run_sidedata,
    "zero_copy_chain": run_zero_copy,
    "bench": run_bench,
}


# --------------------------------------------------------------- self-test

CLEAN_GRAPH = """\
Filter 'Parsed_pelorus_deband_vulkan_0' formats:
Filter 'Parsed_pelorus_denoise_vulkan_1' formats:
Filter 'Parsed_pelorus_mc_vulkan_2' formats:
Filter 'graph -1 input from stream 0:0' formats:
Filter 'out_#0:0' formats:
Filter 'format' formats:
"""
PLANTED_DOWNLOAD = CLEAN_GRAPH + "Filter 'Parsed_hwdownload_3' formats:\n"
PLANTED_UPLOAD = CLEAN_GRAPH + "Filter 'Parsed_hwupload_3' formats:\n"
# Captured from a real run: hwdownload, format, hwupload between two Pelorus filters.
PLANTED_PAIR = CLEAN_GRAPH.replace(
    "Filter 'Parsed_pelorus_denoise_vulkan_1' formats:",
    "Filter 'Parsed_hwdownload_1' formats:\nFilter 'Parsed_format_2' formats:\n"
    "Filter 'Parsed_hwupload_3' formats:\nFilter 'Parsed_pelorus_denoise_vulkan_4' formats:")
PLANTED_SCALE = CLEAN_GRAPH + (
    "[format @ 0x1] auto-inserting filter 'auto_scale_1' between the filter "
    "'Parsed_pelorus_mc_vulkan_2' and the filter 'format'\n")
SW_GRAPH = ("Filter 'Parsed_format_0' formats:\nFilter 'Parsed_hwupload_1' formats:\n"
            + CLEAN_GRAPH + "Filter 'Parsed_hwdownload_3' formats:\n")
# Same graph-dump grammar as CLEAN_GRAPH; Pixel formats is the merger label in
# FFmpeg libavfilter/{avfiltergraph,formats}.c (print_filter_formats/PRINT_NAME).
NATIVE_FORMAT_GRAPH = CLEAN_GRAPH.replace(
    "Filter 'Parsed_pelorus_denoise_vulkan_1' formats:\n",
    "Filter 'Parsed_pelorus_denoise_vulkan_1' formats:\n"
    "  in[0] 'default':\n    Pixel formats: vulkan\n"
    "  out[0] 'default':\n    Pixel formats: vulkan\n")
PLANTED_HOST_FORMAT = NATIVE_FORMAT_GRAPH.replace("Pixel formats: vulkan",
                                                "Pixel formats: yuv420p")
PLANTED_AUTO_TRANSFER = CLEAN_GRAPH + PLANTED_SCALE[len(CLEAN_GRAPH):].replace(
    "'Parsed_pelorus_mc_vulkan_2'", "'Parsed_pelorus_deband_vulkan_0'").replace(
    "'format'", "'Parsed_pelorus_denoise_vulkan_1'")
# vf_hwmap.c:hwmap_config_output prints this even without a Filter block.
PLANTED_HOST_MAP = CLEAN_GRAPH + (
    "[Parsed_hwmap_3 @ 0x1] Configure hwmap vulkan -> nv12.\n")
NV_CLEAN_LOG = """\
Filter 'Parsed_format_0' formats:
Filter 'Parsed_hwupload_1' formats:
Filter 'Parsed_pelorus_deband_vulkan_2' formats:
Filter 'Parsed_pelorus_denoise_vulkan_3' formats:
Filter 'Parsed_pelorus_mc_vulkan_4' formats:
Filter 'Parsed_hwupload_5' formats:
[hwupload @ 0x7f329c003d80] Surface format is nv12.
[hwupload @ 0x7f329c00f080] Surface format is vulkan.
[vost#0:0/h264_nvenc @ 0x1] [enc:h264_nvenc @ 0x2] Using input frames context (format cuda) with h264_nvenc encoder.
"""
NV_PLANTED_REUPLOAD_LOG = """\
Filter 'Parsed_format_0' formats:
Filter 'Parsed_hwupload_1' formats:
Filter 'Parsed_pelorus_deband_vulkan_2' formats:
Filter 'Parsed_pelorus_denoise_vulkan_3' formats:
Filter 'Parsed_pelorus_mc_vulkan_4' formats:
Filter 'Parsed_hwdownload_5' formats:
Filter 'Parsed_format_6' formats:
Filter 'Parsed_hwupload_7' formats:
[hwupload @ 0x7fc708003f00] Surface format is nv12.
[hwupload @ 0x7fc70800f6c0] Surface format is nv12.
[vost#0:0/h264_nvenc @ 0x1] [enc:h264_nvenc @ 0x2] Using input frames context (format cuda) with h264_nvenc encoder.
"""
NV_PLANTED_SWENC_LOG = """\
Filter 'Parsed_format_0' formats:
Filter 'Parsed_hwupload_1' formats:
Filter 'Parsed_pelorus_deband_vulkan_2' formats:
Filter 'Parsed_pelorus_denoise_vulkan_3' formats:
Filter 'Parsed_pelorus_mc_vulkan_4' formats:
[hwupload @ 0x7f0680003dc0] Surface format is nv12.
"""
INTEL_CLEAN_LOG = """\
Filter 'Parsed_format_0' formats:
Filter 'Parsed_hwupload_1' formats:
Filter 'Parsed_pelorus_denoise_vulkan_2' formats:
Filter 'Parsed_pelorus_mc_vulkan_3' formats:
Filter 'Parsed_pelorus_deband_vulkan_4' formats:
Filter 'Parsed_hwmap_5' formats:
Filter 'Parsed_format_6' formats:
[hwupload @ 0x7f9778003f00] Surface format is nv12.
[Parsed_hwmap_5 @ 0x7f977800f100] Configure hwmap vulkan -> vaapi.
[vost#0:0/h264_vaapi @ 0x1] [enc:h264_vaapi @ 0x2] Using input frames context (format vaapi) with h264_vaapi encoder.
"""


def pack_blob(mask=3, pts=0, total=None, major=ABI_MAJOR, hsize=None):
    if hsize is None:
        hsize = HEADER_BYTES
    shift = hsize - BASE_HEADER_BYTES
    dir_end = hsize + 32
    secs = ((1, dir_end, 8, 3), (2, dir_end + 8, 8, 3))
    size = dir_end + 16 if total is None else total
    head = struct.pack(HEADER_FMT, PELORUS_MAGIC, major, 3, size, mask, len(secs),
                       hsize, pts)
    dirs = b"".join(struct.pack(DIR_FMT, *sec) for sec in secs)
    pad = bytes(max(0, shift))
    return head + pad + dirs + bytes(16)


def stage_ctx(env, run):
    return {"env": env, "run": run, "disabled": frozenset(), "devices": [],
            "is_hardware": lambda d: True}


def no_layer_run(argv, timeout_s, env=None):
    return (1, "", "command not found: " + argv[0]) if argv[0] == "vulkaninfo" else (0, "", "")


def self_test_graph(expect, disabled):
    def ok(log, sw=(False, False)):
        return not graph_problems(log, sw[0], sw[1], NATIVE_FILTERS, disabled)

    expect("zc_clean_graph_passes", ok(CLEAN_GRAPH))
    expect("zc_clean_native_formats_pass", ok(NATIVE_FORMAT_GRAPH))
    reasons = graph_problems(PLANTED_DOWNLOAD, False, False, NATIVE_FILTERS, disabled)
    expect("zc_hwdownload_named_reason", any("hwdownload" in e for e in reasons))
    expect("zc_rejects_midchain_host_transfer", not ok(PLANTED_HOST_FORMAT))
    expect("zc_rejects_system_memory_transfer", not ok(PLANTED_AUTO_TRANSFER))
    expect("zc_rejects_hwmap_to_host", not ok(PLANTED_HOST_MAP))
    expect("zc_rejects_auto_hwdownload", not ok(CLEAN_GRAPH +
           PLANTED_AUTO_TRANSFER[len(CLEAN_GRAPH):].replace("auto_scale_1", "auto_hwdownload_1")))
    expect("zc_sw_leg_rejects_midchain_host_transfer",
           not ok(PLANTED_HOST_FORMAT, (True, True)))
    expect("zc_hardware_map_passes", ok(CLEAN_GRAPH +
           "[Parsed_hwmap_3 @ 0x1] Configure hwmap vulkan -> cuda.\n"))
    expect("zc_vulkan_sw_format_metadata_passes", ok(NATIVE_FORMAT_GRAPH +
           "[AVHWFramesContext @ 0x1] sw_format: nv12\n"))
    prefixed = "\n".join("[AVFilterGraph @ 0x1] " + line
                         for line in PLANTED_HOST_FORMAT.splitlines())
    expect("zc_prefixed_host_formats_rejected", bool(transfer_problems(
        prefixed, False, False, disabled)))
    expect("zc_software_edge_formats_pass", ok(SW_GRAPH +
           "Filter 'format' formats:\n  in[0] 'default':\n    Pixel formats: yuv420p\n",
           (True, True)))
    expect("zc_format_candidates_with_vulkan_pass", ok(NATIVE_FORMAT_GRAPH.replace(
        "Pixel formats: vulkan", "Pixel formats: yuv420p vulkan")))
    expect("zc_transfer_node_counted_once", ok(SW_GRAPH +
           PLANTED_AUTO_TRANSFER[len(CLEAN_GRAPH):].replace("auto_scale_1", "Parsed_hwdownload_3"),
           (True, True)))
    expect("zc_sw_legs_pass", ok(SW_GRAPH, (True, True)))
    expect("zc_rejects_hwdownload", not ok(PLANTED_DOWNLOAD))
    expect("zc_rejects_hwupload", not ok(PLANTED_UPLOAD))
    expect("zc_rejects_midchain_pair", not ok(PLANTED_PAIR))
    expect("zc_rejects_second_download_in_sw_leg", not ok(
        SW_GRAPH + "Filter 'Parsed_hwdownload_9' formats:\n", (True, True)))
    expect("zc_rejects_scale", not ok(PLANTED_SCALE))
    expect("zc_rejects_empty_graph", not ok(""))
    expect("zc_rejects_missing_filters", not ok("Filter 'Parsed_format_0' formats:\n"))


def self_test_steering(expect, disabled):
    base = {"none8": "a", "none8b": "a", "roi8": "b", "none16": "c", "roi16": "d"}
    good = {"none8": 8, "roi8": 8, "none16": 16, "roi16": 16}
    expect("steering_good_passes", steering_verdict(base, good, "", disabled)[0] == "pass")
    flat = dict(base, roi16="c")
    expect("steering_rejects_no_effect", steering_verdict(flat, good, "", disabled)[0] == "fail")
    short = dict(good, roi16=15)
    expect("steering_rejects_short_decode", steering_verdict(base, short, "", disabled)[0] == "fail")
    noisy = dict(base, none8b="z")
    expect("steering_flags_nondeterministic", steering_verdict(noisy, good, "", disabled)[0] == "not_run")
    said = "Pelorus ROI: AOME_SET_ROI_MAP failed (res=8); continuing without ROI bias."
    expect("steering_selfreport_not_run", steering_verdict(flat, good, said, disabled)[0] == "not_run")
    expect("steering_silent_noop_fails", steering_verdict(flat, good, "all fine", disabled)[0] == "fail")
    passthrough = ("[h264_vulkan @ 0x1] pelorus_roi: device does not enable "
                   "VK_KHR_video_encode_quantization_map; QP-map steering disabled (pass-through).")
    got = steering_verdict(flat, good, passthrough, disabled)
    expect("steering_passthrough_selfreport_not_run", got[0] == "not_run" and "pass-through" in got[1])
    broken = dict(good, none8=-1, none16=-1)
    got = steering_verdict(base, broken, "", disabled, {"none8": "Corrupt frame detected"})
    expect("steering_broken_baseline_is_named_not_run", got[0] == "not_run"
           and "baseline output does not decode (encoder/driver defect)" in got[1]
           and "Corrupt frame detected" in got[1])
    steered_only = dict(good, roi8=-1)
    expect("steering_broken_steered_still_fails",
           steering_verdict(base, steered_only, "", disabled)[0] == "fail")
    expect("encoders_none_is_not_run", aggregate_legs(
        [("x", "h264", "not_run", "absent")], disabled)[0] == "not_run")
    expect("encoders_failure_fails", aggregate_legs(
        [("x", "h264", "pass", ""), ("y", "hevc", "fail", "bad")], disabled)[0] == "fail")


def self_test_sidedata(expect, disabled):
    good = [[pack_blob(pts=i)] for i in range(4)]
    expect("sd_good_passes", not sidedata_problems(good, 4, disabled))
    expect("sd_abi_header_passes", not sidedata_problems(
        [[pack_blob(pts=i, hsize=HEADER_BYTES)] for i in range(4)], 4, disabled))
    expect("sd_grown_header_passes", not sidedata_problems(
        [[pack_blob(pts=i, hsize=56)] for i in range(4)], 4, disabled))
    expect("sd_rejects_missing_blob", bool(sidedata_problems(good[:3] + [[]], 4, disabled)))
    expect("sd_rejects_bad_total", bool(sidedata_problems(
        [[pack_blob(pts=i, total=99)] for i in range(4)], 4, disabled)))
    expect("sd_rejects_bad_abi", bool(sidedata_problems(
        [[pack_blob(pts=i, major=ABI_MAJOR + 1)] for i in range(4)], 4, disabled)))
    expect("sd_rejects_short_header", bool(sidedata_problems(
        [[pack_blob(pts=i, hsize=HEADER_BYTES - 8)] for i in range(4)], 4, disabled)))
    if BASE_HEADER_BYTES < HEADER_BYTES:
        expect("sd_rejects_prefix_header", bool(sidedata_problems(
            [[pack_blob(pts=i, hsize=BASE_HEADER_BYTES)] for i in range(4)], 4, disabled)))
    expect("sd_rejects_unaligned_header", bool(sidedata_problems(
        [[pack_blob(pts=i, hsize=52)] for i in range(4)], 4, disabled)))
    expect("sd_rejects_dup_pts", bool(sidedata_problems(
        [[pack_blob(pts=1)] for _ in range(4)], 4, disabled)))
    expect("sd_stripped_form_valid", stripped_form(pack_map_blob(0)) is not None)
    bad_major = bytearray(pack_map_blob(0))
    struct.pack_into("<H", bad_major, 8, ABI_MAJOR + 1)
    expect("sd_stripped_form_rejects_bad_abi", stripped_form(bytes(bad_major)) is None)
    tap = "\n".join("[Parsed_showinfo_0 @ 0x1] n:   %d pts:  %d side data - H.26[45] User "
                    "Data Unregistered SEI message: UUID=e1d7c4a2-6b93-4f08-9a55-0f3c2db17e64"
                    % (i, i) for i in range(4))
    expect("sd_tap_good_passes", not decode_tap_problems(tap, 4, disabled))
    expect("sd_tap_rejects_stripped", bool(decode_tap_problems(
        tap.replace("e1d7c4a2", "00000000"), 4, disabled)))
    sei = bytes([0x4E, 0x01, 5, 16 + 4]) + PELORUS_UUID + b"\xaa" * 4 + b"\x80"
    stream = b"\x00\x00\x01" + sei + b"\x00\x00\x01\x26\x01\xff"
    got = pelorus_blobs_per_frame(stream, "hevc")
    expect("sd_parser_reads_hevc_sei", got == [[("blob", b"\xaa" * 4)]])


ALLOW_TEXT = """\
# comment
VkListed-thing-00001 | #214 | 2027-03-31
VkExpired-thing-00002 | #214 | 2026-01-01
VkNoRef-thing-00003 |  | 2027-03-31
VkBadRef-thing-00004 | maybe | 2027-03-31
"""
TODAY = datetime.date(2026, 10, 9)


def fake_gate_ctx(disabled, text):
    """A context whose FFmpeg 'prints' text; PELORUS_VALIDATE=1 with the layer on."""
    ctx = stage_ctx({"PELORUS_VALIDATE": "1"}, lambda argv, t, env=None: (0, text, ""))
    ctx.update(disabled=disabled, today=TODAY, allowlist=parse_allowlist(ALLOW_TEXT, TODAY, disabled))
    ctx["ff"] = {"bin": "ffmpeg", "filters": set(), "encoders": set()}
    return ctx


def self_test_vuids(expect, disabled):
    entries = parse_allowlist(ALLOW_TEXT, TODAY, disabled)
    log = "VUID-VkListed-thing-00001 VUID-VkExpired-thing-00002 VUID-VkNoRef-thing-00003 " \
          "VUID-VkBadRef-thing-00004 VUID-vkUnknown-x-00005"
    bad, hit = vuid_gate(log, entries, disabled)
    expect("vuid_listed_entry_named", hit == ["VkListed-thing-00001 | #214 | 2027-03-31"])
    expect("vuid_unknown_is_unlisted", "VUID-vkUnknown-x-00005" in bad)
    expect("vuid_expired_entry_is_unlisted", "VUID-VkExpired-thing-00002" in bad)
    expect("vuid_entry_without_reference_is_unlisted", "VUID-VkNoRef-thing-00003" in bad)
    expect("vuid_bad_reference_is_unlisted", "VUID-VkBadRef-thing-00004" in bad)
    ctx = fake_gate_ctx(disabled, "VUID-vkUnknown-x-00005")
    ffrun(ctx, [])
    expect("stage_fails_on_unlisted_vuid", finish(ctx, outcome("pass", "ok"))[0] == "fail")
    ctx = fake_gate_ctx(disabled, "VUID-VkListed-thing-00001")
    ffrun(ctx, [])
    done = finish(ctx, outcome("pass", "ok"))
    expect("stage_passes_listed_vuid_and_names_it",
           done[0] == "pass" and "VkListed-thing-00001 | #214 | 2027-03-31" in done[1])
    expect("shared_allowlist_file_parses", bool(parse_allowlist(
        ALLOWLIST_PATH.read_text(encoding="utf-8"), datetime.date.today(), disabled)))


def self_test_gates(expect, disabled):
    expect("validate_1_absent_fails_closed", validation_decision(
        "1", False, False, disabled)[0] == "fail")
    expect("validate_auto_absent_not_run", validation_decision(
        "auto", False, True, disabled)[0] == "not_run")
    expect("validate_0_runs", validation_decision("0", False, True, disabled)[0] is None)
    ctx = stage_ctx({"PELORUS_VALIDATE": "1", "FFMPEG_BIN": "/nonexistent"}, no_layer_run)
    ctx["disabled"] = disabled
    expect("stage_validate_1_fails_closed", run_format_matrix(ctx, {})[0] == "fail")
    ctx = stage_ctx({"PELORUS_VALIDATE": "auto", "FFMPEG_BIN": "/nonexistent"}, no_layer_run)
    ctx["disabled"] = disabled
    expect("stage_no_layer_not_run", run_format_matrix(ctx, {})[0] == "not_run")
    ctx = stage_ctx({"PELORUS_VALIDATE": "0", "FFMPEG_BIN": "/nonexistent"}, no_layer_run)
    expect("stage_no_ffmpeg_not_run", run_steering(ctx, {})[0] == "not_run")
    self_test_vuids(expect, disabled)


NO_AV1_LOG = ("[av1_nvenc @ 0x1] Codec not supported\n"
              "[av1_nvenc @ 0x1] No capable devices found\n"
              "[vost#0:0/av1_nvenc @ 0x2] Error while opening encoder\nConversion failed!\n")


def standin_output(argv, size):
    """Write `size` bytes to the output path a stand-in FFmpeg was given (argv[-1]).

    Refuses a relative path: a stand-in that answers a non-encode call (dpkg-query, a probe)
    would otherwise create a file named after its last argument in the working directory."""
    out = Path(argv[-1])
    if not out.is_absolute():
        raise ValueError("stand-in output path is not absolute: %r" % argv[-1])
    out.write_bytes(b"\x00" * size)


def fake_encode_ctx(disabled, work):
    """FFmpeg stand-in: av1_nvenc fails as on a GPU without AV1 NVENC; the rest encode."""
    def run(argv, timeout_s, env=None):
        """Stand-in FFmpeg: fail av1_nvenc, write every other output."""
        if "av1_nvenc" in argv:
            return 1, NO_AV1_LOG, ""
        standin_output(argv, 64)
        return 0, "", ""
    ctx = stage_ctx({"PELORUS_VALIDATE": "0"}, run)
    ctx.update(disabled=disabled, work=str(work))
    ctx["ff"] = {"bin": "ffmpeg", "filters": {"pelorus_analyze_vulkan"},
                 "encoders": {"av1_nvenc", "av1_qsv"}, "help": {"av1_qsv": "no steering here"}}
    return ctx


def fake_qsv_ctx(work, dpkg_text):
    """FFmpeg stand-in where hevc_qsv fails as with the free driver on an A380 under xe without HuC."""
    def run(argv, timeout_s, env=None):
        """Stand-in FFmpeg for QSV: answer dpkg-query with the given text, fail hevc_qsv, write every other output."""
        if argv[0] == "dpkg-query":
            return 1, dpkg_text, ""
        if "hevc_qsv" in argv:
            return 183, "[hevc_qsv @ 0x1] Invalid FrameType:0.\n", ""
        standin_output(argv, 64)
        return 0, "", ""
    ctx = stage_ctx({"PELORUS_VALIDATE": "0"}, run)
    ctx.update(work=str(work))
    ctx["ff"] = {"bin": "ffmpeg", "filters": {"pelorus_analyze_vulkan"}, "encoders": {"hevc_qsv"},
                 "help": {}}
    return ctx


def self_test_free_driver(expect, disabled, entry):
    """hevc_qsv with only the free media driver names the non-free one; with it, it does not."""
    import tempfile
    enc = next(e for e in ENCODERS if e["name"] == "hevc_qsv")
    free = "intel-media-va-driver 25.2.3+dfsg1-1 ii \ndpkg-query: no packages found matching x\n"
    both = free + "intel-media-va-driver-non-free 25.2.3+ds1-1 ii \n"
    with tempfile.TemporaryDirectory(prefix="pelorus-qsv-") as tmp:
        got = steer_one(fake_qsv_ctx(tmp, free), enc, [0], entry, "src", Path(tmp))
        expect("free_driver_leg_names_nonfree", got[0] == "not_run"
               and "may need intel-media-va-driver-non-free" in got[1]
               and "Invalid FrameType:0" in got[1])
        got = steer_one(fake_qsv_ctx(tmp, both), enc, [0], entry, "src", Path(tmp))
        expect("nonfree_installed_no_driver_claim", got[0] == "not_run"
               and "intel-media-va-driver-non-free" not in got[1])
        got = steer_one(fake_qsv_ctx(tmp, ""), enc, [0], entry, "src", Path(tmp))
        expect("no_dpkg_no_driver_claim", got[0] == "not_run" and "free" not in got[1])


def self_test_qsv_libva_pin(expect, entry):
    """QSV steering, BRC and side-data carrier encodes pin LIBVA_DRIVER_NAME=iHD over a host nvidia setting."""
    import tempfile
    seen = []

    def run(argv, timeout_s, env=None):
        """Stand-in FFmpeg recording argv and env, writing 64 bytes of output."""
        seen.append((list(argv), dict(env or {})))
        standin_output(argv, 64)
        return 0, "", ""

    with tempfile.TemporaryDirectory(prefix="pelorus-qsv-env-") as tmp:
        work = Path(tmp)
        ctx = stage_ctx({"PELORUS_VALIDATE": "0", "LIBVA_DRIVER_NAME": "nvidia"}, run)
        ctx.update(work=str(work))
        ctx["ff"] = {"bin": "ffmpeg", "filters": set(), "encoders": {"hevc_qsv", "h264_nvenc"}, "help": {}}
        enc_qsv = next(e for e in ENCODERS if e["name"] == "hevc_qsv")
        enc_nv = next(e for e in ENCODERS if e["name"] == "h264_nvenc")
        fe = dict(entry, frames=2)

        seen.clear()
        encode(ctx, enc_qsv, 0, fe, "src", 8, True, work / "qsv-steer.mkv")
        steer_qsv_driver = seen[-1][1].get("LIBVA_DRIVER_NAME") if seen else None

        seen.clear()
        encode(ctx, enc_nv, 0, fe, "src", 8, True, work / "nv-steer.mkv")
        steer_nv_driver = seen[-1][1].get("LIBVA_DRIVER_NAME") if seen else None

        seen.clear()
        brc_encode(ctx, enc_qsv, 0, fe, "src", work / "qsv-brc.mkv", ["-b:v", "1000k"])
        brc_qsv_driver = seen[-1][1].get("LIBVA_DRIVER_NAME") if seen else None

        seen.clear()
        car_qsv = dict(enc_qsv, kind="hw", args=[])
        carrier_encode(ctx, car_qsv, [0], fe, "src", work / "qsv-sei.hevc")
        carrier_qsv_driver = seen[-1][1].get("LIBVA_DRIVER_NAME") if seen else None

        expect("qsv_steer_encode_pins_ihd", steer_qsv_driver == INTEL_LIBVA_DRIVER)
        expect("qsv_carrier_encode_pins_ihd", carrier_qsv_driver == INTEL_LIBVA_DRIVER)
        expect("non_qsv_encode_inherits_env", steer_nv_driver == "nvidia")
        expect("qsv_brc_encode_pins_ihd", brc_qsv_driver == INTEL_LIBVA_DRIVER)


def self_test_legs(expect, disabled):
    """AV1 without hardware support, and an encoder without the steering option, are named not_run legs."""
    import tempfile
    entry = {"pixfmt": "yuv420p", "width": 16, "height": 16, "fps": 24}
    with tempfile.TemporaryDirectory(prefix="pelorus-legs-") as tmp:
        ctx = fake_encode_ctx(disabled, tmp)
        enc = {e["name"]: e for e in ENCODERS}
        got = steer_one(ctx, enc["av1_nvenc"], [0], entry, "src", Path(tmp))
        expect("av1_unsupported_leg_not_run", got[0] == "not_run" and "no AV1 encode" in got[1]
               and "No capable devices found" in got[1])
        got = steer_one(ctx, enc["av1_qsv"], [0], entry, "src", Path(tmp))
        expect("missing_steering_option_leg_not_run", got[0] == "not_run" and "-pelorus_roi" in got[1])
    vaapi = ("[AVHWDeviceContext @ 0x1] VAAPI profile not supported\n"
             "[av1_qsv @ 0x2] Failed to create a VAAPI device.\nConversion failed!\n")
    got = unusable({"name": "av1_qsv", "codec": "av1"}, vaapi, "Conversion failed!")
    expect("other_component_unsupported_is_not_av1", got == (
        "not_run", "not usable on this host: av1_qsv: Failed to create a VAAPI device."))
    expect("control_arm_has_no_roi", all(
        "roi=0" in chain_for(e, False) and "roi=1" in chain_for(e, True) for e in ENCODERS))
    self_test_free_driver(expect, disabled, entry)
    self_test_qsv_libva_pin(expect, entry)
    status, _, _, legs = aggregate_legs([("hevc_nvenc", "hevc", "pass", ""),
                                         ("av1_nvenc", "av1", "not_run", "no AV1 encode")], disabled)
    expect("legs_recorded", status == "pass" and [l["status"] for l in legs] == ["pass", "not_run"])


# The map fixture literals below are laid out for a directory that ends at byte 80
# (48-byte header plus two 16-byte entries). MAP_SHIFT moves every section offset,
# map value and mutation point by how far the directory of the current interop.h
# header ends past that, so a grown header keeps the fixture consistent.
MAP_SHIFT = HEADER_BYTES + 2 * struct.calcsize(DIR_FMT) - 80


def pack_map_blob(pts=0, maps=True):
    """A blob with a banding map and a variance map behind its sections; with maps=False the
    form hevc_nvenc writes (pelorus_sei_fit.h): map fields zero, nothing after the sections."""
    k = MAP_SHIFT
    secs = ((1, 80 + k, 16), (2, 96 + k, 28))
    tail = 40 if maps else 0
    body = bytearray(124 + k + tail)
    struct.pack_into(HEADER_FMT, body, 0, PELORUS_MAGIC, ABI_MAJOR, 3, 124 + k + tail, 3, 2, HEADER_BYTES, pts)
    for i, (sid, off, size) in enumerate(secs):
        struct.pack_into(DIR_FMT, body, HEADER_BYTES + 16 * i, sid, off, size, 3)
    if maps:
        struct.pack_into("<II", body, 80 + k + 8, 124 + k, 16)    # banding cell_data
        struct.pack_into("<II", body, 96 + k + 12, 140 + k, 12)   # variance var_cell
        struct.pack_into("<II", body, 96 + k + 20, 152 + k, 12)   # variance edge_cell
        body[124 + k:] = bytes(range(1, 41))
    return bytes(body)


def self_test_integrity(expect, disabled):
    """Integrity of the blob through the encoder: equal, or the exact maps-stripped form."""
    want = [[pack_map_blob(pts=i)] for i in range(4)]
    cut = lambda b, n: b[:len(b) - n]
    flip = bytearray(want[2][0])
    flip[100 + MAP_SHIFT] ^= 0x01
    wrong = bytearray(pack_map_blob(pts=1, maps=False))
    wrong[100 + MAP_SHIFT] ^= 0x01
    short = lambda b: bytes(b[:124 + MAP_SHIFT])
    check = lambda got, strips=False: integrity_problems(want, got, "t", strips, disabled)[0]
    expect("sd_int_equal_passes", not check(want))
    expect("sd_int_stripped_form_matches_header_math", stripped_form(want[1][0]) == pack_map_blob(1, False))
    stripped = [[pack_map_blob(pts=i, maps=False)] for i in range(4)]
    got, n = integrity_problems(want, stripped, "t", True, disabled)
    expect("sd_int_stripped_form_passes_where_carrier_strips", not got and n == 4)
    expect("sd_int_rejects_dropped_blob", bool(check(want[:3] + [[]])))
    expect("sd_int_rejects_missing_picture", bool(check(want[:3])))
    expect("sd_int_rejects_extra_blob", bool(check(want[:3] + [want[3] * 2])))
    expect("sd_int_rejects_truncated_blob", bool(check(want[:3] + [[cut(want[3][0], 10)]])))
    expect("sd_int_rejects_byte_flip", bool(check(want[:2] + [[bytes(flip)]] + want[3:])))
    expect("sd_int_rejects_stripped_without_carrier_strip", bool(check(stripped)))
    expect("sd_int_rejects_stripped_total_not_updated", bool(integrity_problems(
        want, [[short(w[0])] for w in want], "t", True, disabled)[0]))
    expect("sd_int_rejects_stripped_with_flipped_scalar", bool(integrity_problems(
        want, want[:1] + [[bytes(wrong)]] + want[2:], "t", True, disabled)[0]))
    left = bytearray(pack_map_blob(pts=3, maps=False))
    struct.pack_into("<II", left, 88 + MAP_SHIFT, 124 + MAP_SHIFT, 16)   # map offset and size left in place
    expect("sd_int_rejects_stripped_with_map_fields_left", bool(integrity_problems(
        want, want[:3] + [[bytes(left)]], "t", True, disabled)[0]))
    strippers = {c["name"] for c in SEI_CARRIERS if strips_allowed(c, disabled)}
    expect("sd_strip_set_is_nvenc_hevc_and_qsv", strippers == {"hevc_nvenc", "hevc_qsv", "h264_qsv"})
    vulkan = next(c for c in SEI_CARRIERS if c["name"] == "hevc_vulkan")
    expect("sd_strip_rejects_stripped_blob_from_vulkan", bool(integrity_problems(
        want, stripped, "t", strips_allowed(vulkan, disabled), disabled)[0]))
    qsv = next(c for c in SEI_CARRIERS if c["name"] == "hevc_qsv")
    got, n = integrity_problems(want, stripped, "t", strips_allowed(qsv, disabled), disabled)
    expect("sd_strip_accepts_stripped_blob_from_qsv", not got and n == 4)
    msg = integrity_problems(want, want[:2] + [[bytes(flip)]] + want[3:], "stream")[0]
    expect("sd_int_names_picture_size_and_offset", msg == [
        "stream picture 2: blob %d bytes, expected %d, first difference at offset %d"
        % (164 + MAP_SHIFT, 164 + MAP_SHIFT, 100 + MAP_SHIFT)])
    expect("sd_int_not_strippable_blob_is_none", stripped_form(pack_map_blob(0, False)) is None
           and stripped_form(b"short") is None)
    order = pictures_by_pts([[pack_map_blob(pts=2)], [], [pack_map_blob(pts=0)], [pack_map_blob(pts=1)]])
    expect("sd_int_stream_pictures_sorted_by_pts", [blob_pts(f[0]) if f else None for f in order] == [0, 1, 2, None])
    log = "\n".join("[Parsed_showinfo_0 @ 0x1] n:   %d pts:  %d pts_time:0\n[Parsed_showinfo_0 @ 0x1]   side data - "
                    "H.26[45] User Data Unregistered SEI message: UUID=e1d7c4a2-6b93-4f08-9a55-0f3c2db17e64\n[Parsed_showinfo_0 @ 0x1] "
                    "User Data=%s" % (i, i, want[i][0].hex()) for i in range(2))
    log += "\n[Parsed_showinfo_0 @ 0x1] n:   2 pts:  2 pts_time:0\n"
    log += "[x] side data - H.26[45] User Data Unregistered SEI message: UUID=03fdf20a-5d4c\n[x] User Data=aabb\n"
    expect("sd_int_showinfo_parser", showinfo_blobs(log) == want[:2] + [[]])
    nal = bytes([0, 0, 3, 0, 0, 3, 1, 0, 0, 3])
    expect("sd_int_unescape_keeps_data", unescape_nal(nal) == bytes([0, 0, 0, 0, 1, 0, 0]))


def cobs_encode(data):
    """COBS as pel_blob_carrier_encode() writes it (self-test only): no empty block after a
    final full block."""
    out, idx, code = bytearray([0]), 0, 1
    for i, byte in enumerate(data):
        if byte:
            out.append(byte)
            code += 1
        if not byte or (code == 0xFF and i + 1 < len(data)):
            out[idx] = code
            idx, code = len(out), 1
            out.append(0)
    out[idx] = code
    return bytes(out)


# Known answer shared with libpelorus/test/interop_test.c (kat_image, kat_carrier).
KAT_IMAGE = bytes.fromhex("50454c4f523100000100050030000000000000000000300040e2010000000000000a1000"
                          "09000000504c525300000000")
KAT_CARRIER_BODY = bytes.fromhex("0750454c4f523101020102050230010101010101010102300440e20101010101"
                                 "01030a100209010105504c525301010101")


def self_test_carrier_form(expect, disabled):
    """Zero-free carrier (ADR-0183): decoded strictly, required on NVENC, refused elsewhere."""
    want = [[pack_map_blob(pts=i)] for i in range(4)]
    carriers = [[("carrier", cobs_encode(w[0]))] for w in want]
    plain = [[("blob", w[0])] for w in want]

    def check(frames, zero_free):
        images, errs = unwrap_payloads(frames, zero_free, "t", disabled)
        return errs + integrity_problems(want, images, "t", False, disabled)[0]

    expect("sd_carrier_known_answer", uncobs(KAT_CARRIER_BODY) == (KAT_IMAGE, None)
           and cobs_encode(KAT_IMAGE) == KAT_CARRIER_BODY)
    expect("sd_carrier_valid_passes_on_nvenc", not check(carriers, True))
    expect("sd_plain_valid_passes_off_nvenc", not check(plain, False))
    expect("sd_carrier_rejects_plain_on_nvenc", bool(check(plain, True)))
    expect("sd_carrier_rejects_carrier_off_nvenc", bool(check(carriers, False)))
    body = carriers[1][0][1]
    expect("sd_carrier_rejects_zero_byte", bool(check(
        carriers[:1] + [[("carrier", body[:5] + b"\0" + body[6:])]] + carriers[2:], True)))
    expect("sd_carrier_rejects_truncated", bool(check(
        carriers[:3] + [[("carrier", carriers[3][0][1][:-3])]], True)))
    full = b"\xff" + bytes(range(1, 255))
    expect("sd_carrier_rejects_noncanonical_end",
           uncobs(full + b"\x01", "sd_carrier_strict" not in disabled)[0] is None
           and uncobs(full + b"\x01\x01", False)[0] == bytes(range(1, 255)) + b"\0")
    log = "\n".join("[Parsed_showinfo_0 @ 0x1] n:   %d pts:  %d pts_time:0\n[x] side data - H.26[45] "
                    "User Data Unregistered SEI message: %s\n[x] User Data=%s"
                    % (i, i, CARRIER_UUID_TEXT, carriers[i][0][1].hex()) for i in range(4))
    expect("sd_carrier_showinfo_parser", showinfo_payloads(log) == carriers
           and showinfo_blobs(log) == [[], [], [], []])
    expect("sd_carrier_counts_at_decode_tap", not decode_tap_problems(log, 4, disabled))
    sei = bytes([0x4E, 0x01, 5, len(carriers[0][0][1]) + 16]) + CARRIER_UUID + carriers[0][0][1] + b"\x80"
    got = pelorus_blobs_per_frame(b"\x00\x00\x01" + sei + b"\x00\x00\x01\x26\x01\xff", "hevc")
    expect("sd_carrier_stream_parser", got == [carriers[0]])


def showinfo_log(blobs):
    """A showinfo log of one Pelorus blob per picture, in the layout FFmpeg prints."""
    return "\n".join(
        "[Parsed_showinfo_0 @ 0x1] n:   %d pts:  %d pts_time:0\n[Parsed_showinfo_0 @ 0x1]   side data - "
        "H.26[45] User Data Unregistered SEI message: UUID=%s\n[Parsed_showinfo_0 @ 0x1] User Data=%s"
        % (i, i, PELORUS_UUID_TEXT, blob.hex()) for i, blob in enumerate(blobs)) + "\n"


def self_test_reference(expect, disabled):
    """A reference cut short by a log line interleaved into its hex dump is read once more
    and, if still short, is a harness error (stage incomplete), never a carrier fail."""
    import tempfile
    blobs = [pack_map_blob(pts=i) for i in range(4)]
    whole = showinfo_log(blobs)
    # The stats line lands in the middle of the last picture's dump; the rest of the
    # dump follows on a line of its own, which the parser does not read.
    cut = whole[:-60] + "\nframe=    4 fps=0.0\r[Parsed_showinfo_0 @ 0x1] " + whole[-60:]
    want = [[b] for b in blobs]
    expect("sd_ref_parser_reads_cut_log_short", len(showinfo_blobs(cut)[3][0]) < len(blobs[3]))
    expect("sd_ref_whole_log_passes", not reference_problems(showinfo_blobs(whole), 4))
    expect("sd_ref_rejects_short_blob", bool(reference_problems(showinfo_blobs(cut), 4)))
    expect("sd_ref_rejects_missing_picture", bool(reference_problems(want[:3], 4)))
    expect("sd_ref_rejects_empty_picture", bool(reference_problems(want[:3] + [[]], 4)))
    entry = {"pixfmt": "yuv420p", "width": 16, "height": 16, "fps": 24}
    car = {"name": "hevc_nvenc", "codec": "hevc", "kind": "hw", "args": ["-qp", "30"]}
    cases = [(SIDEDATA_CASES[0], "src", entry)]

    def stub(logs):
        """Build a stand-in that answers reference reads with `logs` in order, repeating the last one after that."""
        runs = []

        def run(argv, timeout_s, env=None):
            """Stand-in FFmpeg: answer reference reads with the logs in order, repeating the last log once they run out; write every other output."""
            if "-f" in argv and argv[-2:] == ["null", "-"] and "-vf" in argv:
                runs.append(1)
                return 0, logs[min(len(runs), len(logs)) - 1], ""
            standin_output(argv, 64)
            return 0, "", ""
        return run, runs

    with tempfile.TemporaryDirectory(prefix="pelorus-ref-") as tmp:
        ctx = fake_encode_ctx(disabled, tmp)
        ctx["env"] = {"PELORUS_VALIDATE": "0"}
        ctx["run"], runs = stub([cut, whole])
        got = written_blobs(ctx, {}, 0, SIDEDATA_CASES[0], entry, "src")
        expect("sd_ref_short_read_retried_once", got[0] == want and len(runs) == 2)
        ctx["run"], runs = stub([cut])
        got = carrier_roundtrip(ctx, car, [0], cases, Path(tmp), {})
        expect("sd_ref_still_short_is_harness_error", got[0] == "incomplete" and len(runs) == 2)


def self_test_carrier(expect, disabled):
    """A carrier whose baseline encodes but whose side-data encode fails is a fail, never not_run."""
    import tempfile
    entry = {"pixfmt": "yuv420p", "width": 16, "height": 16, "fps": 24}
    car = {"name": "hevc_nvenc", "codec": "hevc", "kind": "hw", "args": ["-qp", "30"]}
    enomem = "[hevc_nvenc @ 0x1] Cannot allocate memory\nConversion failed!\n"
    cases = [(SIDEDATA_CASES[0], "src", entry)]

    def stub(fail_when):
        """Build a stand-in that fails with ENOMEM whenever fail_when(argv) is true."""
        def run(argv, timeout_s, env=None):
            """Stand-in FFmpeg: fail the selected calls, write every other output."""
            if fail_when(argv):
                return 1, enomem, ""
            standin_output(argv, 64)
            return 0, "", ""
        return run

    with tempfile.TemporaryDirectory(prefix="pelorus-carrier-") as tmp:
        ctx = fake_encode_ctx(disabled, tmp)
        ctx["env"] = {"PELORUS_VALIDATE": "0"}
        ctx["run"] = stub(lambda a: "-udu_sei" in a)
        got = carrier_roundtrip(ctx, car, [0], cases, Path(tmp))
        expect("sd_carrier_sidedata_only_failure_fails", got[0] == "fail" and "Cannot allocate" in got[1])
        status, reason, _, legs = aggregate_legs([(car["name"], car["codec"]) + got], disabled)
        expect("sd_carrier_failure_fails_stage", status == "fail" and legs[0]["status"] == "fail")
        ctx["run"] = stub(lambda a: True)
        got = carrier_roundtrip(ctx, car, [0], cases, Path(tmp))
        expect("sd_carrier_baseline_failure_not_run", got[0] == "not_run" and "Cannot allocate" in got[1])


def self_test_brc_rules(expect, disabled):
    """Bitrate-control pass rules: on target, the +-15 % boundary, decode, ExtBRC engagement."""
    full = lambda rate: int(rate * 16 / 8)   # bytes for `rate` bit/s over 400 frames at 25 fps
    expect("brc_on_target_passes", brc_verdict(full(1040000), 400, 400, 25, disabled)[0] == "pass")
    expect("brc_boundary_14_passes", brc_verdict(full(1140000), 400, 400, 25, disabled)[0] == "pass")
    over = brc_verdict(full(1160000), 400, 400, 25, disabled)
    expect("brc_rejects_16_over", over[0] == "fail" and "+16.0% off the 1000 kb/s target" in over[1])
    expect("brc_rejects_16_under", brc_verdict(full(840000), 400, 400, 25, disabled)[0] == "fail")
    expect("brc_rejects_short_decode", brc_verdict(full(1000000), 399, 400, 25, disabled)[0] == "fail")
    expect("brc_extbrc_on_passes", not extbrc_problems("[h264_qsv @ 0x1] MBBRC: OFF; ExtBRC: ON", disabled))
    expect("brc_rejects_extbrc_off", bool(extbrc_problems("[h264_qsv @ 0x1] ExtBRC: OFF", disabled)))
    expect("brc_rejects_extbrc_absent", bool(extbrc_problems("", disabled)))


def self_test_brc_failures(expect, disabled):
    """A failed hardware-CBR encode: named not_run for no HuC on DG2/xe and for a refusal, else fail."""
    hang = "hevc_qsv: Invalid FrameType:0."
    got = hw_brc_failure(hang, "xe-dg2", disabled)
    expect("brc_no_huc_named_not_run", got[0] == "not_run" and NO_HUC_REASON in got[1] and hang in got[1])
    for line in ("h264_qsv: Error during encoding: GPU Hang (-21)",
                 "av1_qsv: Error during encoding: device failed (-17)"):
        expect("brc_no_huc_status_" + line[:4], hw_brc_failure(line, "xe-dg2", disabled)[0] == "not_run")
    expect("brc_signature_elsewhere_fails", hw_brc_failure(hang, "other", disabled)[0] == "fail")
    got = hw_brc_failure(hang, "unknown", disabled)
    expect("brc_signature_unknown_host_unconfirmed", got[0] == "not_run" and "not confirmed" in got[1])
    got = hw_brc_failure("hevc_qsv: Selected ratecontrol mode is unsupported", "other", disabled)
    expect("brc_refusal_named_not_run", got[0] == "not_run" and "no hardware bitrate control" in got[1])
    expect("brc_other_failure_fails", hw_brc_failure(
        "hevc_qsv: Error during encoding: unknown error (-1)", "xe-dg2", disabled)[0] == "fail")


def self_test_render_host(expect):
    """intel_render_host reads the kernel driver and PCI id of the Intel render nodes."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pelorus-sys-") as tmp:
        def plant(name, vendor, device, driver):
            Path(tmp, "dev", "dri").mkdir(parents=True, exist_ok=True)
            Path(tmp, "dev", "dri", name).write_text("")
            base = Path(tmp, "sys", "class", "drm", name, "device")
            base.mkdir(parents=True, exist_ok=True)
            (base / "vendor").write_text(vendor + "\n")
            (base / "device").write_text(device + "\n")
            Path(tmp, "drivers", driver).mkdir(parents=True, exist_ok=True)
            link = base / "driver"
            if link.is_symlink():
                link.unlink()
            link.symlink_to(Path(tmp, "drivers", driver))
        host = lambda: intel_render_host(str(Path(tmp, "dev")), str(Path(tmp, "sys")))
        expect("render_host_no_dri_unknown", host() == "unknown")
        plant("renderD128", "0x10de", "0x2684", "nvidia")
        expect("render_host_no_intel_unknown", host() == "unknown")
        plant("renderD130", "0x8086", "0x56a5", "i915")
        expect("render_host_dg2_i915_other", host() == "other")
        plant("renderD130", "0x8086", "0xe20b", "xe")
        expect("render_host_bmg_xe_other", host() == "other")
        plant("renderD130", "0x8086", "0x56A5", "xe")
        expect("render_host_dg2_xe", host() == "xe-dg2")


def fake_brc_ctx(work, disabled, extbrc_rate, extbrc_state="ON"):
    """FFmpeg stand-in for hevc_qsv on a DG2 under xe: CQP and -extbrc 1 encode (the latter at
    `extbrc_rate` bit/s), hardware CBR fails as without HuC, decodes yield every frame."""
    def run(argv, timeout_s, env=None):
        """Stand-in FFmpeg for the bitrate legs: framecrc, the hw-BRC failure and the encodes."""
        if "framecrc" in argv:
            return 0, "".join("0, %d, %d, 1, 384, 0x0\n" % (i, i) for i in range(16)), ""
        if "-b:v" in argv and "-extbrc" not in argv:
            return 183, "[hevc_qsv @ 0x1] ExtBRC: OFF\n[hevc_qsv @ 0x1] Invalid FrameType:0.\n", ""
        size = int(extbrc_rate * 0.64 / 8) if "-extbrc" in argv else 64
        standin_output(argv, size)
        return 0, "[hevc_qsv @ 0x1] BitrateLimit: unknown; MBBRC: OFF; ExtBRC: %s\n" % extbrc_state, ""
    ctx = stage_ctx({"PELORUS_VALIDATE": "0"}, run)
    ctx.update(disabled=disabled, work=str(work), intel_host="xe-dg2")
    ctx["ff"] = {"bin": "ffmpeg", "filters": {"pelorus_analyze_vulkan"}, "encoders": {"hevc_qsv"},
                 "help": {"hevc_qsv": "  -extbrc            <int>        E..V....... Extended bitrate control"}}
    return ctx


def self_test_brc_legs(expect, disabled):
    """End to end through the leg runners with a stand-in FFmpeg."""
    import tempfile
    entry = {"pixfmt": "yuv420p", "width": 16, "height": 16, "fps": 25, "frames": 2}
    enc = {e["name"]: e for e in ENCODERS}
    with tempfile.TemporaryDirectory(prefix="pelorus-brc-") as tmp:
        args = (enc["hevc_qsv"], 0, entry, "src", Path(tmp))
        good = extbrc_leg(fake_brc_ctx(tmp, disabled, 1030000), *args)
        expect("brc_leg_extbrc_on_target_passes", good[0] == "pass" and "+3.0%" in good[1])
        off = extbrc_leg(fake_brc_ctx(tmp, disabled, 1400000), *args)
        expect("brc_leg_extbrc_off_target_fails", off[0] == "fail" and "+40.0%" in off[1])
        dropped = extbrc_leg(fake_brc_ctx(tmp, disabled, 1000000, "OFF"), *args)
        expect("brc_leg_extbrc_not_engaged_fails", dropped[0] == "fail" and "ExtBRC: OFF" in dropped[1])
        hw = hw_brc_leg(fake_brc_ctx(tmp, disabled, 1000000), *args)
        expect("brc_leg_hw_no_huc_named_not_run", hw[0] == "not_run" and NO_HUC_REASON in hw[1]
               and "Invalid FrameType:0" in hw[1])
        av1 = extbrc_leg(fake_brc_ctx(tmp, disabled, 1000000), enc["av1_qsv"], *args[1:])
        expect("brc_leg_av1_extbrc_named_not_run", av1 == ("not_run", AV1_EXTBRC_REASON))
    status, _, _, legs = aggregate_legs([("hevc_qsv", "hevc", "pass", ""),
                                         ("hevc_qsv", "hevc") + off + ("cbr_extbrc",),
                                         ("hevc_qsv", "hevc") + hw + ("cbr_hw",)], disabled)
    expect("brc_failed_leg_fails_stage", status == "fail"
           and [l.get("rate_control") for l in legs] == [None, "cbr_extbrc", "cbr_hw"])
    status = aggregate_legs([("hevc_qsv", "hevc", "not_run", "no -pelorus_roi"),
                             ("hevc_qsv", "hevc") + good + ("cbr_extbrc",)], disabled)[0]
    expect("brc_pass_alone_is_not_a_steering_pass", status == "not_run")


class _StandinFixtures:
    """Fixtures stand-in with the fixture_for contract: load_lock, default_cache, ensure_offline."""

    def __init__(self, entries, cache, offline_result=None):
        """Keep the lock entries, the cache folder and an optional stop result for ensure_offline."""
        self.entries = entries
        self.cache = cache
        self.offline_result = offline_result

    def load_lock(self):
        """The lock entries with no read error."""
        return self.entries, ""

    def default_cache(self):
        """The cache folder given at construction."""
        return self.cache

    def ensure_offline(self, entry, cache, binary, run):
        """The configured stop result, else the cached fixture path with no notes."""
        if self.offline_result is not None:
            return self.offline_result
        return Path(cache) / entry["file"], [], False


BRC_STAGE_HELP = "  -extbrc            <int>        E..V....... Extended bitrate control"
BRC_STAGE_ENTRIES = tuple(
    {"name": name, "file": name + ".yuv", "pixfmt": "yuv420p", "width": 16, "height": 16,
     "fps": 25, "frames": 2} for name in ("synth-banding", BRC_FIXTURE))


def brc_stage_run(recorded):
    """FFmpeg stand-in that records every argv: decodes yield every looped frame, CBR
    encodes land near 1000 kb/s (ExtBRC ON with -extbrc), other encodes write a small file."""
    frames = BRC_STAGE_ENTRIES[1]["frames"] * (BRC_LOOPS + 1)

    def run(argv, timeout_s, env=None):
        """Record argv and answer like FFmpeg for decode, CBR and constant-QP calls."""
        recorded.append(list(argv))
        if "framecrc" in argv:
            return 0, "".join("0, %d, %d, 1, 384, 0x0\n" % (i, i) for i in range(frames)), ""
        if "-b:v" in argv:
            standin_output(argv, int(1000000 * 0.64 / 8))
            ext = "ON" if "-extbrc" in argv else "OFF"
            return 0, "[hevc_qsv @ 0x1] BitrateLimit: unknown; MBBRC: OFF; ExtBRC: %s\n" % ext, ""
        if "-c:v" in argv:
            standin_output(argv, 64)
        return 0, "", ""
    return run


def brc_stage_ctx(tmp, disabled, encoders, offline_result=None, env=None):
    """Stage context on the stand-in; returns (ctx, recorded argv list)."""
    recorded = []
    ctx = stage_ctx(dict({"PELORUS_VALIDATE": "0"}, **(env or {})), brc_stage_run(recorded))
    fixtures = _StandinFixtures(list(BRC_STAGE_ENTRIES), tmp, offline_result)
    ctx.update(work=tmp, fixtures=fixtures, disabled=disabled, intel_host="xe-dg2", devices=[{}])
    ctx["ff"] = {"bin": "ffmpeg", "filters": {"pelorus_analyze_vulkan"}, "encoders": set(encoders),
                 "help": {e: BRC_STAGE_HELP for e in encoders if e.endswith("_qsv")}}
    return ctx, recorded


def argv_value(argv, flag):
    """Value after `flag` in an argv list, or None."""
    return argv[argv.index(flag) + 1] if flag in argv[:-1] else None


def brc_argv(recorded, extbrc):
    """The recorded CBR encode with (extbrc=True) or without -extbrc, or []."""
    return next((a for a in recorded if "-b:v" in a and ("-extbrc" in a) == extbrc), [])


def brc_rate_ok(argv):
    """Every BRC_RATE flag carries its own value in argv."""
    return all(argv_value(argv, f) == v for f, v in zip(BRC_RATE[::2], BRC_RATE[1::2]))


def brc_modes(legs):
    """(encoder, rate-control mode) pairs of brc_legs results, in order."""
    return [(r[0], r[4]) for r in legs]


def self_test_brc_stage_discovery(expect, disabled, tmp):
    """brc_legs picks the QSV encoders of the build, two legs each, and nothing else."""
    ctx, _ = brc_stage_ctx(tmp, disabled, ("hevc_qsv", "av1_qsv", "h264_qsv", "hevc_nvenc"))
    legs = brc_legs(ctx, 0, Path(tmp))
    expect("brc_stage_legs_per_qsv_encoder",
           brc_modes(legs) == [(e, m) for e in ("h264_qsv", "hevc_qsv", "av1_qsv")
                               for m in ("cbr_extbrc", "cbr_hw")]
           and [r[2:4] for r in legs if r[0] == "av1_qsv"][:1] == [("not_run", AV1_EXTBRC_REASON)])
    ctx, recorded = brc_stage_ctx(tmp, disabled, ("hevc_nvenc", "h264_nvenc"))
    legs = brc_legs(ctx, 0, Path(tmp))
    expect("brc_stage_no_qsv_no_legs", legs == [] and not [a for a in recorded if "-c:v" in a])


def self_test_brc_stage_argv(expect, disabled, tmp):
    """Both CBR encodes loop the bitrate fixture, set each rate and run on the given device."""
    ctx, recorded = brc_stage_ctx(tmp, disabled, ("hevc_qsv",))
    brc_legs(ctx, 3, Path(tmp))
    frames = BRC_STAGE_ENTRIES[1]["frames"] * (BRC_LOOPS + 1)
    src = str(Path(tmp) / (BRC_FIXTURE + ".yuv"))
    ext, hw = brc_argv(recorded, True), brc_argv(recorded, False)
    expect("brc_stage_encode_argv",
           argv_value(ext, "-extbrc") == "1" and bool(hw)
           and all(argv_value(a, "-stream_loop") == str(BRC_LOOPS)
                   and argv_value(a, "-frames:v") == str(frames) and argv_value(a, "-i") == src
                   and argv_value(a, "-c:v") == "hevc_qsv" and brc_rate_ok(a)
                   and argv_value(a, "-init_hw_device") == "vulkan=vk:3" for a in (ext, hw)))


def self_test_brc_stage_fixture(expect, disabled, tmp):
    """A fixture that is absent stops every leg as not_run; a damaged one fails every leg."""
    ctx, recorded = brc_stage_ctx(tmp, disabled, ("hevc_qsv",), (None, ["absent reason"], True))
    legs = brc_legs(ctx, 0, Path(tmp))
    pairs = [("hevc_qsv", "cbr_extbrc"), ("hevc_qsv", "cbr_hw")]
    expect("brc_stage_fixture_absent_not_run",
           brc_modes(legs) == pairs and all(r[2] == "not_run" and "absent reason" in r[3] for r in legs)
           and not [a for a in recorded if "-c:v" in a])
    ctx, _ = brc_stage_ctx(tmp, disabled, ("hevc_qsv",), (None, ["hash mismatch"], False))
    legs = brc_legs(ctx, 0, Path(tmp))
    expect("brc_stage_fixture_error_fails",
           brc_modes(legs) == pairs and all(r[2] == "fail" and "hash mismatch" in r[3] for r in legs))


def self_test_brc_stage_wired(expect, disabled, tmp):
    """run_steering reports both bitrate-control legs as passing, run on the forced device."""
    ctx, recorded = brc_stage_ctx(tmp, disabled, ("hevc_qsv",), env={"VULKAN_DEVICE": "2"})
    outcome = run_steering(ctx, {})
    legs = outcome[3] if len(outcome) > 3 and outcome[3] else []
    got = {leg.get("rate_control"): leg.get("status") for leg in legs
           if leg.get("encoder") == "hevc_qsv" and leg.get("rate_control")}
    expect("brc_stage_wired_into_steering",
           got == {"cbr_extbrc": "pass", "cbr_hw": "pass"}
           and all(argv_value(brc_argv(recorded, x), "-init_hw_device") == "vulkan=vk:2"
                   for x in (True, False)))


def self_test_brc_stage(expect, disabled):
    """brc_legs and its wiring into steering_smoke, on a stand-in FFmpeg (no Intel GPU in CI)."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pelorus-brc-stage-") as tmp:
        self_test_brc_stage_discovery(expect, disabled, tmp)
        self_test_brc_stage_argv(expect, disabled, tmp)
        self_test_brc_stage_fixture(expect, disabled, tmp)
        self_test_brc_stage_wired(expect, disabled, tmp)
        self_test_standin_output(expect, tmp)


def self_test_standin_output(expect, tmp):
    """standin_output writes an absolute output path and refuses a dpkg-query package name."""
    standin_output(["ffmpeg", str(Path(tmp) / "out.bin")], 4)
    try:
        standin_output(["dpkg-query", "-W", MEDIA_DRIVER_NONFREE], 4)
        refused = False
    except ValueError:
        refused = True
    expect("standin_refuses_relative_output",
           refused and (Path(tmp) / "out.bin").stat().st_size == 4
           and not Path(MEDIA_DRIVER_NONFREE).exists())


def subproc_run(argv, timeout_s, env=None):
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=timeout_s, env=env, text=True)
        return proc.returncode, proc.stdout + proc.stderr, ""
    except subprocess.TimeoutExpired:
        return None, "", "timed out after %ss" % timeout_s
    except OSError as exc:
        return None, "", str(exc)


def _write_ffmpeg_stub(path, filters_text, bsfs_text):
    """Write an executable stub that prints the given -filters and -bsfs lists."""
    path.write_text(f"""#!{sys.executable}
import sys
if "-filters" in sys.argv:
    sys.stdout.write({filters_text!r})
elif "-bsfs" in sys.argv:
    sys.stdout.write({bsfs_text!r})
else:
    sys.stdout.write("FFmpeg stub\\n")
sys.exit(0)
""")
    path.chmod(0o500)
    return path


def _registration_with_stub(path, disabled):
    ctx = stage_ctx({"FFMPEG_BIN": str(path)}, subproc_run)
    ctx["disabled"] = disabled
    return run_registration(ctx, {})


def self_test_registration(expect, disabled):
    """Registration runner self-test with fake FFmpeg stubs."""
    import tempfile
    exp_filters, exp_bsfs = expected_pelorus_registrations()
    expect("registration_has_expected_filters", len(exp_filters) >= 10)
    expect("registration_has_expected_bsfs", len(exp_bsfs) >= 1)

    def listing(names):
        return "Filters:\n" + "".join(" .. %s V->V Pelorus filter\n" % f for f in names)

    filters_text = listing(exp_filters)
    bsfs_text = "Bitstream filters:\n" + "".join("%s\n" % b for b in exp_bsfs)
    dropped_filter = sorted(exp_filters)[0]
    dropped_bsf = sorted(exp_bsfs)[0]
    with tempfile.TemporaryDirectory(prefix="pelorus-reg-") as tmp:
        full = _write_ffmpeg_stub(Path(tmp) / "ffmpeg_full", filters_text, bsfs_text)
        status, _, _, _ = _registration_with_stub(full, disabled)
        expect("registration_full_stub_passes", status == "pass")

        missing = _write_ffmpeg_stub(
            Path(tmp) / "ffmpeg_missing",
            listing(f for f in exp_filters if f != dropped_filter), bsfs_text)
        status, reason, log, _ = _registration_with_stub(missing, disabled)
        expect("registration_missing_filter_fails",
               status == "fail" and dropped_filter in reason and dropped_filter in log)

        no_bsf = _write_ffmpeg_stub(
            Path(tmp) / "ffmpeg_missing_bsf", filters_text, "Bitstream filters:\n")
        status, reason, _, _ = _registration_with_stub(no_bsf, disabled)
        expect("registration_missing_bsf_fails", status == "fail" and dropped_bsf in reason)

        status, _, _, _ = _registration_with_stub(Path("/nonexistent/ffmpeg"), disabled)
        expect("registration_no_ffmpeg_not_run", status == "not_run")


def self_test_suite(expect, disabled):
    """libpelorus_suite runner self-test with stub scripts."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pelorus-suite-") as tmp:
        # 1. Full stub (passing suite) -> pass
        suite_pass = Path(tmp) / "suite_pass"
        suite_pass.write_text(f"""#!{sys.executable}
import sys
sys.stdout.write("1/1 interop-abi OK 0.01s\\n")
sys.exit(0)
""")
        suite_pass.chmod(0o500)
        ctx_pass = stage_ctx({"PELORUS_SUITE_CMD": str(suite_pass)}, subproc_run)
        ctx_pass["disabled"] = disabled
        status, reason, log, _ = run_libpelorus_suite(ctx_pass, {})
        expect("suite_full_stub_passes", status == "pass" and "passed" in reason)

        # 2. Failing suite stub -> stage fail
        suite_fail = Path(tmp) / "suite_fail"
        suite_fail.write_text(f"""#!{sys.executable}
import sys
sys.stderr.write("Test assertion failed\\n")
sys.exit(1)
""")
        suite_fail.chmod(0o500)
        ctx_fail = stage_ctx({"PELORUS_SUITE_CMD": str(suite_fail)}, subproc_run)
        ctx_fail["disabled"] = disabled
        status, reason, log, _ = run_libpelorus_suite(ctx_fail, {})
        expect("suite_failing_stub_fails", status == "fail" and "exit code 1" in reason)

        # 3. Absent suite artefact -> not_run
        ctx_absent = stage_ctx({"PELORUS_BUILD_DIR": str(Path(tmp) / "nonexistent")}, subproc_run)
        ctx_absent["disabled"] = disabled
        status, reason, _, _ = run_libpelorus_suite(ctx_absent, {})
        expect("suite_absent_artefact_not_run", status == "not_run" and "absent" in reason)


def self_test_vendor_graph(expect, disabled):
    """Clean and planted vendor log fixtures and transfer boundaries."""
    expect("zc_nv_clean_passes",
           not graph_problems(NV_CLEAN_LOG, True, False, NATIVE_FILTERS, disabled)
           and not encoder_frames_problems(NV_CLEAN_LOG, "h264_nvenc", "cuda", disabled))
    reupload_errs = graph_problems(NV_PLANTED_REUPLOAD_LOG, True, False, NATIVE_FILTERS, disabled)
    expect("zc_nv_reupload_download", any("hwdownload" in e for e in reupload_errs))
    expect("zc_nv_reupload_upload", any("hwupload" in e for e in reupload_errs))
    swenc_errs = encoder_frames_problems(NV_PLANTED_SWENC_LOG, "h264_nvenc", "cuda", disabled)
    expect("zc_rejects_swenc_frames", bool(swenc_errs))
    expect("zc_intel_clean_passes",
           not graph_problems(INTEL_CLEAN_LOG, True, False, NATIVE_FILTERS, disabled)
           and not encoder_frames_problems(INTEL_CLEAN_LOG, "h264_vaapi", "vaapi", disabled))
    two_nodes_one_surface = ("Filter 'Parsed_hwupload_1' formats:\nFilter 'Parsed_hwupload_2' formats:\n"
                             "[hwupload @ 0x1] Surface format is vulkan.\n")
    expect("zc_two_upload_one_surface_fails",
           bool(transfer_problems(two_nodes_one_surface, False, False, disabled)))
    same_addr_twice = ("Filter 'Parsed_hwupload_1' formats:\nFilter 'Parsed_hwupload_2' formats:\n"
                       "[hwupload @ 0x1] Surface format is vulkan.\n"
                       "[hwupload @ 0x1] Surface format is vulkan.\n")
    expect("zc_same_addr_twice_one_hop",
           bool(transfer_problems(same_addr_twice, False, False, disabled)))


def leg_named(name):
    """Find a vendor leg by its report name regardless of execution order."""
    return next(cfg for cfg in VENDOR_LEGS if cfg["name"] == name)


def device_input_prep_options(cfg):
    """Pin each preparation encode to the device expected by the fixture."""
    if cfg["input"] == "cuda":
        return {"-gpu": "0"}
    node = {
        "h264_vaapi-intel-vaapi-in": "renderD100",
        "h264_vaapi-amd-vaapi-in": "renderD101",
    }[cfg["name"]]
    return {
        "-init_hw_device": "vaapi=va:/dev/dri/" + node,
        "-filter_hw_device": "va",
        "-vf": "format=nv12,hwupload",
        "-qp": "25",
    }


def device_input_run(cfg, stream, log, hwaccels, prep_error):
    """Stand in for FFmpeg discovery, input preparation and hardware decode."""
    listings = {
        "-hwaccels": "Hardware acceleration methods:\n" + "\n".join(hwaccels),
        "-encoders": " V..... " + cfg["enc"],
        "-filters": "",
        "-bsfs": "",
    }
    fmt = cfg["input"]
    prep = device_input_prep_options(cfg)
    decode = {
        "-i": str(stream),
        "-hwaccel": fmt,
        "-hwaccel_output_format": fmt,
        "-hwaccel_device": "va" if fmt == "vaapi" else "cu",
        "-filter_hw_device": "vk",
        "-vf": cfg["filters"],
    }
    devices = (
        {"vulkan=vk@va"}
        if fmt == "vaapi"
        else {"cuda=cu:0", "vulkan=vk:1,disable_multiplane=1"}
    )

    def run(argv, timeout_s, env):
        """Return the graph only for a decode of the prepared stream on the named device."""
        if argv[-1] in listings:
            return 0, listings[argv[-1]], ""
        if (
            not cfg["env"].items() <= env.items()
            or argv_value(argv, "-c:v") != cfg["enc"]
            or argv_value(argv, "-frames:v") != "4"
        ):
            return 1, "", "wrong driver, encoder or frame count"
        if argv[-1] == str(stream):
            if any(argv_value(argv, k) != v for k, v in prep.items()):
                return 1, "", "wrong preparation arguments"
            if prep_error:
                return 1, "", "encode failed"
            standin_output(argv, 64)
            return 0, "", ""
        if not devices.issubset(argv) or any(
            argv_value(argv, k) != v for k, v in decode.items()
        ):
            return 1, "", "wrong decode input"
        return 0, log, ""

    return run


def device_input_leg(disabled, entry, nv12_file, work):
    """Return a runner for one device-input leg against a synthetic debug log."""
    nodes = (("renderD100", "0x8086"), ("renderD101", "0x1002"))

    def leg(
        cfg,
        log,
        rules=disabled,
        hwaccels=("cuda", "vaapi"),
        prep_error=False,
        render_nodes=nodes,
    ):
        """Only the chain emits graph evidence. Preparation writes the input stream."""
        stream = work / ("zc-%s-in.mkv" % cfg["name"])
        run = device_input_run(cfg, stream, log, hwaccels, prep_error)
        ctx = stage_ctx({"FFMPEG_BIN": sys.executable}, run)
        ctx.update(
            disabled=rules,
            devices=[{"vendor_id": "0x8086"}, {"vendor_id": "0x10de"}],
            render_nodes=lambda: render_nodes,
        )
        return run_vendor_leg(ctx, cfg, entry, "src", nv12_file, work)

    return leg


def self_test_device_input(expect, disabled, entry, nv12_file, work):
    """Run the device-input legs against synthetic debug logs and render nodes."""
    leg = device_input_leg(disabled, entry, nv12_file, work)
    intel = leg_named("h264_vaapi-intel-vaapi-in")
    amd = leg_named("h264_vaapi-amd-vaapi-in")
    run = device_input_run(intel, work / "in.mkv", "", ("cuda", "vaapi"), False)
    info = ffmpeg_info(stage_ctx({"FFMPEG_BIN": sys.executable}, run))
    expect("hwaccels_methods_only", info["hwaccels"] == {"cuda", "vaapi"})
    va_map = "Filter 'Parsed_hwmap_0' formats:\n"
    proof = "[Parsed_hwmap_0 @ 0x1] Configure hwmap vaapi -> vulkan.\n"
    va = (
        va_map
        + CLEAN_GRAPH
        + proof
        + "Configure hwmap vulkan -> vaapi.\n"
        + ("Using input frames context (format vaapi) with h264_vaapi encoder.\n")
    )
    expect("zc_vaapi_in_clean", leg(intel, va)[0] == leg(amd, va)[0] == "pass")
    swapped = (("renderD100", "0x1002"), ("renderD101", "0x8086"))
    expect(
        "zc_vaapi_in_wrong_node",
        leg(intel, va, render_nodes=swapped)
        == ("fail", "input stream: wrong preparation arguments"),
    )
    planted = va.replace(
        va_map,
        va_map + "Filter 'Parsed_hwdownload_1' formats:\n"
        "Filter 'Parsed_format_2' formats:\nFilter 'Parsed_hwupload_3' formats:\n",
    )
    status, reason = leg(intel, planted)
    expect(
        "zc_vaapi_in_host_pair",
        status == "fail"
        and "1 hwdownload (allowed 0)" in reason
        and "1 hwupload (allowed 0)" in reason,
    )
    missing = va.replace(proof, "")
    expect(
        "zc_vaapi_in_decoder_frames",
        leg(intel, missing)
        == ("fail", "decoder did not hand vaapi frames to the chain (host frames)"),
    )
    expect(
        "zc_decoder_frames_disabled",
        leg(intel, missing, disabled | {"zc_decoder_frames"})[0] == "pass",
    )
    self_test_cuda_input(expect, leg)
    status, reason = leg(intel, va, hwaccels=("cuda",))
    expect(
        "vendor_leg_hwaccel_absent",
        status == "not_run" and reason.startswith("hwaccel_absent: vaapi"),
    )
    expect(
        "vendor_leg_input_failure",
        leg(intel, va, prep_error=True) == ("fail", "input stream: encode failed"),
    )


def self_test_cuda_input(expect, leg):
    """NVDEC input: the CUDA surface line is the decoder proof."""
    nv = leg_named("h264_nvenc-cuda-in")
    cuda_line = "[hwupload @ 0x1] Surface format is cuda.\n"
    cuda = (
        "Filter 'Parsed_hwupload_0' formats:\n"
        + CLEAN_GRAPH
        + "Filter 'Parsed_hwupload_4' formats:\n"
        + cuda_line
        + "[hwupload @ 0x2] Surface format is vulkan.\n"
        "Using input frames context (format cuda) with h264_nvenc encoder.\n"
    )
    expect("zc_cuda_in_clean", leg(nv, cuda)[0] == "pass")
    status, reason = leg(nv, cuda.replace(cuda_line, ""))
    expect(
        "zc_cuda_in_decoder_frames",
        status == "fail"
        and "decoder did not hand cuda frames to the chain (host frames)" in reason,
    )


def self_test_nvenc_devices(expect, disabled, entry, nv12_file, work):
    """Only CUDA input needs an unambiguous NVIDIA Vulkan device."""

    def run(argv, timeout_s, env):
        """Accept raw NVENC on the first hardware device without a CUDA input."""
        if "vulkan=vk:1,disable_multiplane=1" not in argv or "cuda=cu:0" in argv:
            return 1, "", "wrong raw NVENC device"
        return 0, NV_CLEAN_LOG, ""

    ctx = stage_ctx({}, run)
    ctx.update(
        disabled=disabled,
        ff={"bin": "ffmpeg", "encoders": {"h264_nvenc"}, "hwaccels": {"cuda"}},
        is_hardware=lambda d: d["hardware"],
        devices=[{"vendor_id": "0x10de", "hardware": False}],
    )
    raw, cuda = leg_named("h264_nvenc"), leg_named("h264_nvenc-cuda-in")
    expect(
        "vendor_leg_no_device_cuda",
        run_vendor_leg(ctx, cuda, entry, "src", nv12_file, work)
        == ("not_run", "no_device: no Vulkan device with vendor 0x10de"),
    )
    ctx["devices"].extend(
        [
            {"vendor_id": "0x10de", "hardware": True},
            {"vendor_id": "0x10de", "hardware": True},
        ]
    )
    expect(
        "vendor_leg_ambiguous_cuda",
        run_vendor_leg(ctx, cuda, entry, "src", nv12_file, work)
        == (
            "not_run",
            "no_device: 2 NVIDIA Vulkan devices; CUDA device 0 cannot be paired "
            "with one of them without device UUIDs",
        ),
    )
    expect(
        "vendor_leg_multi_gpu_raw_nvenc",
        run_vendor_leg(ctx, raw, entry, "src", nv12_file, work) == ("pass", ""),
    )


def self_test_vendor_nodes(expect):
    """render_nodes discovery on synthetic sysfs tree."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix="pelorus-rnodes-") as tmp:
        dev_dir, sys_dir = Path(tmp, "dev"), Path(tmp, "sys")
        dri = dev_dir / "dri"
        dri.mkdir(parents=True)
        (dri / "renderD100").write_text("")
        base100 = sys_dir / "class" / "drm" / "renderD100" / "device"
        base100.mkdir(parents=True)
        (base100 / "vendor").write_text("0x8086\n")
        (dri / "renderD101").write_text("")
        for i in range(70):
            node = "renderD%03d" % (200 + i)
            (dri / node).write_text("")
            base = sys_dir / "class" / "drm" / node / "device"
            base.mkdir(parents=True)
            (base / "vendor").write_text("0x1002\n")
        nodes = render_nodes(str(dev_dir), str(sys_dir))
        expect("render_nodes_has_good_node", ("renderD100", "0x8086") in nodes)
        expect("render_nodes_skips_bad_vendor", not any(n == "renderD101" for n, _ in nodes))
        expect("render_nodes_bounded", len(nodes) <= MAX_RENDER_NODES)


def self_test_vendor_execution(expect, disabled):
    """Vendor leg selection, stated skip reasons, and stage aggregation."""
    import tempfile
    entry = {"pixfmt": "nv12", "width": 16, "height": 16, "fps": 25, "frames": 2}
    with tempfile.TemporaryDirectory(prefix="pelorus-vlegs-") as tmp:
        work = Path(tmp)
        nv12_file = work / "synth-nv12.raw"
        nv12_file.write_bytes(b"\x00" * 384)
        self_test_device_input(expect, disabled, entry, nv12_file, work)
        self_test_nvenc_devices(expect, disabled, entry, nv12_file, work)
        no_dev_ctx = {"devices": [], "is_hardware": lambda _: True, "env": {},
                      "disabled": disabled, "ff": {"encoders": {"h264_nvenc"}}}
        raw = leg_named("h264_nvenc")
        status, reason = run_vendor_leg(no_dev_ctx, raw, entry, "src", nv12_file, work)
        expect("vendor_leg_no_device_nvenc",
               status == "not_run" and "no_device: no Vulkan device with vendor 0x10de" in reason)
        mock_vcfg = dict(leg_named("h264_vaapi-intel"), vendor="0x9999")
        status, reason = run_vendor_leg(no_dev_ctx, mock_vcfg, entry, "src", nv12_file, work)
        expect("vendor_leg_no_render_node",
               status == "not_run" and "no_device: no render node with vendor 0x9999" in reason)
        no_enc_ctx = {"devices": [{"vendor_id": "0x10de"}], "is_hardware": lambda _: True,
                      "env": {}, "disabled": disabled, "ff": {"encoders": set()}}
        status, reason = run_vendor_leg(no_enc_ctx, raw, entry, "src", nv12_file, work)
        expect("vendor_leg_encoder_absent",
               status == "not_run" and "encoder_absent: h264_nvenc not in this FFmpeg's encoders" in reason)
        cuda = leg_named("h264_nvenc-cuda-in")
        status, reason = run_vendor_leg(no_enc_ctx, cuda, entry, "src", nv12_file, work)
        expect(
            "vendor_leg_encoder_before_hwaccel",
            status == "not_run" and reason.startswith("encoder_absent:"),
        )
        no_enc_ctx["ff"]["encoders"].add("h264_nvenc")
        status, reason = run_vendor_leg(no_enc_ctx, cuda, entry, "src", nv12_file, work)
        expect(
            "vendor_leg_missing_hwaccels_key",
            status == "not_run" and reason.startswith("hwaccel_absent: cuda"),
        )
        sw_pass_legs = [
            {"encoder": "native", "codec": "h264", "status": "not_run", "reason": "no device"},
            {"encoder": "libsvtav1", "codec": "av1", "status": "pass", "reason": ""},
            {"encoder": "h264_nvenc", "codec": "h264", "status": "not_run", "reason": "no_device"},
        ]
        expect("zero_copy_sw_pass_alone_is_not_run",
               zero_copy_verdict(sw_pass_legs)[0] == "not_run")
        vendor_fail_legs = [
            {"encoder": "native", "codec": "h264", "status": "not_run", "reason": "no device"},
            {"encoder": "libsvtav1", "codec": "av1", "status": "pass", "reason": ""},
            {"encoder": "h264_nvenc", "codec": "h264", "status": "fail", "reason": "graph has 2 hwupload"},
        ]
        expect("zero_copy_vendor_fail_fails_stage",
               zero_copy_verdict(vendor_fail_legs)[0] == "fail")


def self_test(disabled=frozenset()):
    """Return failing check names; every rule has a planted bad case."""
    failures = []

    def expect(name, cond):
        if not cond:
            failures.append(name)

    self_test_graph(expect, disabled)
    self_test_steering(expect, disabled)
    self_test_sidedata(expect, disabled)
    self_test_gates(expect, disabled)
    self_test_legs(expect, disabled)
    self_test_carrier(expect, disabled)
    self_test_reference(expect, disabled)
    self_test_integrity(expect, disabled)
    self_test_carrier_form(expect, disabled)
    self_test_brc_rules(expect, disabled)
    self_test_brc_failures(expect, disabled)
    self_test_render_host(expect)
    self_test_brc_legs(expect, disabled)
    self_test_brc_stage(expect, disabled)
    self_test_registration(expect, disabled)
    self_test_suite(expect, disabled)
    self_test_vendor_graph(expect, disabled)
    self_test_vendor_nodes(expect)
    self_test_vendor_execution(expect, disabled)
    return failures
