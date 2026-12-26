#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Check vf_pelorus_analyze_vulkan's per-cell maps on hardware (issue #219, ADR-0177).

Reads the Pelorus blobs that FFmpeg's `showinfo` filter prints ("User Data="
hex after the Pelorus UUID line), decodes the header, the variance and banding
sections and their three maps, and applies the reader rules of `pel_blob_map()`
plus value checks. A payload in the zero-free carrier form (interop ABI 1.5,
ADR-0183: carrier UUID, then the COBS-encoded image, which NVENC streams carry)
is decoded as strictly as `pel_blob_unwrap()` does first. Called by
vulkan-format-matrix.sh and nvenc-udu-sei-smoke.sh; `--self-test` plants one
defect per rule and requires each to be rejected.

  analyze-maps-check.py maps LOG --grid COLSxROWS [--band-min X] [--band-max X]
  analyze-maps-check.py no-maps LOG --grid COLSxROWS
  analyze-maps-check.py contrast HIGH_LOG LOW_LOG --margin X
  analyze-maps-check.py same LOG_A LOG_B
  analyze-maps-check.py --self-test
"""

import argparse
import contextlib
import io
import math
import re
import runpy
import struct
import sys
import tempfile
from pathlib import Path

# Import shared interop constants from tools/tester by file path (issue #500).
_CONSTS_PATH = Path(__file__).resolve().parents[2] / "tools" / "tester" / "pelorus_interop_consts.py"
_CONSTS = runpy.run_path(str(_CONSTS_PATH))
PELORUS_MAGIC = _CONSTS["MAGIC"]
ABI_MAJOR = _CONSTS["ABI_MAJOR"]
HEADER_BYTES = _CONSTS["HEADER_BYTES"]
PELORUS_UUID = "e1d7c4a2-6b93-4f08-9a55-0f3c2db17e64"
CARRIER_UUID = "3f9b37b8-fd9a-4621-920e-9b78b55cf9b5"
HEADER_FMT = "<8sHHIIHHQBBHHHII"
BASE_HEADER_BYTES = struct.calcsize(HEADER_FMT)
if BASE_HEADER_BYTES > HEADER_BYTES:
    raise SystemExit("reader format longer than interop.h header: %d > %d"
                     % (BASE_HEADER_BYTES, HEADER_BYTES))
SEC_BANDING, SEC_VARIANCE, SEC_COMPLEXITY = 1, 2, 128
BANDING_FMT = "<ffIIff"
VARIANCE_FMT = "<fffIIII"
# Variance of in-range samples is at most 0.25; P010/P012 storage reaches
# slightly above 1.0 after the descriptor scale, so allow a hair over.
VAR_MAX = 0.2502
MAX_BLOBS = 64


class MapError(Exception):
    """A blob or map that a reader must refuse."""


def uncobs(enc):
    """Strict COBS decode, the rules of pel_blob_unwrap(): no zero byte, no block
    past the end, no empty final block after a full one."""
    out, pos, prev = bytearray(), 0, 0
    while pos < len(enc):
        code = enc[pos]
        if code == 0 or code - 1 > len(enc) - pos - 1:
            raise MapError("carrier: code byte %d at %d runs past the end" % (code, pos))
        if pos + code == len(enc) and code == 1 and prev == 0xFF:
            raise MapError("carrier: empty block after a full one (non-canonical)")
        block = enc[pos + 1:pos + code]
        if 0 in block:
            raise MapError("carrier: zero byte in a block at %d" % pos)
        out += block
        pos += code
        if code != 0xFF and pos < len(enc):
            out.append(0)
        prev = code
    return bytes(out)


# av_log's context prefix: "[<filter> @ <address>] " (group 1, the key of a
# pending UUID), with an optional level tag.
LOG_CONTEXT_RE = re.compile(r"(\[[^\[\]]+ @ (?:0x)?[0-9a-fA-F]+\] )(?:\[[a-z]+\] )?")
# The line showinfo prints for each frame, before the frame's side data.
FRAME_LINE_RE = re.compile(r"n: *([0-9]+) pts:")


def payload_hex(lines, index, form):
    """Payload digits of the "User Data=" line at `index`, or None without one.
    showinfo prints the payload one byte per log call, so a message of another
    FFmpeg thread can land inside it, and nothing in the log frames such a
    message: hex characters it starts with read as payload digits, and the blob
    carries no checksum. A payload is therefore read only when nothing else
    shares its line, its digits are whole bytes (and, for a blob, exactly its
    total_size), and the next line with its showinfo prefix is the empty line
    showinfo prints after every side data, so no digits were continued there.
    Anything else is refused, and the comparison fails instead of reading
    substituted bytes. The text before "User Data=" must be a log context, such
    as "[Parsed_showinfo_5 @ 0x1] ", so a message without a newline in front
    of it cannot hide the continuation, and a log that ends before showinfo's
    empty line is refused too."""
    match = re.match(r"(.*?)User Data=([0-9a-f]*)(.*)$", lines[index])
    if not match:
        return None
    prefix, digits, foreign = match.groups()
    if foreign.strip() or len(digits) % 2 or not LOG_CONTEXT_RE.fullmatch(prefix):
        return None
    if form == "blob" and (
        len(digits) < 32
        or len(digits) != 2 * struct.unpack("<I", bytes.fromhex(digits[24:32]))[0]
    ):
        return None
    after = (
        lines[i] for i in range(index + 1, len(lines)) if lines[i].startswith(prefix)
    )
    end = next(after, None)
    return digits if end is not None and end[len(prefix) :].strip() == "" else None


def drop_pending(pending, key, refused):
    """Forget the UUID that context `key` waits with. When it is a Pelorus or
    carrier UUID, its payload never came: record its line in `refused`."""
    form, number = pending.pop(key, None) or (None, 0)
    if form and refused is not None:
        refused.append(number)


def blobs_from_log(text, forms=None, refused=None, owners=None):
    """Pelorus blob images (header onward) in the order showinfo printed them.
    A carrier payload is decoded; `forms`, when a list, receives "blob" or
    "carrier" per image. A payload belongs to the UUID line of its own log
    context, so the line of another showinfo instance or thread is not read
    for it; each "User Data=" line ends its context's pending UUID.
    `refused`, when a list, receives the 1-based line number of each payload
    under a Pelorus or carrier UUID that `payload_hex` refused; payloads of
    foreign UUIDs are skipped without a record. A "User Data=" line without a
    log context is refused while any such UUID waits for its payload. It also
    receives the line number of each such UUID whose context prints another
    UUID, its next frame line or nothing more before the payload.
    `owners`, when a list, receives per image the frame number of its context's
    last showinfo frame line, or None before the first one. At most MAX_BLOBS
    images are kept; with `refused` the rest of the log is still checked."""
    blobs, pending, frame = [], {}, {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        context = LOG_CONTEXT_RE.match(line)
        if context is None:
            if refused is not None and "User Data=" in line and any(pending.values()):
                refused.append(index + 1)
            continue
        number = FRAME_LINE_RE.match(line, context.end())
        if number:
            drop_pending(pending, context.group(1), refused)
            frame[context.group(1)] = int(number.group(1))
            continue
        if "UUID=" in line:
            known = PELORUS_UUID in line or CARRIER_UUID in line
            form = "blob" if PELORUS_UUID in line else "carrier"
            drop_pending(pending, context.group(1), refused)
            pending[context.group(1)] = (form, index + 1) if known else None
            continue
        if "User Data=" not in line:
            continue
        form, _ = pending.pop(context.group(1), None) or (None, 0)
        digits = payload_hex(lines, index, form) if form else None
        if form and digits is None and refused is not None:
            refused.append(index + 1)
        if digits is not None and len(blobs) < MAX_BLOBS:
            data = bytes.fromhex(digits)
            blobs.append(uncobs(data) if form == "carrier" else data)
            if forms is not None:
                forms.append(form)
            if owners is not None:
                owners.append(frame.get(context.group(1)))
        if refused is None and len(blobs) >= MAX_BLOBS:
            break
    for key in list(pending):
        drop_pending(pending, key, refused)
    return blobs


def section_table(image, count, hsize):
    table = {}
    for i in range(count):
        raw = image[hsize + 16 * i:hsize + 16 * i + 16]
        if len(raw) < 16:
            raise MapError("section directory truncated")
        sid, off, size, _minor = struct.unpack("<IIII", raw)
        if off % 8 or off + size > len(image):
            raise MapError("section %#x lies outside the blob" % sid)
        table[sid] = image[off:off + size]
    return table


def read_map(image, hdr, off, size, cells, elem):
    """The pel_blob_map() checks: exact size, 8-aligned, past dir[], inside total_size."""
    if size != cells * elem:
        raise MapError("map size %d != %d cells x %d" % (size, cells, elem))
    if off % 8:
        raise MapError("map offset %d is not 8-aligned" % off)
    if off < hdr["hsize"] + 16 * hdr["count"]:
        raise MapError("map offset %d overlaps the header or directory" % off)
    if off > hdr["total"] or size > hdr["total"] - off:
        raise MapError("map at %d+%d leaves total_size %d" % (off, size, hdr["total"]))
    return image[off:off + size]


def decode(image):
    """Header, frame scalars and maps of one analyze blob (maps None when absent)."""
    if len(image) < BASE_HEADER_BYTES:
        raise MapError("blob shorter than the header")
    f = struct.unpack(HEADER_FMT, image[:BASE_HEADER_BYTES])
    hdr = {"total": f[3], "count": f[5], "hsize": f[6], "cols": f[10], "rows": f[11]}
    if (f[0] != PELORUS_MAGIC or f[1] != ABI_MAJOR
            or hdr["hsize"] < BASE_HEADER_BYTES or hdr["hsize"] % 8 != 0):
        raise MapError("bad magic, ABI major or header size")
    if hdr["total"] != len(image):
        raise MapError("total_size %d != blob length %d" % (hdr["total"], len(image)))
    table = section_table(image, hdr["count"], hdr["hsize"])
    if SEC_BANDING not in table or SEC_VARIANCE not in table:
        raise MapError("banding or variance section missing")
    band = struct.unpack(BANDING_FMT, table[SEC_BANDING][:24])
    var = struct.unpack(VARIANCE_FMT, table[SEC_VARIANCE][:28])
    out = {"hdr": hdr, "gvar": var[0], "gedge": var[1], "maps": None,
           "offsets": (band[2], band[3], var[3], var[4], var[5], var[6])}
    if not any(out["offsets"]):
        return out
    cells = hdr["cols"] * hdr["rows"]
    out["maps"] = {
        "band": list(read_map(image, hdr, band[2], band[3], cells, 1)),
        "var": list(struct.unpack("<%df" % cells, read_map(image, hdr, var[3], var[4], cells, 4))),
        "edge": list(read_map(image, hdr, var[5], var[6], cells, 1)),
    }
    return out


def mean(values):
    return sum(values) / len(values)


def map_problems(blob, grid):
    """Grid, presence and value rules for one blob that must carry maps."""
    hdr, maps = blob["hdr"], blob["maps"]
    if (hdr["cols"], hdr["rows"]) != grid:
        return ["grid %dx%d != expected %dx%d" % ((hdr["cols"], hdr["rows"]) + grid)]
    if maps is None:
        return ["no per-cell maps (all map offsets and sizes are zero)"]
    errs = []
    if not all(math.isfinite(v) and 0.0 <= v <= VAR_MAX for v in maps["var"]):
        errs.append("variance map element outside [0, %g]" % VAR_MAX)
    elif abs(mean(maps["var"]) - blob["gvar"]) > 1e-7 + 1e-4 * blob["gvar"]:
        errs.append("variance map mean %.9g != global_variance %.9g"
                    % (mean(maps["var"]), blob["gvar"]))
    if abs(mean(maps["edge"]) / 255.0 - blob["gedge"]) > 0.5 / 255.0 + 1e-6:
        errs.append("edge map mean %.6f != edge_density %.6f"
                    % (mean(maps["edge"]) / 255.0, blob["gedge"]))
    return errs


def load(path):
    """Decoded blobs of a showinfo log; a refused Pelorus payload fails the
    whole log, so no later frame stands in for it."""
    refused = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        blobs = blobs_from_log(fh.read(), refused=refused)
    if refused:
        raise MapError(
            "%s: Pelorus payload refused at line %s"
            % (path, ", ".join(str(n) for n in refused))
        )
    if not blobs:
        raise MapError("%s: no Pelorus blob in the showinfo log" % path)
    return [decode(b) for b in blobs]


def summary(blob):
    maps = blob["maps"]
    return "grid %dx%d band %.3f var %.6f edge %.3f" % (
        blob["hdr"]["cols"], blob["hdr"]["rows"], mean(maps["band"]) / 255.0,
        mean(maps["var"]), mean(maps["edge"]) / 255.0)


def parse_grid(text):
    cols, rows = text.lower().split("x")
    return int(cols), int(rows)


def cmd_maps(path, grid, band_min, band_max):
    errs = []
    for idx, blob in enumerate(load(path)):
        errs += ["frame %d: %s" % (idx, e) for e in map_problems(blob, grid)]
        if blob["maps"] is not None and not errs:
            band = mean(blob["maps"]["band"]) / 255.0
            if not band_min <= band <= band_max:
                errs.append("frame %d: banding map mean %.3f outside [%g, %g]"
                            % (idx, band, band_min, band_max))
            print("%s: %s" % (path, summary(blob)))
    return errs


def cmd_no_maps(path, grid):
    errs = []
    for idx, blob in enumerate(load(path)):
        hdr = blob["hdr"]
        if (hdr["cols"], hdr["rows"]) != grid:
            errs.append("frame %d: grid %dx%d != expected %dx%d"
                        % ((idx, hdr["cols"], hdr["rows"]) + grid))
        if any(blob["offsets"]):
            errs.append("frame %d: maps=0 still carries map offsets %s"
                        % (idx, blob["offsets"]))
    return errs


def contrast_problems(a, b, margin):
    """Blob `a` (banded) must score a banding-map mean at least `margin` above `b`."""
    if a["maps"] is None or b["maps"] is None:
        return ["contrast needs maps in both blobs"]
    ma, mb = mean(a["maps"]["band"]) / 255.0, mean(b["maps"]["band"]) / 255.0
    print("banding map mean: %.3f vs %.3f" % (ma, mb))
    if ma < mb + margin:
        return ["banding map mean %.3f is not %.3f above %.3f" % (ma, margin, mb)]
    return []


def cmd_contrast(high, low, margin):
    return contrast_problems(load(high)[0], load(low)[0], margin)


def cmd_same(path_a, path_b):
    return same_problems(load(path_a)[0], load(path_b)[0])


def same_problems(a, b):
    """Two formats of one picture give the same maps within quantisation noise."""
    if a["maps"] is None or b["maps"] is None:
        return ["same needs maps in both blobs"]
    errs = []
    for key, scale, tol in (("band", 255.0, 0.05), ("var", 1.0, None), ("edge", 255.0, 0.02)):
        x, y = mean(a["maps"][key]) / scale, mean(b["maps"][key]) / scale
        limit = tol if tol is not None else max(1e-6, abs(x) * 0.05)
        if not abs(x - y) <= limit:
            errs.append("%s map mean %.6f vs %.6f (tolerance %g)" % (key, x, y, limit))
    return errs


# ------------------------------------------------------------------ self-test

def pack_blob(cols, rows, band, var, edge, maps=True, hsize=None):
    """A blob laid out the way pelorus_analyze_maps.h packs it."""
    if hsize is None:
        hsize = BASE_HEADER_BYTES
    shift = hsize - BASE_HEADER_BYTES
    cells = cols * rows
    end = hsize + 3 * 16 + 32 + 24 + 16
    offs = [0] * 6
    if maps:
        b_off = end
        v_off = (b_off + cells + 7) & ~7
        e_off = (v_off + 4 * cells + 7) & ~7
        offs = [b_off, cells, v_off, 4 * cells, e_off, cells]
        end = e_off + cells
    gvar = sum(var) / cells
    gedge = sum(edge) / cells / 255.0
    image = bytearray(end)
    hdr = struct.pack(HEADER_FMT, PELORUS_MAGIC, ABI_MAJOR, 4, end, 131, 3, hsize, 0, 0, 8,
                      cols, rows, 0, 0x41524C50, 0)
    image[0:BASE_HEADER_BYTES] = hdr
    for i, (sid, off, size) in enumerate(((SEC_VARIANCE, 96 + shift, 28),
                                          (SEC_BANDING, 128 + shift, 24),
                                          (SEC_COMPLEXITY, 152 + shift, 16))):
        image[hsize + 16 * i:hsize + 16 + 16 * i] = struct.pack("<IIII", sid, off, size, 4)
    image[96 + shift:124 + shift] = struct.pack(VARIANCE_FMT, gvar, gedge, gedge,
                                                offs[2], offs[3], offs[4], offs[5])
    image[128 + shift:152 + shift] = struct.pack(BANDING_FMT, 0.5, 0.5, offs[0], offs[1], 0.0, 0.0)
    if maps:
        image[offs[0]:offs[0] + cells] = bytes(band)
        image[offs[2]:offs[2] + 4 * cells] = struct.pack("<%df" % cells, *var)
        image[offs[4]:offs[4] + cells] = bytes(edge)
    return bytes(image)


def cobs(data):
    """COBS as pel_blob_carrier_encode() writes it (no empty block after a final full one)."""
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


def as_log(image, carrier=False):
    uuid, data = (CARRIER_UUID, cobs(image)) if carrier else (PELORUS_UUID, image)
    return (
        "[Parsed_showinfo_5 @ 0x1] side data - User Data Unregistered SEI message: "
        "UUID=%s\n[Parsed_showinfo_5 @ 0x1] User Data=%s\n"
        "[Parsed_showinfo_5 @ 0x1] \n" % (uuid, data.hex())
    )


def carrier_self_test(good):
    """The carrier form decodes to the same image; corrupt stuffing is refused."""
    failures, forms = [], []
    if blobs_from_log(as_log(good, carrier=True), forms) != [good] or forms != [
        "carrier"
    ]:
        failures.append("carrier form of a valid blob not decoded to the blob")
    odd = as_log(good, carrier=True).replace(
        cobs(good).hex() + "\n", cobs(good).hex() + "0\n"
    )
    try:
        refused = blobs_from_log(odd) == []
    except ValueError:
        refused = False
    if not refused:
        failures.append("carrier with an odd hex digit not refused")
    if cobs(bytes(range(1, 255))) != b"\xff" + bytes(range(1, 255)):
        failures.append("cobs: a final full block got an empty block after it")
    enc = cobs(good)
    for label, bad in (
        ("zero byte in the carrier", enc[:5] + b"\x00" + enc[6:]),
        ("block past the end of the carrier", enc + b"\x09"),
        (
            "empty block after a final full block",
            b"\xff" + bytes(range(1, 255)) + b"\x01",
        ),
    ):
        try:
            ctx = "[Parsed_showinfo_5 @ 0x1] "
            blobs_from_log(
                "%sUUID=%s\n%sUser Data=%s\n%s\n"
                % (ctx, CARRIER_UUID, ctx, bad.hex(), ctx)
            )
        except MapError:
            continue
        failures.append("planted defect accepted: " + label)
    return failures


def compare_self_test(ok, low):
    """Plant contrast and sameness defects; return the failures."""
    failures = []
    if contrast_problems(ok, low, 0.25):
        failures.append("valid contrast rejected")
    for label, x, y in (("contrast inverted", low, ok), ("contrast equal", ok, ok)):
        if not contrast_problems(x, y, 0.25):
            failures.append("planted defect accepted: " + label)
    if same_problems(ok, ok):
        failures.append("identical maps reported as different")
    if not same_problems(ok, low):
        failures.append("planted defect accepted: different banding maps reported as same")
    return failures


def cli_self_test():
    """Require a usage error for a flag without its value; return the failures."""
    try:
        parse_args(["maps", "dummy.log", "--grid"])
    except SystemExit as exc:
        if exc.code != 2:
            return [f"missing flag value: expected exit 2, got {exc.code}"]
        return []
    return ["missing flag value accepted without error"]


def cli_refusal_self_test(good):
    """A log with one valid and one refused Pelorus payload fails every
    subcommand, whichever comes first and also behind the MAX_BLOBS limit; a
    foreign UUID's payload does not."""
    refused_log = as_log(good).replace(good.hex() + "\n", good.hex()[:-2] + "\n")
    foreign_log = as_log(good).replace(
        PELORUS_UUID, "00000000-0000-0000-0000-000000000000"
    )
    # Another thread's line break in front of "User Data=" takes its context away.
    bare_log = as_log(good).replace(
        "[Parsed_showinfo_5 @ 0x1] User Data=",
        "[Parsed_showinfo_5 @ 0x1] foreign message\nUser Data=",
    )
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        logs = {}
        for name, text in (
            ("valid", as_log(good)),
            ("mixed", as_log(good) + refused_log),
            ("refused-first", refused_log + as_log(good)),
            ("foreign", foreign_log + as_log(good)),
            ("full", as_log(good) * (MAX_BLOBS + 1)),
            ("refused-after-limit", as_log(good) * MAX_BLOBS + refused_log),
            ("no-context", as_log(good) + bare_log),
            ("no-context-foreign", as_log(good) + "User Data=00ff\n"),
        ):
            logs[name] = Path(tmp) / (name + ".log")
            logs[name].write_text(text, encoding="utf-8")
        for name, want in (
            ("valid", 0),
            ("mixed", 1),
            ("refused-first", 1),
            ("foreign", 0),
            ("full", 0),
            ("refused-after-limit", 1),
            ("no-context", 1),
            ("no-context-foreign", 0),
        ):
            log = str(logs[name])
            for argv in (
                ["maps", log, "--grid", "3x2"],
                ["same", log, log],
                ["contrast", log, log, "--margin", "0"],
            ):
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    got = main(argv)
                if got != want:
                    failures.append(
                        "cli %s on the %s log: expected exit %d, got %s"
                        % (argv[0], name, want, got)
                    )
    return failures


def split_payload_cases(ctx, digits):
    """(label, log body, read whole?) for payloads split by other threads' messages."""
    return split_payload_whole(ctx, digits) + split_payload_damaged(ctx, digits)


def split_payload_whole(ctx, digits):
    """The payload alone on its line, followed by showinfo's empty line."""
    return (("no message", digits, True),)


def split_payload_damaged(ctx, digits):
    """Split payloads that a reader must refuse: nothing frames the message."""
    lost = "ab" if digits[40:42] != "ab" else "cd"
    return (
        (
            "one message in mid-payload",
            digits[:40]
            + "EOF while reading input\n[in#0 @ 0x2] done\n"
            + ctx
            + digits[40:],
            False,
        ),
        (
            "two messages in mid-payload",
            digits[:40]
            + "Output #0\n"
            + ctx
            + digits[40:60]
            + "[x @ 0x2] y\n"
            + ctx
            + digits[60:],
            False,
        ),
        (
            "hex letters that replace a lost byte at equal length",
            digits[:40] + lost + " x\n" + ctx + digits[42:],
            False,
        ),
        (
            "a hex-led message after the last byte",
            digits + "de x\n" + ctx,
            False,
        ),
        ("a message after the last byte", digits + "Output #0\n" + ctx, False),
        (
            "hex letters that replace the last byte",
            digits[:-2] + "de x\n" + ctx + digits[-2:],
            False,
        ),
        (
            "an all-hex message in mid-payload",
            digits[:40] + "dead\n" + ctx + digits[40:],
            False,
        ),
        ("an all-hex message after the last byte", digits + "dead", False),
        ("an odd hex digit after the last byte", digits + "dea", False),
        (
            "an all-hex message replacing the last two bytes, tail continued",
            digits[:-4] + "dead\n" + ctx + digits[-4:],
            False,
        ),
    ) + split_payload_lost(ctx, digits)


def split_payload_lost(ctx, digits):
    """Split payloads with lost, extra or out-of-place digits, all refused."""
    return (
        ("a lost byte", digits[:40] + "EOF\n" + ctx + digits[42:], False),
        (
            "a message that starts with a hex digit",
            digits[:40] + "f: x\n" + ctx + digits[40:],
            False,
        ),
        (
            "a message that starts with hex letters",
            digits[:40] + "decoder x\n" + ctx + digits[40:],
            False,
        ),
        (
            "a lost byte under a message that starts with hex letters",
            digits[:40] + "decoder x\n" + ctx + digits[42:],
            False,
        ),
        ("a payload that never continues", digits[:40] + "EOF", False),
        ("a split inside the header", digits[:20] + "EOF\n" + ctx + digits[20:], False),
        (
            "two messages, one with hex letters",
            digits[:40]
            + "decoder\n"
            + ctx
            + digits[40:60]
            + "EOF\n"
            + ctx
            + digits[60:],
            False,
        ),
        (
            "four bytes past total_size, split by a hex-letter message",
            digits[:40] + "decoder x\n" + ctx + digits[40:] + "00000000",
            False,
        ),
        (
            "a split inside a byte, the log carries whole bytes",
            digits[:41] + "ab x\n" + ctx + digits[41:],
            False,
        ),
        (
            "four bytes past total_size, split by a two-letter message",
            digits[:40] + "de x\n" + ctx + digits[40:] + "00000000",
            False,
        ),
    )


def payload_framing_cases(ctx, digits, good):
    """Framing cases as (label, log, blobs wanted); see payload_framing_failures."""
    uuid = "%sUUID=%s\n" % (ctx, PELORUS_UUID)
    end = ctx + "\n"
    whole = ctx + "User Data=" + digits + "\n"
    swapped = digits[:-8] + "deadbeef\n"
    return (
        ("log ends after the payload", uuid + whole, []),
        (
            "message without a newline before User Data=",
            uuid + "[q] msgUser Data=" + swapped + "[q] " + digits[-8:] + "\n" + end,
            [],
        ),
        ("User Data= with no log context", uuid + "User Data=" + swapped + "\n", []),
        ("short blob payload", uuid + ctx + "User Data=abcd\n" + end, []),
        (
            "carrier payload continued on the next line",
            "%sUUID=%s\n%sUser Data=%s\n%s%s\n%s"
            % (ctx, CARRIER_UUID, ctx, digits[:40], ctx, digits[40:], end),
            [],
        ),
        (
            "payload after a foreign UUID",
            uuid + ctx + "UUID=00000000-0000-0000-0000-000000000000\n" + whole + end,
            [],
        ),
        (
            "refused payload, then one with no UUID",
            uuid + ctx + "User Data=" + digits + " x\n" + end + whole + end,
            [],
        ),
    ) + payload_context_cases(ctx, digits, good)


def payload_context_cases(ctx, digits, good):
    """Framing cases of other log contexts, as payload_framing_cases."""
    uuid = "%sUUID=%s\n" % (ctx, PELORUS_UUID)
    end = ctx + "\n"
    whole = ctx + "User Data=" + digits + "\n"
    other = digits[:-2] + ("11" if digits[-2:] == "00" else "00")
    return (
        (
            "message without a newline after the log context",
            uuid
            + ctx
            + "[q] msgUser Data="
            + other
            + "\n"
            + ctx
            + "[q] msg\n"
            + whole
            + end,
            [],
        ),
        (
            "User Data= of another context",
            uuid + "[zz @ 0x9] User Data=" + other + "\n[zz @ 0x9] \n" + whole + end,
            [good],
        ),
        (
            "level tag in the log context",
            uuid.replace(ctx, ctx + "[info] ")
            + whole.replace(ctx, ctx + "[info] ")
            + ctx
            + "[info] \n",
            [good],
        ),
        (
            "progress line before the empty line",
            uuid
            + whole
            + "frame=    1 fps=0.0 q=-0.0 size=N/A time=00:00:00.04\n"
            + end,
            [good],
        ),
    )


def payload_framing_failures(good):
    """Logs whose framing hides where the payload ends, or stale UUIDs: refused.
    A line without the context between the payload and the empty line is not
    the payload's and leaves it whole."""
    cases = payload_framing_cases("[Parsed_showinfo_5 @ 0x1] ", good.hex(), good)
    failures = []
    for label, log, want in cases:
        try:
            got = blobs_from_log(log)
        except (ValueError, struct.error, MapError) as exc:
            got = "raised %s" % type(exc).__name__
        if got != want:
            failures.append(
                "payload framing, %s: expected %s"
                % (label, "whole" if want else "refused")
            )
    return failures


def self_test_missing_payload(good):
    """A Pelorus UUID whose payload never comes is recorded by its line number;
    a foreign one is not, and contexts that interleave do not end each other."""
    ctx, other = "[Parsed_showinfo_5 @ 0x1] ", "[Parsed_showinfo_6 @ 0x2] "
    uuid = "%sUUID=%s\n" % (ctx, PELORUS_UUID)
    foreign = ctx + "UUID=00000000-0000-0000-0000-000000000000\n"
    whole = as_log(good)
    payload = "".join(whole.splitlines(True)[1:])
    frame = ctx + "n:   1 pts:      1 pts_time:1\n"
    failures = []
    for label, log, want in (
        ("at the end of the log", whole + uuid, [4]),
        ("before the next UUID", uuid + whole, [1]),
        ("before a foreign UUID", uuid + foreign, [1]),
        ("before the next frame", uuid + frame + payload, [1]),
        ("carrier", uuid.replace(PELORUS_UUID, CARRIER_UUID), [1]),
        ("foreign", foreign + frame + whole + foreign, []),
        (
            "two interleaved contexts",
            uuid
            + (other + frame[len(ctx) :])
            + uuid.replace(ctx, other)
            + payload
            + payload.replace(ctx, other),
            [],
        ),
    ):
        refused = []
        blobs_from_log(log, refused=refused)
        if refused != want:
            failures.append(
                "missing payload, %s: want lines %s, got %s" % (label, want, refused)
            )
    return failures


def self_test_split_payload(good):
    """A payload split by another thread's message is refused; one followed by a
    message after its last byte is read whole."""
    ctx, digits = "[Parsed_showinfo_5 @ 0x1] ", good.hex()
    head = "%sUUID=%s\n%sUser Data=" % (ctx, PELORUS_UUID, ctx)
    tail = "\n%s\n%scolor_range:unknown\n" % (ctx, ctx)
    failures = payload_framing_failures(good)
    for label, body, whole in split_payload_cases(ctx, digits):
        if blobs_from_log(head + body + tail) != ([good] if whole else []):
            failures.append(
                "split payload, %s: expected %s"
                % (label, "whole" if whole else "refused")
            )
    return failures


def self_test():
    band, var, edge = [200, 210, 220, 230, 240, 250], [1e-4] * 6, [10, 20, 30, 40, 50, 60]
    good = pack_blob(3, 2, band, var, edge)
    ok = decode(blobs_from_log(as_log(good))[0])
    failures = []
    failures.extend(self_test_split_payload(good))
    failures.extend(self_test_missing_payload(good))
    if map_problems(ok, (3, 2)):
        failures.append("valid blob rejected: %s" % map_problems(ok, (3, 2)))

    def rejected(label, image, grid=(3, 2)):
        try:
            problems = map_problems(decode(image), grid)
        except MapError:
            return
        if not problems:
            failures.append("planted defect accepted: " + label)

    rejected("no maps (the pre-#219 output)", pack_blob(3, 2, band, var, edge, maps=False))
    rejected("wrong grid", good, grid=(2, 3))
    bad = bytearray(good)
    bad[12:16] = struct.pack("<I", len(good) + 8)  # total_size past the received bytes
    rejected("total_size past the blob", bytes(bad))
    bad = bytearray(good)
    bad[96 + 12:96 + 16] = struct.pack("<I", struct.unpack("<I", good[108:112])[0] + 4)
    rejected("misaligned variance map", bytes(bad))
    bad = bytearray(good)
    bad[96 + 16:96 + 20] = struct.pack("<I", 20)
    rejected("variance map size not cells x 4", bytes(bad))
    bad = bytearray(good)
    bad[128 + 8:128 + 12] = struct.pack("<I", 8)
    rejected("banding map over the directory", bytes(bad))
    rejected("NaN variance", pack_blob(3, 2, band, [float("nan")] + var[1:], edge))
    rejected("variance above 0.25", pack_blob(3, 2, band, [0.3] + var[1:], edge))
    bad = bytearray(good)
    bad[96:100] = struct.pack("<f", 0.5)
    rejected("variance map mean != global_variance", bytes(bad))
    bad = bytearray(good)
    bad[100:104] = struct.pack("<f", 0.9)
    rejected("edge map mean != edge_density", bytes(bad))
    try:
        grown_blob = decode(pack_blob(3, 2, band, var, edge, hsize=56))
        if map_problems(grown_blob, (3, 2)):
            failures.append("grown header rejected: %s" % map_problems(grown_blob, (3, 2)))
        elif grown_blob["maps"] != ok["maps"]:
            failures.append("grown header maps differ from default blob")
    except MapError as exc:
        failures.append("grown header rejected: %s" % exc)
    rejected("short header hsize=40", pack_blob(3, 2, band, var, edge, hsize=40))
    rejected("unaligned header hsize=52", pack_blob(3, 2, band, var, edge, hsize=52))
    if blobs_from_log("User Data=00ff\n"):
        failures.append("a foreign SEI was read as a Pelorus blob")
    failures += carrier_self_test(good)
    failures += compare_self_test(ok, decode(pack_blob(3, 2, [10] * 6, var, edge)))
    failures += cli_self_test()
    failures += cli_refusal_self_test(good)
    for failure in failures:
        print("FAIL: " + failure, file=sys.stderr)
    print("analyze-maps-check self-test: %s" % ("FAIL" if failures else "PASS"))
    return 1 if failures else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for analyze-maps-check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run self-test suite")
    subparsers = parser.add_subparsers(dest="subcommand")

    p_maps = subparsers.add_parser("maps", help="check maps against bounds")
    p_maps.add_argument("log", help="path to showinfo log")
    p_maps.add_argument("--grid", required=True, help="COLSxROWS grid")
    p_maps.add_argument("--band-min", type=float, default=0.0, help="minimum banding threshold")
    p_maps.add_argument("--band-max", type=float, default=1.0, help="maximum banding threshold")

    p_nomaps = subparsers.add_parser("no-maps", help="assert no maps emitted")
    p_nomaps.add_argument("log", help="path to showinfo log")
    p_nomaps.add_argument("--grid", required=True, help="COLSxROWS grid")

    p_contrast = subparsers.add_parser("contrast", help="assert contrast between high and low logs")
    p_contrast.add_argument("high_log", help="path to high log")
    p_contrast.add_argument("low_log", help="path to low log")
    p_contrast.add_argument("--margin", type=float, required=True, help="contrast margin")

    p_same = subparsers.add_parser("same", help="assert identical maps")
    p_same.add_argument("log_a", help="path to log A")
    p_same.add_argument("log_b", help="path to log B")

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for checking analyze maps."""
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.self_test:
        return self_test()

    try:
        if args.subcommand == "maps":
            grid = parse_grid(args.grid)
            errs = cmd_maps(args.log, grid, args.band_min, args.band_max)
        elif args.subcommand == "no-maps":
            grid = parse_grid(args.grid)
            errs = cmd_no_maps(args.log, grid)
        elif args.subcommand == "contrast":
            errs = cmd_contrast(args.high_log, args.low_log, args.margin)
        elif args.subcommand == "same":
            errs = cmd_same(args.log_a, args.log_b)
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except (MapError, OSError, ValueError, struct.error) as exc:
        errs = [str(exc)]

    for err in errs:
        print("FAIL: " + err, file=sys.stderr)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
