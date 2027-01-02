#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Regression test for scripts/bench/fetch-corpus.sh (BUG-022, HISS-02, #135).

A dead URL, a corrupt body and a stalled server must each fail the fetch, name
the failing clip in stderr, and leave nothing at the cached-download path; a
good body must still succeed (positive control, so the failures above cannot
come from a broken harness).

Range pins must cache exactly the requested bytes, separately from whole files.
Invalid pins must fail before transfer. The ffmpeg arguments and metadata must
match the requested scale or native crop. A crop outside the frame or off the
chroma grid of the output format must fail; that check needs a real ffmpeg and says
so when it has none.

A generated clip (lavfi:gradients) must match its pinned sha256: a wrong pin,
a missing pin and a failed generation each fail, name the clip in stderr, and
leave no clip behind.

An extraction failure after a good download must remove the partial .yuv, name
the clip with EXTRACT FAILED: <name>, and exit 1.

--check-categories verifies category coverage against the lock file: an empty
category or an unknown clip exits 1; fully covered categories exit 0 with
nothing downloaded.

Every lock line names its licence (ninth column, ADR-0228): a missing or an
unknown licence fails before any download, and every line of the shipped
corpus.lock carries one.
"""

from __future__ import annotations

import hashlib
import http.server
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = pathlib.Path(
    os.environ.get(
        "FETCH_CORPUS_SCRIPT", ROOT / "scripts" / "bench" / "fetch-corpus.sh"
    )
)
GOOD_BODY = b"pelorus corpus fixture\n"
GOOD_SHA = hashlib.sha256(GOOD_BODY).hexdigest()
HANG_SECONDS = 8
DEADLINE_SECONDS = 2


class Handler(http.server.BaseHTTPRequestHandler):
    requests = 0

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        """Serve the fixtures and count even requests that fail."""
        Handler.requests += 1
        if self.path == "/good.bin":
            self._send(200, GOOD_BODY)
        elif self.path == "/ranged.bin":
            self._ranged()
        elif self.path == "/norange.bin":
            self._send(200, GOOD_BODY * 4096)
        elif self.path == "/corrupt.bin":
            self._send(200, b"<html>not the clip</html>")
        elif self.path == "/hang.bin":
            time.sleep(HANG_SECONDS)
            self._send(200, GOOD_BODY)
        else:
            self._send(404, b"<html>404 Not Found</html>")

    def _ranged(self) -> None:
        """Serve a single inclusive range, shortening it at EOF."""
        header = self.headers.get("Range")
        if header is None:
            self._send(200, GOOD_BODY)
            return
        first, last = map(int, header.removeprefix("bytes=").split("-"))
        last = min(last, len(GOOD_BODY) - 1)
        if first > last:
            self._send(416, b"")
            return
        self._send(
            206, GOOD_BODY[first : last + 1], f"bytes {first}-{last}/{len(GOOD_BODY)}"
        )

    def _send(self, code: int, body: bytes, content_range: str = "") -> None:
        """Send a response with its actual body length."""
        try:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            if content_range:
                self.send_header("Content-Range", content_range)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client gave up (deadline case); nothing to deliver

    def log_message(self, *_args: object) -> None:
        return


EMPTY_SHA = hashlib.sha256(b"").hexdigest()
STUB_OK = '#!/bin/sh\nfor a; do last="$a"; done\n: > "$last"\n'
STUB_LOG = STUB_OK + 'printf "%s\\n" "$@" > "$0.args"\n'
STUB_FAIL = '#!/bin/sh\nfor a; do last="$a"; done\n: > "$last"\nexit 1\n'


# Every failure names the corpus entry as "<KIND>: <name> (<detail>)".
NAMED = ": clip ("
DEFAULT_LICENCE = " | CC-BY-4.0"


def lock_row(
    url: str,
    sha: str,
    geometry: str = "16x16",
    *,
    name: str = "clip",
    licence: str = DEFAULT_LICENCE,
    seek: str = "-ss 0",
    pixfmt: str = "yuv420p",
) -> str:
    """Build a fixture row, allowing an omitted licence column."""
    row = f"{name} | {url} | {sha} | {seek} | {geometry} | {pixfmt} | 1 | 30"
    return f"{row}{licence}\n"


def fetch_in(
    tmpdir: pathlib.Path, rows: str, stub_text: str = STUB_OK
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run a lock file in a caller-owned directory for cache and argv inspection."""
    lock = tmpdir / "corpus.lock"
    stub = tmpdir / "ffmpeg-stub"
    # A repeated call in one directory finds the read-only stub of the first.
    stub.unlink(missing_ok=True)
    stub.write_text(stub_text)
    stub.chmod(0o500)
    lock.write_text(rows)
    env = dict(
        os.environ,
        FFMPEG=str(stub),
        CORPUS=str(tmpdir / "corpus"),
        CORPUS_LOCK=str(lock),
        CURL_MAX_TIME=str(DEADLINE_SECONDS),
    )
    start = time.monotonic()
    proc = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=HANG_SECONDS * 3,
        check=False,
    )
    return proc, time.monotonic() - start


def run_fetch(
    port: int,
    name: str,
    sha: str,
    url: str = "",
    stub_text: str = STUB_OK,
    licence: str = DEFAULT_LICENCE,
    geometry: str = "16x16",
) -> tuple[int, float, list[str], str]:
    """Fetch one clip and report its exit status, timing, files and diagnostics."""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        corpus = tmpdir / "corpus"
        url = url or f"http://127.0.0.1:{port}/{name}"
        row = lock_row(url, sha, geometry, licence=licence)
        proc, elapsed = fetch_in(tmpdir, row, stub_text)
        leftovers = sorted(p.name for p in corpus.iterdir()) if corpus.exists() else []
        return proc.returncode, elapsed, leftovers, proc.stderr


def run_check_categories(
    categories_text: str,
    lock_text: str = "clip | http://127.0.0.1/clip.bin | 00 | -ss 0 | 16x16 | yuv420p | 1 | 30 | CC-BY-4.0\n",
) -> tuple[int, str, str, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        corpus = tmpdir / "corpus"
        lock = tmpdir / "corpus.lock"
        categories = tmpdir / "corpus.categories"
        lock.write_text(lock_text)
        categories.write_text(categories_text)
        env = dict(
            os.environ,
            CORPUS=str(corpus),
            CORPUS_LOCK=str(lock),
            CORPUS_CATEGORIES=str(categories),
        )
        proc = subprocess.run(
            ["bash", str(SCRIPT), "--check-categories"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        leftovers = sorted(p.name for p in corpus.iterdir()) if corpus.exists() else []
        return proc.returncode, proc.stdout, proc.stderr, leftovers


def check_downloads(port: int, failures: list[str]) -> None:
    """Check HTTP errors, deadlines, checksum failures and extraction cleanup."""
    for name, sha, label, error in (
        ("missing.bin", GOOD_SHA, "404", "DOWNLOAD FAILED"),
        ("corrupt.bin", GOOD_SHA, "checksum mismatch", "SHA MISMATCH"),
    ):
        rc, _elapsed, left, err = run_fetch(port, name, sha)
        if f"  {error}{NAMED}" not in err:
            failures.append(f"{label}: expected {error}: {err!r}")
        if rc == 0:
            failures.append(f"{label}: fetch exited 0")
        if left:
            failures.append(f"{label}: files left behind: {left}")
        if NAMED not in err:
            failures.append(f"{label}: clip not named as ': clip (' in stderr: {err!r}")

    rc, elapsed, left, err = run_fetch(port, "hang.bin", GOOD_SHA)
    if rc == 0:
        failures.append("stalled server: fetch exited 0")
    if elapsed >= HANG_SECONDS:
        failures.append(f"stalled server: no deadline ({elapsed:.1f}s)")
    if left:
        failures.append(f"stalled server: files left behind: {left}")
    if NAMED not in err:
        failures.append(
            f"stalled server: clip not named as ': clip (' in stderr: {err!r}"
        )

    rc, _elapsed, left, _err = run_fetch(port, "good.bin", GOOD_SHA)
    if rc != 0:
        failures.append(f"positive control: fetch exited {rc}")
    if "good.bin" not in left or "clip.yuv" not in left:
        failures.append(f"positive control: expected good.bin and clip.yuv, got {left}")

    # Extract failure: stub fails during extraction after a good download
    rc, _elapsed, left, err = run_fetch(port, "good.bin", GOOD_SHA, stub_text=STUB_FAIL)
    if rc != 1:
        failures.append(f"extract failure: expected exit 1, got {rc}")
    if "EXTRACT FAILED: clip" not in err:
        failures.append(
            f"extract failure: 'EXTRACT FAILED: clip' not in stderr: {err!r}"
        )
    if "clip.yuv" in left:
        failures.append(f"extract failure: clip.yuv left behind: {left}")


def check_range_cache(port: int, failures: list[str]) -> None:
    """Keep two slices and the full source distinct, and fetch each only once."""
    url = f"http://127.0.0.1:{port}/ranged.bin"
    rows = ""
    expected = {}
    for name, span, body in (
        ("clip", "3-9", GOOD_BODY[3:10]),
        ("first", "0-0", GOOD_BODY[:1]),
        ("whole", "", GOOD_BODY),
    ):
        source = f"{url}#bytes={span}" if span else url
        sha = hashlib.sha256(body).hexdigest()
        rows += lock_row(source, sha, name=name)
        expected[f"ranged.bin.{span}" if span else "ranged.bin"] = body
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        proc, _ = fetch_in(tmpdir, rows)
        corpus = tmpdir / "corpus"
        if proc.returncode or not (corpus / "clip.yuv").is_file():
            failures.append(
                f"range extraction failed: {proc.returncode}, {proc.stderr!r}"
            )
        cached = {p.name: p.read_bytes() for p in corpus.glob("ranged.bin*")}
        if cached != expected:
            failures.append(f"range cache: expected {expected!r}, got {cached!r}")
        before = Handler.requests
        proc, _ = fetch_in(tmpdir, rows)
        if proc.returncode or Handler.requests != before:
            failures.append(
                f"range cache hit: exit {proc.returncode}, "
                f"{Handler.requests - before} new requests: {proc.stderr!r}"
            )

        # A cache entry linked from shared storage counts by the size of its target.
        for number, name in enumerate(expected):
            if name not in cached:
                continue  # Already reported above; keep the other checks running.
            target = tmpdir / f"shared-{number}"
            (corpus / name).rename(target)
            (corpus / name).symlink_to(target)
        proc, _ = fetch_in(tmpdir, rows)
        if proc.returncode or Handler.requests != before:
            failures.append(
                f"linked range cache: exit {proc.returncode}, "
                f"{Handler.requests - before} new requests: {proc.stderr!r}"
            )


def check_range_failures(port: int, failures: list[str]) -> None:
    """Reject ignored and short ranges before SHA verification or publication."""
    # Pin the whole fixture so a short or ignored response can pass the SHA check.
    for path, error in (
        ("norange.bin#bytes=3-9", "DOWNLOAD FAILED"),
        (f"good.bin#bytes=0-{len(GOOD_BODY) - 1}", "DOWNLOAD FAILED"),
        ("ranged.bin#bytes=0-99", "DOWNLOAD FAILED"),
        ("ranged.bin#bytes=3-9", "SHA MISMATCH"),
    ):
        rc, _, left, err = run_fetch(port, path, GOOD_SHA)
        if rc != 1 or left or f"  {error}{NAMED}" not in err:
            failures.append(f"{path}: expected {error}, got {rc}, {left}, {err!r}")
        if path.startswith("norange.bin") and "(63)" not in err:
            failures.append(
                f"{path}: curl did not enforce the file size limit: {err!r}"
            )

    # A cached copy with the pinned SHA must still have the requested length.
    for span, error in (("0-99", "DOWNLOAD FAILED"), ("0-2", "SHA MISMATCH")):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            corpus = tmpdir / "corpus"
            corpus.mkdir()
            (corpus / f"ranged.bin.{span}").write_bytes(GOOD_BODY)
            url = f"http://127.0.0.1:{port}/ranged.bin#bytes={span}"
            proc, _ = fetch_in(tmpdir, lock_row(url, GOOD_SHA))
            if proc.returncode != 1 or f"{error}: clip" not in proc.stderr:
                failures.append(
                    f"cached range {span}: {proc.returncode}, {proc.stderr!r}"
                )


def check_corrupt_cache(port: int, failures: list[str]) -> None:
    """Replace a cached file whose content does not match the pin."""
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        cached = tmpdir / "corpus" / "good.bin"
        cached.parent.mkdir()
        cached.write_bytes(b"x" * len(GOOD_BODY))
        row = lock_row(f"http://127.0.0.1:{port}/good.bin", GOOD_SHA)
        proc, _ = fetch_in(tmpdir, row)
        if proc.returncode or cached.read_bytes() != GOOD_BODY:
            failures.append(f"corrupt cache: {proc.returncode}, {proc.stderr!r}")


def check_invalid_pins(port: int, failures: list[str]) -> None:
    """Reject malformed fields before any HTTP request, including boundary values."""
    bad_ranges = (
        "#bytes=5-2",
        "#bytes=-5",
        "#bytes=5-",
        "#bytes=a-b",
        "#foo",
        "#",
        "#bytes=007-9",
        "#bytes=0-09",
        "#bytes=0-1234567890123456789",
        "#bytes=0-12345678901234567890",
        "#foo#bytes=0-1",
        r"#bytes=0-\1",
    )
    bad_geometry = (
        "16x16+4",
        "16x16+4+",
        "0x16",
        "16x0",
        "16x16-4+4",
        "16",
        "axb",
        "016x16",
        "16x16+0+08",
        "16x16+1234567890123456789+0",
        r"16x\16",
    )
    source = f"http://127.0.0.1:{port}/good.bin"
    cases = [(source + fragment, "16x16", "BAD RANGE") for fragment in bad_ranges]
    cases.extend((source, geometry, "BAD GEOMETRY") for geometry in bad_geometry)
    cases.append(("lavfi:gradients", "16x16+0+0", "BAD GEOMETRY"))
    cases.append(("lavfi:gradients#bytes=0-1", "16x16", "BAD RANGE"))
    for url, geometry, error in cases:
        before = Handler.requests
        rc, _, left, err = run_fetch(port, "", GOOD_SHA, url, geometry=geometry)
        if rc != 1 or left or f"  {error}{NAMED}" not in err:
            failures.append(
                f"{url} {geometry}: expected {error}, got {rc}, {left}, {err!r}"
            )
        if Handler.requests != before:
            failures.append(f"{url} {geometry}: HTTP request before validation")


def crop_filter(w: int, h: int, x: int, y: int) -> str:
    """Return the crop that refuses a rectangle ffmpeg would move or round."""
    return (
        f"crop='if(gte(iw,{x}+{w})*not(mod({x},hsub))*not(mod({w},hsub)),{w},-1)'"
        f":'if(gte(ih,{y}+{h})*not(mod({y},vsub))*not(mod({h},vsub)),{h},-1)':{x}:{y}"
    )


def y4m_clip(chroma: str) -> tuple[bytes, bytes]:
    """Return the luma plane and the one-frame 64x64 file for a chroma format."""
    luma = bytes((3 * col + 5 * row) % 256 for row in range(64) for col in range(64))
    size = {"420jpeg": 2048, "422": 4096}[chroma]
    header = f"YUV4MPEG2 W64 H64 F30:1 C{chroma}\nFRAME\n".encode()
    return luma, header + luma + bytes([128]) * size


def crop_problem(
    stub: str, chroma: str, seek: str, rect: tuple[int, int, int, int], valid: bool
) -> str:
    """Crop one cached clip and return what is wrong, or an empty string."""
    w, h, x, y = rect
    luma, clip = y4m_clip(chroma)
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        corpus = tmpdir / "corpus"
        corpus.mkdir()
        # A cached file with the pinned sha256 needs no transfer.
        (corpus / "clip.y4m").write_bytes(clip)
        sha = hashlib.sha256(clip).hexdigest()
        url = "http://127.0.0.1:1/clip.y4m"
        row = lock_row(url, sha, f"{w}x{h}+{x}+{y}", seek=seek)
        proc, _ = fetch_in(tmpdir, row, stub)
        out = corpus / "clip.yuv"
        if not valid:
            if proc.returncode == 0 or "EXTRACT FAILED: clip" not in proc.stderr:
                return f"bad crop accepted: {proc.stderr!r}"
            return "clip left behind" if out.exists() else ""
        want = b"".join(luma[r * 64 + x : r * 64 + x + w] for r in range(y, y + h))
        if proc.returncode or out.read_bytes()[: w * h] != want:
            return f"wrong region: {proc.stderr!r}"
    return ""


def packed_crop_problem(stub: str) -> str:
    """Crop to yuyv422, where every second output byte is luma."""
    luma, clip = y4m_clip("422")
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = pathlib.Path(tmp)
        corpus = tmpdir / "corpus"
        corpus.mkdir()
        (corpus / "clip.y4m").write_bytes(clip)
        sha = hashlib.sha256(clip).hexdigest()
        url = "http://127.0.0.1:1/clip.y4m"
        row = lock_row(url, sha, "16x8+4+6", pixfmt="yuyv422")
        proc, _ = fetch_in(tmpdir, row, stub)
        if proc.returncode:
            return f"yuyv422 crop failed: {proc.stderr!r}"
        want = b"".join(luma[r * 64 + 4 : r * 64 + 20] for r in range(6, 14))
        got = (corpus / "clip.yuv").read_bytes()
        if len(got) != 2 * len(want) or got[::2] != want:
            return "yuyv422 crop written in another pixel layout"
    return ""


def check_crop_bounds(failures: list[str]) -> bool:
    """Crop 64x64 frames to yuv420p with a real ffmpeg; return False without one."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return False
    stub = f'#!/bin/sh\nexec "{ffmpeg}" "$@"\n'
    # 4:2:2 allows odd rows, yuv420p does not. The result must not depend on the
    # seek, which moves the conversion that ffmpeg inserts on its own.
    sources = [(c, s) for c in ("420jpeg", "422") for s in ("-ss 0", "")]
    for rect, valid in (
        ((16, 8, 48, 56), True),
        ((16, 8, 4, 6), True),
        ((16, 16, 50, 0), False),
        ((16, 16, 0, 50), False),
        ((16, 16, 1000, 1000), False),
        ((16, 16, 3, 0), False),
        ((16, 16, 0, 3), False),
        ((15, 16, 0, 0), False),
        ((16, 15, 0, 0), False),
    ):
        for chroma, seek in sources:
            problem = crop_problem(stub, chroma, seek, rect, valid)
            if problem:
                failures.append(f"{rect} from {chroma}, seek {seek!r}: {problem}")
    problem = packed_crop_problem(stub)
    if problem:
        failures.append(problem)
    return True


def check_geometry(port: int, failures: list[str]) -> None:
    """Verify native crop and bicubic scale arguments and output dimensions."""
    url = f"http://127.0.0.1:{port}/good.bin"
    # Width and height differ, so a swap of the two cannot pass.
    for geometry, expected in (
        ("16x8+4+6", f"format=yuv420p,{crop_filter(16, 8, 4, 6)},format=yuv420p"),
        ("16x8+0+0", f"format=yuv420p,{crop_filter(16, 8, 0, 0)},format=yuv420p"),
        ("16x8", "scale=16:8:flags=bicubic,format=yuv420p"),
    ):
        row = lock_row(url, GOOD_SHA, geometry)
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = pathlib.Path(tmp)
            proc, _ = fetch_in(tmpdir, row, STUB_LOG)
            if proc.returncode:
                failures.append(f"{geometry}: fetch failed: {proc.stderr!r}")
                continue
            args = (tmpdir / "ffmpeg-stub.args").read_text().splitlines()
            if ("-vf", expected) not in zip(args, args[1:], strict=False):
                failures.append(f"{geometry}: expected -vf {expected}, got {args}")
            if "+" in geometry and any("scale=" in arg for arg in args):
                failures.append(f"{geometry}: unexpected scaling: {args}")
            meta = (tmpdir / "corpus" / "clip.meta").read_text().splitlines()
            if "width=16" not in meta or "height=8" not in meta:
                failures.append(f"{geometry}: incorrect dimensions: {meta}")


def check_generated(port: int, failures: list[str]) -> None:
    """Verify generated bytes against the pin and clean up failed generations."""
    # Generated clip: the stub writes an empty file, so EMPTY_SHA is the good pin.
    for sha, stub_text, label in (
        ("0" * 64, STUB_OK, "generated clip, wrong pin"),
        ("-", STUB_OK, "generated clip, no pin"),
        (EMPTY_SHA, STUB_FAIL, "generated clip, generation failed"),
    ):
        rc, _elapsed, left, err = run_fetch(port, "", sha, "lavfi:gradients", stub_text)
        if rc == 0:
            failures.append(f"{label}: fetch exited 0")
        if left:
            failures.append(f"{label}: files left behind: {left}")
        if NAMED not in err:
            failures.append(f"{label}: clip not named as ': clip (' in stderr: {err!r}")
    rc, _elapsed, left, _err = run_fetch(port, "", EMPTY_SHA, "lavfi:gradients")
    if rc != 0:
        failures.append(f"generated clip positive control: fetch exited {rc}")
    if left != ["clip.meta", "clip.yuv"]:
        failures.append(
            f"generated clip positive control: expected clip.meta and clip.yuv, got {left}"
        )


LICENCES = {
    "CC-BY-3.0",
    "CC-BY-4.0",
    "CC-BY-SA-4.0",
    "CC-BY-NC-ND-4.0",
    "no-copyright",
    "generated",
}


def check_licences(port: int, failures: list[str]) -> None:
    """Check licence refusals and the shipped lock's licence column."""
    for licence, needle, label in (
        ("", "NO LICENCE PINNED: clip", "no licence column"),
        (" | ", "NO LICENCE PINNED: clip", "empty licence"),
        (" | proprietary", "UNKNOWN LICENCE: clip", "unknown licence"),
    ):
        rc, _elapsed, left, err = run_fetch(port, "good.bin", GOOD_SHA, licence=licence)
        if rc != 1:
            failures.append(f"{label}: expected exit 1, got {rc}")
        if needle not in err:
            failures.append(f"{label}: {needle!r} not in stderr: {err!r}")
        if left:
            failures.append(f"{label}: downloaded before the licence check: {left}")
    lock = ROOT / "scripts" / "bench" / "corpus.lock"
    for line in lock.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = [f.strip() for f in line.split("|")]
        if len(fields) != 9 or fields[8] not in LICENCES:
            failures.append(
                f"shipped corpus.lock: line without an allowed licence: {fields[0]}"
            )


def check_categories(failures: list[str]) -> None:
    """Check missing, unknown and fully covered category entries."""
    # 1. Boundary: categories file with one empty category -> exits 1, output has MISSING <cat>
    rc, out, err, left = run_check_categories("cat1 | | #198, filter\n")
    combined = out + err
    if rc != 1:
        failures.append(f"check-categories empty category: expected exit 1, got {rc}")
    if "MISSING cat1" not in combined:
        failures.append(
            f"check-categories empty category: 'MISSING cat1' not in output: {combined!r}"
        )
    if left:
        failures.append(
            f"check-categories empty category: files downloaded/left behind: {left}"
        )

    # 2. Negative: category naming a clip absent from the lock -> exits 1
    rc, _out, err, left = run_check_categories("cat1 | absent_clip | #198, filter\n")
    if rc != 1:
        failures.append(f"check-categories absent clip: expected exit 1, got {rc}")
    if "UNKNOWN CLIP: absent_clip in category cat1" not in err:
        failures.append(
            f"check-categories absent clip: clip not named in stderr: {err!r}"
        )
    if left:
        failures.append(
            f"check-categories absent clip: files downloaded/left behind: {left}"
        )

    # 3. Positive: all categories covered -> exits 0, nothing downloaded
    rc, out, _err, left = run_check_categories(
        "cat1 | clip | #198, filter\ncat2 | clip | #200\n"
    )
    if rc != 0:
        failures.append(f"check-categories covered: expected exit 0, got {rc}")
    if "cat1: clip" not in out or "cat2: clip" not in out:
        failures.append(
            f"check-categories covered: expected categories not in output: {out!r}"
        )
    if left:
        failures.append(
            f"check-categories covered: files downloaded/left behind: {left}"
        )


def check_parked_categories(failures: list[str]) -> None:
    """Accept parked entries only with a numeric issue reference."""
    # 4. Positive: a category parked by issue -> exits 0, output has PARKED <cat> with the issue
    rc, out, _err, left = run_check_categories(
        "cat1 | clip | #200\ncat2 | parked #413 | #198, denoise\n"
    )
    if rc != 0:
        failures.append(f"check-categories parked: expected exit 0, got {rc}")
    if "PARKED cat2: no pinned set, #413 (used by #198, denoise)" not in out:
        failures.append(f"check-categories parked: PARKED line not in output: {out!r}")
    if left:
        failures.append(
            f"check-categories parked: files downloaded/left behind: {left}"
        )

    # 5. Negative: 'parked' without an issue number is no decision -> exits 1 as an unknown clip
    for bare in ("parked", "parked #", "parked #413x"):
        rc, _out, err, _left = run_check_categories(f"cat1 | {bare} | #198\n")
        if rc != 1:
            failures.append(f"check-categories {bare!r}: expected exit 1, got {rc}")
        if "UNKNOWN CLIP" not in err:
            failures.append(
                f"check-categories {bare!r}: not reported as unknown clip: {err!r}"
            )


def main() -> int:
    """Run all offline fetch checks against a loopback server and ffmpeg stub."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    failures: list[str] = []
    check_downloads(port, failures)
    check_range_cache(port, failures)
    check_range_failures(port, failures)
    check_corrupt_cache(port, failures)
    check_invalid_pins(port, failures)
    check_geometry(port, failures)
    bounds = check_crop_bounds(failures)
    check_generated(port, failures)
    check_licences(port, failures)
    check_categories(failures)
    check_parked_categories(failures)
    server.shutdown()
    for failure in failures:
        print(f"FAIL: {failure}", file=sys.stderr)
    if not bounds:
        print(
            "fetch-corpus.sh: no ffmpeg on PATH, crop bounds and packed crop NOT checked"
        )
    if not failures:
        print(
            "fetch-corpus.sh: ranges, crop and scale arguments, 404, corrupt body, stalled server, extract failures, "
            "unpinned/mismatched generated clips, licence column, and category coverage all verified"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
