# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Test the mc gain runner with canned samples and a GPU-free FFmpeg stub.

Run directly to check the timing chains, or via the runner for the full self-test.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stdout, redirect_stderr
import importlib
import io
from functools import partial
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

STUB_FFMPEG = Path(__file__).resolve().with_name("mc-gain-stub-ffmpeg.py")


def stub_copy(folder: Path, name: str, extra: str = "") -> Path:
    """Copy the stub under a role-selecting name, optionally with its own content."""
    path = folder / name
    path.write_bytes(STUB_FFMPEG.read_bytes() + extra.encode())
    return path


def tree_stub(folder: Path) -> Path:
    """Return a stub that plays the tree build and differs from the shipped one."""
    return stub_copy(folder, "tree-ffmpeg.py", "# tree build\n")


def run_case(
    name: str, call: Callable, expected: int, fragment: str, allow_skip: bool = False
) -> bool:
    """Check status and fragment, allowing a named skip only with allow_skip permission."""
    try:
        value = call()
        rc, message = value if isinstance(value, tuple) else (0, str(value))
    except (ValueError, OSError, AssertionError, ArithmeticError) as exc:
        rc, message = 1, str(exc)
    skip = rc == 0 and message.startswith("SKIP: ")
    ok = rc == expected and (allow_skip if skip else fragment in message)
    if ok and skip:
        print(f"skip {name}: {message}")
        return True
    print(
        f"ok {name}"
        if ok
        else f"FAIL {name}: rc={rc}, {message!r}; expected {expected}, {fragment!r}"
    )
    return ok


def expect(condition: bool, message: str) -> tuple[int, str]:
    """Turn a precise self-test assertion into a named case result."""
    if not condition:
        raise AssertionError(message)
    return 0, message


def paired(sub: list[float], tree: list[float] | None = None) -> dict:
    """Build round samples; the tree side defaults to one second per round."""
    return {"sub": sub, "tree": tree if tree else [1.0] * len(sub)}


def canned_cases(runner: ModuleType, record: dict) -> list[tuple]:
    """Cover statistics, ratio orientation and the midpoint limit."""
    entry = dict(record["devices"][0], ratio=0.5)
    decisions = (
        ("pass", 0.5, 0, "PASS"),
        ("fail", 1.0, 1, "block_sad lost more than half"),
        ("boundary", 0.75, 0, "PASS"),
        ("boundary-epsilon", 0.75 + 1e-9, 1, "FAIL"),
        ("stale-range-pass", 0.01, 0, "PASS"),
    )
    cases = [
        (n, partial(runner.judge, paired([r] * 5), entry), rc, msg)
        for n, r, rc, msg in decisions
    ]
    values = (3, 1.4826, 1.2533 * 1.4826 / math.sqrt(5))
    ok = runner.stats([1, 2, 3, 4, 100]) == values
    cases.append(("stats-outlier", partial(expect, ok, "stats"), 0, "stats"))
    overall = (
        ("overall-fail-pass", [(1, "FAIL"), (0, "PASS")], 1, "FAIL"),
        ("overall-pass", [(78, "unguarded"), (0, "PASS")], 0, "PASS"),
        ("overall-unguarded", [(78, "no guarded device")], 77, "no guarded device"),
    )
    cases += [
        (n, partial(runner.summarize, data), rc, msg) for n, data, rc, msg in overall
    ]
    call = partial(runner.judge, paired([1.0] * 5, [2.0] * 5), entry)
    cases.append(("ratio-orientation", call, 0, "R=0.5,"))
    return cases


def invalid_mutations() -> tuple[tuple[str, Callable, str], ...]:
    """Describe independent invalid records and their required diagnostics."""
    bounds, keys = "invalid workload bounds", "missing or extra key"
    stale = "measured with another workload; re-record with --make-record"
    d = lambda b: b["devices"][0]
    w = lambda b: b["workload"]
    duplicate_ids = lambda b: b["devices"].extend(
        dict(d(b), device_id=i) for i in ("0x13c0", "0x13C0")
    )
    ratio_error = "ratio must lie between 0 and 1"
    ratio = lambda value: lambda b: d(b).update(ratio=value)
    issue_error = "unguarded reason must name #N"
    date_error = "invalid runs or measured date"
    return (
        ("missing-key", lambda b: b.pop("workload"), keys),
        ("extra-key", lambda b: b.update(extra=True), keys),
        ("bad-ratio", ratio(1.0), ratio_error),
        ("bad-ratio-zero", ratio(0.0), ratio_error),
        ("bad-ratio-negative", ratio(-0.5), ratio_error),
        ("bad-ratio-nan", ratio(math.nan), ratio_error),
        ("bad-ratio-inf", ratio(math.inf), ratio_error),
        (
            "old-schema",
            lambda b: b.update(schema_version=1),
            "schema_version must be 2",
        ),
        ("bad-id", lambda b: d(b).update(device_id="2684"), "bad device_id"),
        ("runs-four", lambda b: d(b).update(runs=4), "invalid runs"),
        ("bsize-seven", lambda b: w(b).update(reduction_bsize=7), bounds),
        ("bsize-16", lambda b: w(b).update(reduction_bsize=16), bounds),
        ("rate-zero", lambda b: w(b).update(rate=0), bounds),
        ("frames-zero", lambda b: w(b).update(frames=0), bounds),
        ("wrong-workload", lambda b: d(b).update(workload_sha256="0" * 16), stale),
        ("changed-workload", lambda b: w(b).update(frames=w(b)["frames"] + 1), stale),
        ("missing-workload-hash", lambda b: d(b).pop("workload_sha256", None), keys),
        ("bool-int", lambda b: d(b).update(runs=True), "wrong field type"),
        ("int-float", lambda b: d(b).update(ratio=1), "wrong field type"),
        ("no-issue", lambda b: b["unguarded"][0].update(reason="slower"), issue_error),
        ("duplicate", lambda b: b["devices"].append(d(b)), "duplicate device"),
        ("duplicate-id-case", duplicate_ids, "duplicate device"),
        ("bsize-32", lambda b: w(b).update(reduction_bsize=32), bounds),
        ("date-nonpadded", lambda b: d(b).update(measured="2026-1-12"), date_error),
        ("date-basic", lambda b: d(b).update(measured="20260112"), date_error),
    )


def invalid_cases(runner: ModuleType, record: dict, folder: Path) -> list[tuple]:
    """Exercise invalid records and the accepted lower run-count boundary."""
    cases = []
    for name, mutate, fragment in invalid_mutations():
        bad = json.loads(json.dumps(record))
        mutate(bad)
        path = folder / (name + ".json")
        path.write_text(json.dumps(bad), encoding="utf-8")
        if fragment.startswith("measured with another workload"):
            device = bad["devices"][0]
            fragment = f"device {device['name']} {device['device_id']} {fragment}"
        call = partial(runner.load_record, path)
        cases.append((name, call, 1, f"record invalid: {path}: {fragment}"))
    good = json.loads(json.dumps(record))
    good["devices"][0]["runs"] = 5
    path = folder / "runs-five.json"
    path.write_text(json.dumps(good), encoding="utf-8")
    cases.append(("runs-five", partial(runner.load_record, path), 0, ""))
    return cases


def cli_cases(runner: ModuleType) -> list[tuple]:
    """Check CLI argument refusals before the missing-binary skip."""
    path = Path(runner.__file__)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("FFMPEG_BIN", None)
    invalid = "--runs must be in 5..50"
    skipped = "SKIP: FFMPEG_BIN unset or not found"
    cases = []
    for name, argv, expected, fragment in (
        ("cli-runs-4", ["--runs", "4"], 2, invalid),
        ("cli-runs-51", ["--runs", "51"], 2, invalid),
        ("cli-runs-5", ["--runs", "5"], 77, skipped),
        ("cli-runs-50", ["--runs", "50"], 77, skipped),
        ("cli-record-no-tree", ["--make-record"], 2, "requires --tree-ffmpeg"),
        ("cli-tree-no-record", ["--tree-ffmpeg", "x"], 2, "requires --make-record"),
    ):
        result = runner.run_ffmpeg(
            [sys.executable, "-I", str(path), *argv],
            10,
            env=env,
            merge_stderr=False,
        )
        message = result.stderr if expected == 2 else result.stdout
        detail = f"rc={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}"
        ok = result.returncode == expected and fragment in message
        call = partial(expect, ok, detail)
        cases.append((name, call, 0, fragment))
    return cases


def stub_fixture(
    runner: ModuleType,
    folder: Path,
    names: list[dict],
    r: float,
    mismatch: str = "",
    probe: dict[str, object] | None = None,
) -> tuple[Path, dict[str, str]]:
    """Write a stub scenario and retain the inherited Git isolation barrier."""
    scenario = folder / "scenario.json"
    times = {"sub": [r], "tree": [1.0]}
    data = dict(devices=names, times=times, mismatch=mismatch)
    data.update(probe or {})
    scenario.write_text(json.dumps(data), encoding="utf-8")
    log = scenario.with_suffix(".log")
    log.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["MC_GAIN_STUB"] = str(scenario)
    scenario.with_suffix(".calls").write_text("", encoding="utf-8")
    return scenario, env


def stub_case(
    runner: ModuleType,
    folder: Path,
    record: dict,
    names: list[dict],
    r: float,
    mismatch: str = "",
) -> tuple[int, str]:
    """Run the complete check with the Python stubs and verify probe stopping."""
    scenario, env = stub_fixture(runner, folder, names, r, mismatch)
    log = scenario.with_suffix(".log")
    with patch.object(runner, "driver_map", return_value={}):
        result = runner.check(STUB_FFMPEG, tree_stub(folder), record, 5, env)
    assert log.read_text().splitlines() == [str(i) for i in range(len(names) + 1)], (
        "enumeration continued past index error"
    )
    return result


def id_case(
    runner: ModuleType, folder: Path, record: dict, uppercase_record: bool
) -> tuple[int, str]:
    """Match opposite-case record and printed PCI identifiers through measurement."""
    lower, upper = "0x13c0", "0x13C0"
    entry = dict(record["devices"][0], device_id=upper if uppercase_record else lower)
    printed = [dict(entry, device_id=lower if uppercase_record else upper)]
    ratio = float(entry["ratio"])
    return stub_case(runner, folder, dict(record, devices=[entry]), printed, ratio)


def shader_case(runner: ModuleType, folder: Path) -> tuple[int, str]:
    """Prove only block_sad changes and the generated output is the barrier tree."""
    source = runner.ROOT / "ffmpeg-patches/files/vulkan/pelorus_mc.comp.glsl"
    target = folder / "tree.glsl"
    runner.tree_shader(source, target)
    original, output = source.read_bytes().decode(), target.read_bytes().decode()
    before, _, offset = runner.extract_block_sad(runner.strip_comments(original))
    after = runner.extract_block_sad(runner.strip_comments(output))[0]
    start = original.index("    /* Two-level reduction:")
    end = offset + len(before)
    replacement_end = start + len(runner.TREE)
    return expect(
        "subgroupAdd" not in output[start:replacement_end]
        and "Two-level reduction" not in output
        and "stride >>= 1u" in after
        and bool(runner.validate_shader_source(output))
        and original[:start] == output[:start]
        and original[end:] == output[replacement_end:],
        "tree and unchanged exterior",
    )


def parsing_cases(runner: ModuleType, entry: dict) -> list[tuple]:
    """Cover every FFmpeg device type and benchmark parsing failures."""
    device = runner.Device(0, entry["name"], entry["device_id"])
    line = f"Device 0 selected: {device.name} (discrete) ({device.device_id})"
    kinds = ("integrated", "discrete", "virtual", "software", "unknown")
    checks = [
        (f"device-{k}", runner.parse_device(line.replace("discrete", k)) == device)
        for k in kinds
    ]
    cases = [(n, partial(expect, ok, n), 0, n) for n, ok in checks]
    good = runner.RunResult(0, line + "\nbench: utime=1s stime=2s rtime=3.5s", "")
    missing = runner.RunResult(0, line, "")
    cases.append(
        ("bench-ok", partial(runner.bench_time, good, "sub", device), 0, "3.5")
    )
    call = partial(runner.bench_time, missing, "sub", device)
    cases.append(("bench-missing", call, 1, "sub: missing bench line"))
    failed = good._replace(returncode=1)
    call = partial(runner.bench_time, failed, "sub", device)
    cases.append(("bench-failed-valid", call, 1, "sub: run failed with exit code 1"))
    timed_out = runner.RunResult(124, "timed out after 120 s", "")
    call = partial(runner.bench_time, timed_out, "sub", device)
    cases.append(("bench-timeout", call, 1, "sub: run failed with exit code 124"))
    zero = runner.RunResult(0, line + "\nbench: utime=0s stime=0s rtime=0.000s", "")
    call = partial(runner.bench_time, zero, "tree", device)
    cases.append(("non-positive", call, 1, "tree: invalid bench time"))
    return cases


def ratio_case(runner: ModuleType, unity: bool = False) -> tuple[int, str]:
    """Pin the median of per-round ratios, here unlike the ratio of medians."""
    tree = [2.0, 4.0, 8.0, 16.0, 32.0]
    factors = [1.0, 1.0, 1.0, 1.0, 1.0] if unity else [3.0, 0.25, 0.75, 0.5, 0.5]
    samples = paired([t * f for t, f in zip(tree, factors)], tree)
    median, se = runner.paired_ratio(samples)
    expected = 0.0 if unity else 1.2533 * 1.4826 * 0.25 / math.sqrt(5)
    return expect(
        median == (1 if unity else 0.5) and math.isclose(se, expected, rel_tol=1e-12),
        "ratio-error-exact",
    )


def measurement_case(
    runner: ModuleType, record: dict, folder: Path, mode: str
) -> tuple[int, str]:
    """Pin sample and call counts, the alternating order, and every timed chain."""
    entry = record["devices"][0]
    scenario, env = stub_fixture(runner, folder, [entry], 0.5)
    device = runner.Device(0, entry["name"], entry["device_id"])
    arms = runner.measurement_arms(STUB_FFMPEG, tree_stub(folder))
    samples = runner.measure(device, record["workload"], arms, 5, env)
    calls = scenario.with_suffix(".calls").read_text().splitlines()
    roles, chains = zip(*(line.split(" ", 1) for line in calls), strict=True)
    if mode == "chains":
        return expect(set(chains) == {runner.chain(8)}, "measured-chains")
    if mode == "order":
        return expect(
            roles[2:6] == ("sub", "tree", "tree", "sub"), "alternating-rounds"
        )
    return expect(
        len(calls) == 2 * (5 + 1) and all(len(v) == 5 for v in samples.values()),
        "warmup-discarded",
    )


def record_case(runner: ModuleType, record: dict, mode: str) -> tuple[int, str]:
    """Validate emitted lines and reject schema drift, noise, or rounded collapse."""
    entry, workload = record["devices"][0], record["workload"]
    measured, runs = "2026-11-12", 15
    device = runner.Device(0, entry["name"], entry["device_id"])
    ratios = {
        "emit": [0.6414] * 5,
        "noise": [0.2, 0.5, 0.8, 1.1, 1.4],
        "collapse": [0.9996] * 5,
        "schema": [0.5] * 5,
        "empty": [0.5] * 5,
    }
    schema = runner.entry_schema("devices")
    samples = paired(ratios[mode])
    if mode == "schema":
        schema["required"] = str
    output, errors = io.StringIO(), io.StringIO()
    devices = [] if mode == "empty" else [device]
    with (
        patch.object(runner, "driver_map", return_value={device[1:]: entry["driver"]}),
        patch.object(runner, "enumerate_devices", return_value=devices),
        patch.object(runner, "measure", return_value=samples),
        patch.object(runner, "entry_schema", return_value=schema),
        patch.object(runner.time, "strftime", return_value=measured),
        redirect_stdout(output),
        redirect_stderr(errors),
    ):
        count = runner.make_record(STUB_FFMPEG, STUB_FFMPEG, workload, runs)
    if mode != "emit":
        return expect(
            count == 0
            and not output.getvalue()
            and (mode == "empty" or "no gain on" in errors.getvalue()),
            mode,
        )
    line = output.getvalue()
    parsed = json.loads(line)
    runner.validate_record(dict(record, devices=[parsed]), require_workload_match=True)
    return expect(
        count == 1
        and parsed == dict(entry, measured=measured, runs=runs, ratio=0.641)
        and '"ratio": 0.641}' in line
        and not errors.getvalue(),
        "record-line-exact",
    )


def regression_cases(runner: ModuleType, record: dict, folder: Path) -> list[tuple]:
    """Collect independent regression assertions without hardware access."""
    id_call = partial(id_case, runner, folder, record)
    measured = partial(measurement_case, runner, record, folder)
    rows = (
        ("ratio-error-exact", partial(ratio_case, runner), "ratio-error-exact"),
        ("ratio-unity", partial(ratio_case, runner, True), "ratio-error-exact"),
        ("record-id-uppercase", partial(id_call, True), "PASS"),
        ("printed-id-uppercase", partial(id_call, False), "PASS"),
        ("warmup-discarded", partial(measured, "counts"), "warmup"),
        ("alternating-rounds", partial(measured, "order"), "alternating"),
        ("measured-chains", partial(measured, "chains"), "measured-chains"),
    )
    cases = [(n, call, 0, msg) for n, call, msg in rows]
    short = partial(runner.paired_ratio, paired([1.0, 1.0], [2.0]))
    cases.append(("ratio-unequal-rounds", short, 1, "zip() argument 2 is shorter"))
    for mode in ("emit", "noise", "collapse", "schema", "empty"):
        call = partial(record_case, runner, record, mode)
        msg = "record-line-exact" if mode == "emit" else mode
        cases.append(("record-" + mode, call, 0, msg))
    for name, prefix, expected in (
        ("tree-line-comments", "keep\n    // subgroupAdd(d)\n    // combine\n", 5),
        ("tree-no-comment", "keep\n", 5),
        ("tree-block-comment", "keep\n    /* subgroupAdd(d)\n     * combine */\n", 5),
    ):
        start = runner.reduction_start(
            prefix + "    float sg = subgroupAdd(d);", len(prefix) + 15
        )
        cases.append((name, partial(expect, start == expected, name), 0, name))
    return cases


def check_depth(runner: ModuleType) -> None:
    """Keep the timed search synchronous, as it was when the ratios were recorded."""
    if "pelorus_mc_vulkan=bsize=8:async_depth=1" not in runner.chain(8).split(","):
        raise AssertionError("the timed chain must use async_depth=1")


def self_test(runner: ModuleType) -> int:
    """Run all canned and stub cases with a fixed asserted case count."""
    check_depth(runner)
    record = runner.load_record(Path(__file__).with_name("mc-gain-record.json"))
    with tempfile.TemporaryDirectory(prefix="mc-gain-") as directory:
        folder = Path(directory)
        entry = [record["devices"][0]]
        sub = entry[0]["ratio"]
        other = [dict(name="other", device_id="0xabcd")]
        wrong_id = [dict(entry[0], device_id="0xffff")]
        rows = (
            ("device-mismatch", entry, sub, "both", 1, "device mismatch"),
            ("device-mismatch-tree", entry, sub, "tree", 1, "tree: device mismatch"),
            ("stub-subgroup", entry, sub, "", 0, "PASS"),
            ("stub-tree", entry, 1.0, "", 1, "FAIL"),
            ("stub-unguarded", record["unguarded"], 1, "", 77, "(#602)"),
            ("stub-no-device", [], 1, "", 77, "no guarded device: no Vulkan device"),
            ("stub-no-record", other, 1, "", 77, "no record"),
            ("stub-same-name-wrong-id", wrong_id, sub, "", 77, "no record"),
        )
        cases = (
            canned_cases(runner, record)
            + invalid_cases(runner, record, folder)
            + parsing_cases(runner, entry[0])
            + cli_cases(runner)
        )
        cases += [
            (n, partial(stub_case, runner, folder, record, ds, r, mis), rc, msg)
            for n, ds, r, mis, rc, msg in rows
        ]
        call = partial(shader_case, runner, folder)
        cases.append(("tree-shader", call, 0, "tree and unchanged exterior"))
        source = folder / "no-subgroup.glsl"
        source.write_text("float block_sad() { return 0; }", encoding="utf-8")
        call = partial(runner.tree_shader, source, folder / "bad.glsl")
        cases.append(("tree-refused", call, 1, "no subgroupAdd("))
        cases += regression_cases(runner, record, folder)
        review = importlib.import_module("mc-gain-self-test-review")
        cases += review.review_cases(runner, record, folder)
        passed = [run_case(*case) for case in cases]
        assert len(passed) == 147, f"unexpected case count: {len(passed)}"
        print(f"{sum(passed)}/{len(passed)} cases passed")
        return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    check_depth(importlib.import_module("mc-gain-smoke"))
    print("mc gain timing chains: ok")
