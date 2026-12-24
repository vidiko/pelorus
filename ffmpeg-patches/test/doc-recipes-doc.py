# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Doc side of the zero-copy recipe smoke: the SPEC table and --check-doc.

Imported by doc-recipes-smoke.py; it parses the marked recipes in
docs/usage/ffmpeg.md and refuses a marker, fence or section that drifts.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
_cdr = __import__("importlib").import_module("check-doc-recipes")

doc_lines = _cdr.doc_lines
fences = _cdr.fences
fence_end = _cdr.fence_end
closes_fence = _cdr.closes_fence
FENCE_RE = _cdr.FENCE_RE
parse_block = _cdr.parse_block
GateError = _cdr.GateError
strip_comment = _cdr.strip_comment
is_ffmpeg_start = _cdr.is_ffmpeg_start

DOC_PATH = REPO_ROOT / "docs" / "usage" / "ffmpeg.md"

MARKER_RE = re.compile(r"<!--\s*recipe-run:\s*([^\s>]+)(?:\s+(.*?))?\s*-->")

SPEC = {
    "nvenc-nvdec-derived": {
        "section": "nvenc-nvdec--vulkan-filters--nvenc",
        "device_class": "cuda",
        "input_kind": "8bit",
        "filters_default": "pelorus_deband_vulkan",
        "expected_encoder": "hevc_nvenc",
        "needles": [
            "pixfmt:cuda",
            "Transferred CUDA image to Vulkan!",
            "Transferred Vulkan image to CUDA!",
            "Using input frames context (format cuda) with hevc_nvenc encoder",
        ],
        "variants": None,
    },
    "nvenc-swdec-separate": {
        "section": "nvenc-nvdec--vulkan-filters--nvenc",
        "device_class": "cuda",
        "input_kind": "8bit",
        "filters_default": "pelorus_deband_vulkan",
        "expected_encoder": "hevc_nvenc",
        "needles": [
            "Using input frames context (format cuda) with hevc_nvenc encoder",
        ],
        "variants": None,
    },
    "nvenc-swdec-p010": {
        "section": "nvenc-nvdec--vulkan-filters--nvenc",
        "device_class": "cuda",
        "input_kind": "10bit",
        "filters_default": "pelorus_deband_vulkan",
        "expected_encoder": "hevc_nvenc",
        "needles": [
            "Using input frames context (format cuda) with hevc_nvenc encoder",
        ],
        "variants": None,
    },
    "vulkan-hevc": {
        "section": "full-zero-copy-vulkan-decode--filters--vulkan-hw-encode",
        "device_class": "vulkan-hevc-encode",
        "input_kind": "8bit",
        "filters_default": "pelorus_deband_vulkan=range=15:thry=0.012",
        "expected_encoder": "hevc_vulkan",
        "needles": [
            "Using input frames context (format vulkan) with hevc_vulkan encoder",
        ],
        "variants": None,
    },
    "vaapi-h264": {
        "section": "zero-copy-into-vaapi-and-qsv-encoders-linux",
        "device_class": "vaapi",
        "input_kind": "8bit",
        "filters_default": "pelorus_deband_vulkan=tiling=drm",
        "expected_encoder": "h264_vaapi",
        "needles": [
            "tiling=drm",
            "Using input frames context (format vaapi) with h264_vaapi encoder",
        ],
        "variants": [
            {
                "name": "intel",
                "driver": "iHD",
                "vendor": "0x8086",
                "node_env": "INTEL_RENDER_NODE",
            },
            {
                "name": "amd",
                "driver": "radeonsi",
                "vendor": "0x1002",
                "node_env": "AMD_RENDER_NODE",
            },
        ],
    },
    "qsv-hevc": {
        "section": "zero-copy-into-vaapi-and-qsv-encoders-linux",
        "device_class": "qsv",
        "input_kind": "8bit",
        "filters_default": "pelorus_deband_vulkan=tiling=drm",
        "expected_encoder": "hevc_qsv",
        "needles": [
            "tiling=drm",
            "Using input frames context (format qsv) with hevc_qsv encoder",
        ],
        "variants": [
            {
                "name": "intel",
                "driver": "iHD",
                "vendor": "0x8086",
                "node_env": "INTEL_RENDER_NODE",
            },
        ],
    },
}


def heading_to_anchor(title):
    title = title.replace("`", "")
    title = "".join(c for c in title if c.isascii())
    cleaned = "".join(
        c if (c.isalnum() or c in (" ", "-", "_")) else "" for c in title.lower()
    )
    return cleaned.replace(" ", "-")


def extract_boundary_anchors(text):
    """Return anchor set linked by the Section column in the zero-copy boundary table."""
    anchors = set()
    in_table = False
    for line in text.split("\n"):
        if "| Encoder |" in line:
            in_table = True
            continue
        if in_table:
            if not line.strip().startswith("|"):
                break
            m = re.search(r"\[.*?\]\(#([^)]+)\)", line)
            if m:
                anchors.add(m.group(1))
    return anchors


def _fence_blocks(path, lines):
    """The fences of a document as the recipe gate reads them: a dict of
    {index of the opening line: (index of the first line, index after the last)}
    and the set of indexes from each opening line to its closing line."""
    blocks = {start - 1: (start, end) for start, end in fences(path, lines)}
    inside = {at for start, end in blocks.values() for at in range(start - 1, end + 1)}
    return blocks, inside


def _example_end(lines, start, opener):
    """(index of the line that ends the block ``opener`` opens on line ``start``,
    whether it surely closes it). A block is not surely closed if it meets a new
    opener of its own kind, the end of the document, or a line that may end it."""
    fence = opener.group(2)
    sure = True
    for at in range(start + 1, len(lines)):
        closed = closes_fence(lines[at], opener)
        if closed:
            return at, sure
        sure = sure and closed is not None
        inner = FENCE_RE.match(lines[at])
        if inner and inner.group(2).startswith(fence):
            return at, False
    return len(lines), False


def _example_lines(lines):
    """Two sets of line indexes: inside a closed code block, where a marker is only
    an example, and behind an opener without an end, where nobody can tell. Unlike
    fences() it reads on after a fault, so a device run survives one elsewhere."""
    inside, unsure = set(), set()
    at = 0
    while at < len(lines):
        opener = FENCE_RE.match(lines[at])
        if not opener:
            at += 1
            continue
        end, closed = _example_end(lines, at, opener)
        (inside if closed else unsure).update(range(at, end))
        at = end
    return inside, unsure


def collect_marked_recipes(text, wanted=None):
    """Return dict of {recipe_id: (marker_line_no, fence_line_no, command_str, nos)}
    for the ids in ``wanted``, or for all. A marker inside a code block is an
    example and is skipped, as in check_doc. Only the commands behind a selected
    marker are parsed, so a fault elsewhere in the document cannot stop a device
    run; check_doc refuses that fault. Two markers with one id, or a marker behind
    a block without an end, raise GateError: the run could test the wrong block."""
    lines = doc_lines(text)
    examples, unsure = _example_lines(lines)
    recipes = {}
    marked_at = {}
    for idx, line in enumerate(lines):
        m = MARKER_RE.match(line.strip())
        if not m or idx in examples:
            continue
        raw_id = m.group(1)
        if raw_id.startswith("none:") or raw_id == "none":
            continue
        if wanted is not None and raw_id not in wanted:
            continue
        if idx in unsure:
            msg = f"recipe-run id '{raw_id}' follows a code block without an end"
            raise GateError(f"{DOC_PATH}:{idx + 1}: {msg}")
        if raw_id in marked_at:
            msg = f"recipe-run id '{raw_id}' is marked on line {marked_at[raw_id]} too"
            raise GateError(f"{DOC_PATH}:{idx + 1}: {msg}")
        marked_at[raw_id] = idx + 1
        # Find next non-blank line
        k = idx + 1
        while k < len(lines) and not lines[k].strip():
            k += 1
        opener = FENCE_RE.match(lines[k]) if k < len(lines) else None
        if not opener:
            continue
        end = fence_end(DOC_PATH, lines, k, opener)
        _comments, commands = parse_block(DOC_PATH, lines, k + 1, end)
        if commands:
            _first_no, cmd, nos = commands[0]
            recipes[raw_id] = (idx + 1, k + 1, cmd, nos)
    return recipes


def _marker_findings(path, lines, blocks, i, seen_markers, anchor=None):
    """Findings for one recipe-run marker at line index i under section anchor."""
    marker_id = MARKER_RE.match(lines[i].strip()).group(1)
    findings = []
    k = i + 1
    while k < len(lines) and not lines[k].strip():
        k += 1
    if k not in blocks:
        findings.append(
            (path, i + 1, "recipe-run marker is not followed by a code fence")
        )
    elif not parse_block(path, lines, *blocks[k])[1]:
        findings.append(
            (path, i + 1, "recipe-run marker fence contains no ffmpeg command")
        )
    if marker_id != "none" and not marker_id.startswith("none:"):
        if marker_id in seen_markers:
            findings.append((path, i + 1, f"duplicate recipe-run id '{marker_id}'"))
        if marker_id in SPEC:
            seen_markers.add(marker_id)
            if anchor != SPEC[marker_id]["section"]:
                msg = (
                    f"recipe-run id '{marker_id}' sits in section '{anchor}', "
                    f"its boundary-table section is '{SPEC[marker_id]['section']}'"
                )
                findings.append((path, i + 1, msg))
        else:
            findings.append((path, i + 1, f"unknown recipe-run id '{marker_id}'"))
    return findings


def _unmarked_fence_finding(path, lines, block, anchor):
    """Finding when an ffmpeg fence in a boundary section lacks a marker, else None."""
    if not parse_block(path, lines, *block)[1]:
        return None
    prev = block[0] - 2
    while prev >= 0 and not lines[prev].strip():
        prev -= 1
    if prev >= 0 and MARKER_RE.match(lines[prev].strip()):
        return None
    msg = f"ffmpeg fence in boundary section '{anchor}' has no preceding recipe-run marker"
    return (path, block[0], msg)


def _doc_findings(path, text):
    """Findings for the recipe-run markers in ``text``."""
    lines = doc_lines(text)
    blocks, inside = _fence_blocks(path, lines)
    findings = []
    boundary_anchors = extract_boundary_anchors(text)
    cur_anchor = None
    seen_markers = set()
    for i, line in enumerate(lines):
        if i in blocks and cur_anchor in boundary_anchors:
            finding = _unmarked_fence_finding(path, lines, blocks[i], cur_anchor)
            if finding:
                findings.append(finding)
        if i in inside:
            continue
        if line.startswith("## "):
            cur_anchor = heading_to_anchor(line[3:].strip())
        elif MARKER_RE.match(line.strip()):
            findings += _marker_findings(
                path, lines, blocks, i, seen_markers, cur_anchor
            )
    for spec_id in sorted(SPEC):
        if SPEC[spec_id]["section"] not in boundary_anchors:
            msg = f"SPEC id '{spec_id}' section is not linked by the boundary table"
            findings.append((path, 1, msg))
        if spec_id not in seen_markers:
            findings.append((path, 1, f"SPEC id '{spec_id}' has no marker in doc"))
    return findings


def check_doc(path, text):
    """Static gate for docs/usage/ffmpeg.md: exit 0 clean, 1 findings, 2 when the
    text cannot be read as sh reads it."""
    try:
        findings = _doc_findings(path, text)
    except GateError as exc:
        print(f"doc-recipes-smoke --check-doc: {exc}")
        return 2
    for p, line_no, msg in findings:
        print(f"{p}:{line_no}: [check-doc] {msg}")
    if findings:
        print(f"doc-recipes-smoke --check-doc: {len(findings)} finding(s)")
        return 1
    print("doc-recipes-smoke --check-doc: ok")
    return 0
