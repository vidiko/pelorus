#!/usr/bin/env python3
# deband-compare.py — compare pre-debanded YUV inputs after identical encodes.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Compare deband arms at three shared bitrates against the unfiltered source."""

import argparse
import contextlib
import importlib.util
import io
import json
import math
import shutil
import subprocess  # nosec B404 - exception type only; run-bench.py runs the tools
import sys
import tempfile
import unittest
from bisect import bisect_left
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
METRICS = ("ssimulacra2", "vmaf", "cambi")
RECORD = "deband-record.json"
REPORT = "REPORT.md"
OUTPUTS = (REPORT, RECORD)


def load_module(path):
    """Load a repository helper by path under isolated Python."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bench = load_module(HERE / "run-bench.py")
bd_rate = load_module(HERE / "bd_rate.py").bd_rate
make_record = load_module(HERE / "make-record.py")
shape = load_module(HERE.parents[1] / "tools/tester/pelorus_json_shape.py")


def unique_object(pairs):
    """Reject duplicate JSON members before a decoder can discard evidence."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def read_json(path):
    """Include the input path in parse errors."""
    try:
        return json.loads(
            Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_object
        )
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


SCHEMA = read_json(HERE / "deband-record.schema.json")


def mode_parser():
    """Declare the switches that replace a comparison."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check-record", metavar="FILE", help="validate a record")
    group.add_argument("--self-test", action="store_true", help="run the tests")
    return parser


def parse_mode(argv):
    """Split off a mode switch; it takes no comparison arguments beside it."""
    parser = mode_parser()
    mode, rest = parser.parse_known_args(argv)
    if rest and (mode.self_test or mode.check_record is not None):
        parser.error("unexpected arguments: " + " ".join(rest))
    return mode, rest


def parse_args(argv):
    """Collect raw inputs and shared encoder settings."""
    parser = argparse.ArgumentParser(description=__doc__, parents=[mode_parser()])
    for name in ("ffmpeg", "vmaf", "src", "pixfmt", "encoder", "preset", "clip", "out"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("width", "height", "frames", "bitdepth"):
        parser.add_argument(f"--{name}", required=True, type=int)
    parser.add_argument("--fps", required=True, type=float)
    parser.add_argument("--cq", required=True, type=int, nargs="+")
    parser.add_argument(
        "--arm", action="extend", nargs="+", default=[], metavar="NAME=FILE.yuv"
    )
    parser.add_argument(
        "--arm-info", action="extend", nargs="+", default=[], metavar="NAME=INFO.json"
    )
    parser.add_argument("--clean-reference")
    parser.add_argument(
        "--device-name", help="encoder device (default: query nvidia-smi)"
    )
    parser.add_argument("--ffmpeg-timeout", type=int, default=1800)
    parser.add_argument("--vmaf-timeout", type=int, default=300)
    parser.set_defaults(pelorus_src=None, cambi=True)
    return parser.parse_args(argv)


def assignments(entries, label):
    """Resolve named paths without letting repeated arguments shadow an input."""
    result = {}
    for entry in entries:
        name, _, path = entry.partition("=")
        if name == "baseline":
            raise ValueError("baseline is reserved for --src")
        if name not in SCHEMA["properties"]["arms"]["properties"]:
            raise ValueError(f"unknown arm {name!r}")
        if name in result:
            raise ValueError(f"duplicate {label} for {name}")
        if not path:
            raise ValueError(f"{label} requires NAME=FILE: {entry!r}")
        result[name] = path
    return result


def raw_size(args):
    """Count both chroma planes with each subsampled dimension rounded up."""
    depth = {"yuv420p": 8, "yuv420p10le": 10}.get(args.pixfmt)
    if depth is None:
        raise ValueError(f"unsupported pixfmt {args.pixfmt}")
    if args.bitdepth != depth:
        raise ValueError(f"bitdepth must be {depth} for {args.pixfmt}")
    for key in ("width", "height", "frames", "fps", "ffmpeg_timeout", "vmaf_timeout"):
        value = getattr(args, key)
        if value <= 0 or not math.isfinite(value):
            raise ValueError(f"{key} must be finite and positive")
    chroma = ((args.width + 1) // 2) * ((args.height + 1) // 2)
    return (
        (args.width * args.height + 2 * chroma) * args.frames * (1 if depth == 8 else 2)
    )


def arm_info(names, paths):
    """Validate metadata using the same closed object as the saved record."""
    if missing := names - paths.keys():
        raise ValueError(f"missing info for {sorted(missing)}")
    if extra := paths.keys() - names:
        raise ValueError(f"extra info for {sorted(extra)}")
    info = {
        "baseline": dict(
            tool="none", version="n/a", settings="unfiltered", device="n/a"
        )
    }
    schema = SCHEMA["$defs"]["info"] | {"$defs": SCHEMA["$defs"]}
    for name, path in paths.items():
        info[name] = read_json(path)
        if errors := shape.validate_schema(info[name], schema):
            raise ValueError(f"{name} info {path}: {errors[0]}")
    return info


def prepare(args):
    """Refuse invalid inputs before any encoder or device query runs."""
    args.cq = sorted(set(args.cq))
    if len(args.cq) < 4:
        raise ValueError("need at least 4 distinct CQ values")
    inputs = assignments(args.arm, "arm")
    if not inputs:
        raise ValueError("need at least one arm")
    info = arm_info(inputs.keys(), assignments(args.arm_info, "arm-info"))
    inputs = {"baseline": args.src, **inputs}
    expected = raw_size(args)
    files = inputs.copy()
    if args.clean_reference is not None:
        files["clean-reference"] = args.clean_reference
    for name, path in files.items():
        if not Path(path).is_file():
            raise ValueError(f"{name}: missing file {path}")
        size = Path(path).stat().st_size
        if size != expected:
            raise ValueError(f"{name}: {path} file size {size}, expected {expected}")
    for tool in (args.ffmpeg, args.vmaf):
        if not shutil.which(tool):
            raise ValueError(f"missing executable {tool}")
    return inputs, info


def measure(args, name, src, cq):
    """Use the untuned encoder path and score every arm against one reference."""
    mkv = bench.encode(args, src, cq, f"deband-{name}")
    decoded = bench.decode(args, mkv)
    size, expected = Path(decoded).stat().st_size, raw_size(args)
    if size != expected:
        raise ValueError(
            f"{name} CQ {cq}: decoded clip has {size} bytes, expected {expected}"
        )
    try:
        scores = bench.score(args, args.clean_reference or args.src, decoded)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(
            f"{name} CQ {cq}: invalid ssimulacra2/vmaf/cambi metrics: {exc}"
        ) from exc
    point = {"cq": cq, "bitrate_kbps": bench.bitrate_kbps(args, mkv)}
    for index, key in enumerate(METRICS):
        value = scores[index] if index < len(scores) else None
        if not shape.type_ok(value, "number") or not math.isfinite(value):
            raise ValueError(f"{name} CQ {cq}: missing or nonfinite {key}")
        point[key] = value
    return point


def check_curve(name, points, cqs):
    """Enforce a shared CQ ladder and strictly increasing positive rates."""
    if len(points) != len(cqs) or {p["cq"] for p in points} != cqs:
        raise ValueError(f"{name}: duplicate or mismatched CQ ladder")
    rates = [p["bitrate_kbps"] for p in points]
    if any(rate <= 0 or not math.isfinite(rate) for rate in rates):
        raise ValueError(f"{name}: expected positive finite bitrate")
    if len(set(rates)) != len(rates):
        raise ValueError(f"{name}: equal bitrates")
    if rates != sorted(rates):
        raise ValueError(f"{name}: unsorted bitrates")
    if any(not math.isfinite(p[key]) for p in points for key in METRICS):
        raise ValueError(f"{name}: nonfinite metric")


def common_range(arms):
    """Intersect the domains of all curves including the unfiltered baseline."""
    if "baseline" not in arms or len(arms) < 2:
        raise ValueError("need baseline and at least one arm")
    cqs = {p["cq"] for p in arms["baseline"]["points"]}
    for name, arm in arms.items():
        check_curve(name, arm["points"], cqs)
    low = max(arm["points"][0]["bitrate_kbps"] for arm in arms.values())
    high = min(arm["points"][-1]["bitrate_kbps"] for arm in arms.values())
    if low >= high:
        raise ValueError("no common range of bitrates")
    return low, high


def interpolate(points, rate):
    """Interpolate all three scores in the same log-bitrate interval."""
    i = bisect_left(points, rate, lo=1, key=lambda p: p["bitrate_kbps"])
    left, right = points[i - 1], points[i]
    start = math.log10(left["bitrate_kbps"])
    end = math.log10(right["bitrate_kbps"])
    fraction = (math.log10(rate) - start) / (end - start)
    return {key: left[key] + fraction * (right[key] - left[key]) for key in METRICS}


def flags(means):
    """SSIMULACRA2 rewards higher values, while CAMBI rewards lower ones."""
    result = []
    if means["cambi"] > 0:
        result.append("cambi-worse")
    if means["ssimulacra2"] < 0:
        result.append("ss2-worse")
    return result


def ss2_curve(points):
    """Project a measured ladder onto the BD-rate helper's quality axis."""
    return [
        {"bitrate_kbps": p["bitrate_kbps"], "score": p["ssimulacra2"]} for p in points
    ]


def comparison(points, baseline, rates):
    """Retain every comparison even if BD-rate has no usable quality interval."""
    targets = []
    for rate in rates:
        reference = interpolate(baseline, rate)
        values = interpolate(points, rate)
        delta = {key: values[key] - reference[key] for key in METRICS}
        targets.append({"values": values, "delta": delta})
    means = {
        key: math.fsum(t["delta"][key] for t in targets) / len(targets)
        for key in METRICS
    }
    result = {"targets": targets, "mean_delta": means, "flags": flags(means)}
    bd = bd_rate(ss2_curve(baseline), ss2_curve(points))
    if "error" in bd:
        result["bd_rate_error"] = bd["error"]
    else:
        result["bd_rate_pct"] = bd["bd_rate_pct"]
    return result


def iso_bitrate(arms, bounds):
    """Sample the quarter, half and three-quarter points in shared log space."""
    low, high = map(math.log10, bounds)
    rates = [10 ** (low + (high - low) * part / 4) for part in (1, 2, 3)]
    baseline = arms["baseline"]["points"]
    results = {
        name: comparison(arm["points"], baseline, rates)
        for name, arm in arms.items()
        if name != "baseline"
    }
    return {"targets_kbps": rates, "arms": results}


def matching_value(value, wanted):
    """Compare labels exactly and numerical results within an absolute tolerance."""
    if isinstance(wanted, str):
        return value == wanted
    return math.isfinite(value) and math.isclose(value, wanted, abs_tol=1e-6, rel_tol=0)


def check_derived(actual, expected):
    """Compare the closed, schema-checked result with its recomputed counterpart."""
    pending = [("iso_bitrate", actual, expected)]
    for _ in range(shape.MAX_NODES):
        if not pending:
            return
        path, value, wanted = pending.pop()
        if isinstance(wanted, dict):
            if value.keys() != wanted.keys():
                raise ValueError(
                    f"{path}: mismatched fields {value.keys() ^ wanted.keys()}"
                )
            pending.extend(
                (f"{path}.{key}", value[key], item) for key, item in wanted.items()
            )
        elif isinstance(wanted, list):
            if len(value) != len(wanted):
                raise ValueError(f"{path}: expected {len(wanted)} entries")
            pending.extend(
                (f"{path}[{i}]", value[i], item) for i, item in enumerate(wanted)
            )
        elif not matching_value(value, wanted):
            raise ValueError(f"{path}: expected {wanted!r}, got {value!r}")
    raise ValueError("iso_bitrate exceeds schema node limit")


def validate_record(record):
    """Check record structure and recompute comparisons from the measurements."""
    if errors := shape.validate_schema(record, SCHEMA):
        raise ValueError(errors[0])
    if not math.isfinite(record["fps"]) or record["fps"] <= 0:
        raise ValueError("fps must be finite and positive")
    iso = record["iso_bitrate"]
    low, high = common_range(record["arms"])
    if any(not low < rate < high for rate in iso["targets_kbps"]):
        raise ValueError("targets_kbps outside common range")
    for name, result in iso["arms"].items():
        if result["flags"] != flags(result["mean_delta"]):
            raise ValueError(f"{name}: flags inconsistent with mean_delta")
    check_derived(iso, iso_bitrate(record["arms"], (low, high)))


def summary_row(name, info, result):
    """Format one arm, including any regression flags or BD-rate diagnostic."""
    details = " / ".join(
        make_record._md_text(info[key])
        for key in ("tool", "version", "settings", "device")
    )
    if result is None:
        return f"| {name} | {details} | — | — | — | — | — |"
    means = " | ".join(f"{result['mean_delta'][key]:+.6f}" for key in METRICS)
    if "bd_rate_error" in result:
        bd = make_record._md_text(result["bd_rate_error"])
    else:
        bd = f"{result['bd_rate_pct']:+.3f}%"
    warnings = ", ".join(result["flags"]) or "—"
    return f"| {name} | {details} | {means} | {bd} | {warnings} |"


def report(record):
    """Render a summary and the measured points as Markdown tables."""
    iso = record["iso_bitrate"]
    rates = ", ".join(f"{rate:.3f}" for rate in iso["targets_kbps"])
    lines = [
        f"# Deband comparison for {make_record._md_text(record['clip'])}",
        "",
        f"Mean changes from baseline at {rates} kbps. Reference is {record['reference']}.",
        "",
        "| Arm | Tool / version / settings / device | Δ SSIMULACRA2 | Δ VMAF | Δ CAMBI | SSIMULACRA2 BD-rate | Flags |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for name, arm in record["arms"].items():
        lines.append(summary_row(name, arm["info"], iso["arms"].get(name)))
    lines.extend(
        [
            "",
            "## Encoded points",
            "",
            "| Arm | CQ | kbps | SSIMULACRA2 | VMAF | CAMBI |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for name, arm in record["arms"].items():
        for point in arm["points"]:
            metrics = " | ".join(f"{point[key]:.6f}" for key in METRICS)
            lines.append(
                f"| {name} | {point['cq']} | {point['bitrate_kbps']:.3f} | {metrics} |"
            )
    return "\n".join(lines) + "\n"


def ladder(args, name, src):
    """Keep only one decoded clip on disk and isolate scores from prior runs."""
    points = []
    for cq in args.cq:
        with tempfile.TemporaryDirectory(dir=args.out) as work:
            run = argparse.Namespace(**(vars(args) | {"out": work}))
            points.append(measure(run, name, src, cq))
    return sorted(points, key=lambda p: p["bitrate_kbps"])


def compare(args):
    """Validate the comparison before publishing either output file."""
    inputs, info = prepare(args)
    fields = ("clip", "encoder", "preset", "frames", "fps", "width", "height", "pixfmt")
    record = {key: getattr(args, key) for key in fields}
    record.update(
        schema_version=1,
        reference="clean" if args.clean_reference else "encoder-input",
        encoder_device=make_record.resolve_device_name(args.device_name),
    )
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for filename in OUTPUTS:
        (out / filename).unlink(missing_ok=True)
    record["arms"] = {
        name: {"info": info[name], "points": ladder(args, name, src)}
        for name, src in inputs.items()
    }
    record["iso_bitrate"] = iso_bitrate(record["arms"], common_range(record["arms"]))
    validate_record(record)
    data = json.dumps(record, indent=2, allow_nan=False)
    with tempfile.TemporaryDirectory(dir=out) as work:
        (Path(work) / RECORD).write_text(data + "\n", encoding="utf-8")
        (Path(work) / REPORT).write_text(report(record), encoding="utf-8")
        for filename in OUTPUTS:
            (Path(work) / filename).replace(out / filename)


def main(argv):
    """Dispatch a comparison or validate its saved result."""
    mode, rest = parse_mode(argv)
    if mode.self_test:
        return self_test()
    try:
        if mode.check_record is not None:
            validate_record(read_json(mode.check_record))
        else:
            compare(parse_args(rest))
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        ArithmeticError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"deband-compare: {exc}", file=sys.stderr)
        if stderr := getattr(exc, "stderr", None):
            print(str(stderr).strip()[-500:], file=sys.stderr)
        return 1
    return 0


class ComparisonTests(unittest.TestCase):
    """Exercise the CLI and real command builder with in-memory score fixtures."""

    def setUp(self):
        """Use one 2x2 frame, independent input paths and staggered rate ladders."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.record = self.root / RECORD
        self.info = self.root / "info.json"
        self.metadata = dict(tool="tool", version="1", settings="a|b\nc", device="cpu")
        self.info.write_text(json.dumps(self.metadata), encoding="utf-8")
        self.args = ["--ffmpeg", sys.executable, "--vmaf", sys.executable]
        self.args.extend(
            ["--width", "2", "--height", "2", "--frames", "1", "--fps", "25"]
        )
        self.args.extend(["--pixfmt", "yuv420p", "--bitdepth", "8"])
        self.args.extend(["--encoder", "hevc_nvenc", "--preset", "p5"])
        self.args.extend(["--clip", "fixture", "--device-name", "fixture GPU"])
        self.args.extend(["--out", str(self.root), "--cq", "1", "2", "3", "4"])
        self.rates = {
            name: [160, 40, 20, 5] for name in ("baseline", "libplacebo", "neo_f3kdb")
        }
        self.rates["pelorus"] = [320, 80, 40, 10]
        for name in self.rates:
            path = self.root / f"{name}.yuv"
            path.write_bytes(bytes(6))
            if name == "baseline":
                self.args.extend(["--src", str(path)])
            else:
                self.args.extend(
                    ["--arm", f"{name}={path}", "--arm-info", f"{name}={self.info}"]
                )
        self.commands = []
        self.scores = {}
        self.short_arm = None
        self.real_score = bench.score
        for name, fake in (("run", self.fake_run), ("score", self.fake_score)):
            patcher = patch.object(bench, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_run(self, cmd, *, timeout):
        """Create a sized container, or a decoded clip of the full or a short length."""
        if "-cq" in cmd:
            self.commands.append(cmd)
            name = Path(cmd[cmd.index("-i") + 1]).stem
            cq = int(cmd[cmd.index("-cq") + 1])
            rate = self.rates[name][cq - 1]
            Path(cmd[-1]).write_bytes(bytes(rate * 5))
            self.scores[cmd[-1].replace(".mkv", ".dec.yuv")] = (name, rate)
        else:
            size = 12 if cmd[cmd.index("-pix_fmt") + 1].endswith("10le") else 6
            short = self.scores[cmd[-1]][0] == self.short_arm
            Path(cmd[-1]).write_bytes(bytes(size - short))

    def fake_score(self, args, ref, dec):
        """Score straight lines in log rate with known arm offsets."""
        self.assertTrue(args.cambi)
        self.assertEqual(ref, args.clean_reference or args.src)
        name, rate = self.scores[dec]
        step = math.log2(rate / 10)
        offset = {"pelorus": 2, "libplacebo": -1}.get(name, 0)
        return 50 + 4 * step + offset, 70 + 2 * step + offset, 10 - step - offset

    def compare(self):
        """Require a successful round trip through the public validator."""
        self.assertEqual(main(self.args), 0)
        self.assertEqual(main(["--check-record", str(self.record)]), 0)
        return json.loads(self.record.read_text(encoding="utf-8"))

    def refused(self, message, *, check=False):
        """Check status, diagnostic and absence of an invalid output."""
        stderr = io.StringIO()
        argv = ["--check-record", str(self.record)] if check else self.args
        with contextlib.redirect_stderr(stderr):
            status = main(argv)
        self.assertEqual(status, 1, stderr.getvalue())
        self.assertIn(message, stderr.getvalue())
        if not check:
            for filename in OUTPUTS:
                self.assertFalse((self.root / filename).exists(), filename)

    def test_three_arms(self):
        """Hand-computed values span different brackets on each curve."""
        record = self.compare()
        self.assertEqual(record["reference"], "encoder-input")
        iso = record["iso_bitrate"]
        self.assertEqual(set(iso["arms"]), set(self.rates) - {"baseline"})
        arm = iso["arms"]["pelorus"]
        for index, rate in enumerate((20, 40, 80)):
            self.assertAlmostEqual(iso["targets_kbps"][index], rate)
            target = arm["targets"][index]
            expected = (56 + index * 4, 74 + index * 2, 7 - index)
            for key, value, delta in zip(METRICS, expected, (2, 2, -2), strict=True):
                self.assertAlmostEqual(target["values"][key], value)
                self.assertAlmostEqual(target["delta"][key], delta)
                self.assertAlmostEqual(arm["mean_delta"][key], delta)
        # A gain of two points at four points per doubling divides rate by sqrt(2).
        self.assertAlmostEqual(arm["bd_rate_pct"], 100 * (2**-0.5 - 1), places=6)

    def test_worse_arm_and_escaping(self):
        """Keep regressions and escape settings inside the summary table."""
        arm = self.compare()["iso_bitrate"]["arms"]["libplacebo"]
        self.assertEqual(arm["flags"], ["cambi-worse", "ss2-worse"])
        report = (self.root / REPORT).read_text(encoding="utf-8")
        self.assertIn(r"a\|b c", report)
        self.assertRegex(report, r"libplacebo.*cambi-worse.*ss2-worse")

    def test_identical(self):
        """Equal curves have no flags or deltas."""
        arm = self.compare()["iso_bitrate"]["arms"]["neo_f3kdb"]
        self.assertEqual(arm["flags"], [])
        self.assertEqual(arm["mean_delta"], dict.fromkeys(METRICS, 0))

    def test_one_arm_tolerance(self):
        """One debander suffices, and rounding within 1e-6 is allowed."""
        del self.args[-8:]
        record = self.compare()
        self.assertEqual(set(record["arms"]), {"baseline", "libplacebo"})
        result = record["iso_bitrate"]["arms"]["libplacebo"]
        delta = result["targets"][0]["delta"]
        delta["vmaf"] += 0.0000005
        self.record.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(main(["--check-record", str(self.record)]), 0)
        delta["vmaf"] += 0.000001
        self.record.write_text(json.dumps(record), encoding="utf-8")
        self.refused("delta", check=True)

    def test_plain_commands(self):
        """Only input and output paths can vary across arms at one CQ."""
        self.compare()
        self.assertEqual(len(self.commands), 16)
        templates = {}
        for cmd in self.commands:
            self.assertNotIn("-vf", cmd)
            self.assertNotIn("-init_hw_device", cmd)
            cq = cmd[cmd.index("-cq") + 1]
            template = cmd[:-1]
            src = template.pop(cmd.index("-i") + 1)
            self.assertEqual(Path(cmd[-1]).name, f"deband-{Path(src).stem}_cq{cq}.mkv")
            self.assertEqual(template, templates.setdefault(cq, template))

    def test_clean_reference_10_bit(self):
        """Accept exactly sized 10-bit input and a separate scoring reference."""
        for path in self.root.glob("*.yuv"):
            path.write_bytes(bytes(12))
        clean = self.root / "clean.yuv"
        clean.write_bytes(bytes(12))
        self.args.extend(
            [
                "--clean-reference",
                str(clean),
                "--bitdepth",
                "10",
                "--pixfmt",
                "yuv420p10le",
            ]
        )
        self.assertEqual(self.compare()["reference"], "clean")

    def test_three_cq(self):
        """A third distinct CQ cannot complete the ladder."""
        self.args.extend(["--cq", "1", "2", "3"])
        self.refused("4 distinct CQ")
        self.assertFalse(self.commands)

    def test_wrong_size(self):
        """Check even the final arm before encoding the baseline."""
        (self.root / "pelorus.yuv").write_bytes(bytes(5))
        self.refused("file size")
        self.assertFalse(self.commands)

    def test_unknown_arm(self):
        """Reject unknown names before resolving their paths."""
        self.args.extend(["--arm", "other=x"])
        self.refused("unknown arm")
        self.assertFalse(self.commands)

    def test_reserved_arm(self):
        """Only the source may supply the baseline."""
        self.args.extend(["--arm", "baseline=x"])
        self.refused("reserved")
        self.assertFalse(self.commands)

    def test_bad_arguments(self):
        """Reject invalid inputs before any encode."""
        for extra, message in [
            (["--cq", "1", "2", "3", "3"], "4 distinct CQ"),
            (["--arm", "pelorus=x"], "duplicate"),
            (["--arm-info", "pelorus=x"], "duplicate"),
            (["--pixfmt", "gray"], "pixfmt"),
            (["--bitdepth", "10"], "bitdepth"),
            (["--clean-reference", str(self.root / "missing")], "missing"),
            (["--src", str(self.info)], "file size"),
            (["--fps", "0"], "fps"),
            (["--vmaf", str(self.root / "absent")], "missing executable"),
        ]:
            with self.subTest(extra=extra):
                original = self.args
                self.args = original + extra
                self.refused(message)
                self.args = original
        self.assertFalse(self.commands)

    def test_mode_arguments(self):
        """Refuse a mode switch mixed with another mode or a comparison."""
        for argv in (
            ["--self-test", "--check-record", "x"],
            ["--check-record"],
            ["--check-record", "x", "--cq", "1"],
            ["--self-test", *self.args],
        ):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    main(argv)
                self.assertEqual(caught.exception.code, 2)
        self.assertFalse(self.commands)

    def test_missing_info(self):
        """Require each input to have its own description."""
        del self.args[-2:]
        self.refused("missing info")
        self.assertFalse(self.commands)

    def test_extra_info(self):
        """Reject a description without an arm."""
        del self.args[-4:-2]
        self.refused("extra info")

    def test_no_arms(self):
        """The implicit baseline alone cannot form a comparison."""
        del self.args[self.args.index("--arm") :]
        self.refused("at least one arm")

    def test_invalid_info(self):
        """Check the closed metadata shape before encoding."""
        for changes in ({"version": " "}, {"device": 1}, {"extra": "x"}):
            self.info.write_text(json.dumps(self.metadata | changes), encoding="utf-8")
            self.refused("info")
        self.info.write_text('{"device": "a", "device": "b"}', encoding="utf-8")
        self.refused("duplicate JSON key")
        self.assertFalse(self.commands)

    def test_missing_metrics(self):
        """Missing and nonfinite scores must name the failing metric."""
        for scores, message in [
            ((math.nan, 2, 3), "ssimulacra2"),
            ((1, math.inf, 3), "vmaf"),
            ((1, 2), "cambi"),
        ]:
            with patch.object(bench, "score", return_value=scores):
                self.refused(message)

    def test_short_decode(self):
        """A decode that lost data must not be scored on the frames that remain."""
        self.short_arm = "neo_f3kdb"
        self.refused("neo_f3kdb CQ 1: decoded clip has 5 bytes, expected 6")

    def test_scorer_failure(self):
        """A nonzero exit of the scorer stops the run and shows its message."""
        failed = subprocess.CompletedProcess(["vmaf"], 3, "", "bad feature")
        with (
            patch.object(bench, "score", self.real_score),
            patch.object(bench.subprocess, "run", return_value=failed),
        ):
            self.refused("exited 3: bad feature")

    def test_encoder_failure(self):
        """The ffmpeg message reaches the user, not only its exit code."""
        failed = subprocess.CalledProcessError(1, ["ffmpeg"], stderr="No capable GPU")
        with patch.object(bench, "run", side_effect=failed):
            self.refused("No capable GPU")

    def test_failed_rerun(self):
        """A failed encode must leave neither output from a previous run."""
        self.compare()
        self.assertTrue((self.root / REPORT).is_file())
        failed = subprocess.CalledProcessError(1, ["ffmpeg"], stderr="encode failed")
        with patch.object(bench, "run", side_effect=failed):
            self.refused("encode failed")

    def test_stale_score_after_timeout(self):
        """A timeout before the scorer writes JSON must not reuse old scores."""
        args = parse_args(self.args)
        decoded = self.root / "x.dec.yuv"
        decoded.write_bytes(bytes(6))
        old = self.root / "x.vmaf.json"
        metrics = {key: {"mean": 1} for key in METRICS}
        old.write_text(json.dumps({"pooled_metrics": metrics}), encoding="utf-8")
        timeout = subprocess.TimeoutExpired([args.vmaf], args.vmaf_timeout)
        with patch.object(bench.subprocess, "run", side_effect=timeout):
            with self.assertRaises(FileNotFoundError) as caught:
                self.real_score(args, args.src, str(decoded))
        self.assertEqual(caught.exception.filename, str(old))

    def test_disjoint(self):
        """Disallow extrapolation even for one outlying arm."""
        self.rates["pelorus"] = [400, 300, 240, 180]
        self.refused("no common range")

    def test_equal_bitrates(self):
        """Coincident rate points cannot define an interpolation interval."""
        self.rates["pelorus"][0] = 80
        self.refused("equal bitrates")

    def test_bd_error(self):
        """Preserve the BD diagnostic even when quality ranges are disjoint."""
        original = self.fake_score

        def separated(args, ref, dec):
            """Move only Pelorus above the entire baseline score range."""
            ss, vmaf, cambi = original(args, ref, dec)
            return ss + (100 if "deband-pelorus_" in dec else 0), vmaf, cambi

        with patch.object(bench, "score", separated):
            arm = self.compare()["iso_bitrate"]["arms"]["pelorus"]
        self.assertIn("no overlap", arm["bd_rate_error"])
        self.assertNotIn("bd_rate_pct", arm)

    def test_tampering(self):
        """Reject edits to the measurements, derived results and closed shape."""
        record = self.compare()
        iso = record["iso_bitrate"]
        arm = iso["arms"]["libplacebo"]
        points = record["arms"]["pelorus"]["points"]
        for obj, key, value, error in [
            (arm["targets"][0]["delta"], "vmaf", 42, "delta"),
            (arm, "flags", [], "flags"),
            (arm, "extra", 1, "unexpected property"),
            (arm, "bd_rate_pct", 11, "bd_rate_pct"),
            (arm["mean_delta"], "cambi", 99, "mean_delta"),
            (arm, "targets", arm["targets"] * 2, "targets"),
            (iso["targets_kbps"], 0, 1, "targets_kbps"),
            (iso["targets_kbps"], 0, 10, "outside common range"),
            (iso["targets_kbps"], 1, 41, "targets_kbps"),
            (iso["targets_kbps"], 2, 160, "outside common range"),
            (points[0], "cq", 99, "CQ"),
            (points[0], "bitrate_kbps", 0, "bitrate"),
            (points[0], "bitrate_kbps", 60, "unsorted"),
            (record, "fps", 0, "fps"),
            (record, "arms", {"pelorus": record["arms"]["pelorus"]}, "baseline"),
            (iso, "arms", {}, "arms"),
        ]:
            with self.subTest(key=key):
                previous = obj[key] if isinstance(obj, list) else obj.get(key)
                obj[key] = value
                self.record.write_text(json.dumps(record), encoding="utf-8")
                if previous is None:
                    del obj[key]
                else:
                    obj[key] = previous
                self.refused(error, check=True)


def self_test():
    """Report each case and fail the command on any test failure."""
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ComparisonTests)
    result = unittest.TextTestRunner(stream=sys.stdout, verbosity=2).run(suite)
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
