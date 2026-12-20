#!/usr/bin/env python3
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Pelorus tester report program (ADR-0173).

Runs the tester stages in a fixed order and writes one redacted, versioned JSON
report plus SHA256SUMS and a manifest. Standard library only; run it as
`python3 -I`.

    pelorus_tester_report.py run [--plan FILE] [--out DIR] [--require-device]
                                 [--bench] [--note TEXT]
    pelorus_tester_report.py validate REPORT [--forbid LITERAL ...] [--kit KIT]
    pelorus_tester_report.py tool-hash [--write] [--note TEXT]
    pelorus_tester_report.py --self-test [--disable RULE]

Exit codes of `run`: 0 pass, 1 fail, 2 incomplete, 100 unavailable. A stage
that finds no hardware device is `no_device`, a reasoned non-failure, unless
`--require-device` turns it into 100 (unavailable).
"""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TOOL_NAME = "pelorus-tester-report"
TOOL_VERSION = "0.4.13"
SCHEMA_VERSION = 2
SCHEMA_PATH = Path(__file__).with_name("report.schema.json")

STAGE_IDS = (
    "probe",
    "libpelorus_suite",
    "registration",
    "format_matrix",
    "steering_smoke",
    "sidedata_roundtrip",
    "zero_copy_chain",
    "bench",
)
# Files whose bytes make up the tool digest recorded in every report.
TOOL_FILES = ("pelorus_tester_report.py", "pelorus_tester_stages.py",
              "pelorus_tester_fixtures.py", "pelorus_interop_consts.py",
              "pelorus_json_shape.py", "report.schema.json")
EXIT_BY_VERDICT = {"pass": 0, "fail": 1, "incomplete": 2, "unavailable": 100}
HERE = Path(__file__).resolve().parent


def load_sibling(name):
    """Import a sibling module by path; `python3 -I` keeps the script dir off sys.path."""
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


FIXTURES = load_sibling("pelorus_tester_fixtures")
STAGES = load_sibling("pelorus_tester_stages")
JSON_SHAPE = load_sibling("pelorus_json_shape")
CONSTS = load_sibling("pelorus_interop_consts")
RULES = (("no_device_nonfailure", "redaction", "exit_mapping", "truncation",
          "schema_version", "reason_required", "stage_failure", "bench_nongating",
          "execution_class_derived", "claim_gpu_needs_hardware",
          "software_pass_status", "pass_software_class", "no_device_option",
          "legs_consistent")
         + FIXTURES.RULES + STAGES.RULES)

MAX_OUTPUT_BYTES = 262144
LOG_TAIL_CHARS = 4000
MAX_NODES = 200000
MAX_STRING_SCAN = 1000000
DEFAULT_TIMEOUT_S = 600
NO_DEVICE_REASON = ("no Vulkan hardware device visible; start the container "
                    "with --device /dev/dri (Intel, AMD) or --gpus all "
                    "(NVIDIA), or run on a host with a GPU driver")
# Tester image kits (ADR-0180). The image sets PELORUS_TESTER_KIT; a run from a
# checkout is kit "source". A kit's no_device reason names one of its options.
KITS = ("source", "generic", "nvidia", "intel")
KIT_OPTIONS = {"nvidia": ("--gpus all", "NVIDIA_DRIVER_CAPABILITIES"),
               "intel": ("--device /dev/dri", "--group-add")}
MAX_DEV_NODES = 64
ICD_DIRS = ("/etc/vulkan/icd.d", "/usr/share/vulkan/icd.d")

# Default plan. argv set = run that command; argv None and runner true = the
# built-in runner in pelorus_tester_stages.py; neither = not part of this kit.
DEFAULT_PLAN = {
    "probe": {"argv": ["vulkaninfo", "--summary"], "parser": "vulkaninfo"},
    "libpelorus_suite": {"argv": None, "runner": True},
    "registration": {"argv": None, "runner": True},
    "format_matrix": {"argv": None, "runner": True, "needs_device": True},
    "steering_smoke": {"argv": None, "runner": True, "needs_device": True},
    "sidedata_roundtrip": {"argv": None, "runner": True, "needs_device": True},
    "zero_copy_chain": {"argv": None, "runner": True, "needs_device": True},
    "bench": {"argv": None, "runner": True, "needs_device": True, "opt_in": True},
}

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12}\b")
LABEL_RE = re.compile(r"(?i)\b((?:device|driver)UUID|deviceLUID|LUID)\b"
                      r"[ \t]*[=:]?[ \t]*\S*")
PCI_RE = re.compile(r"\b[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]\b")
# CI and container accounts name nobody; a bare user name is private only
# when it is a person's login (USER_PATH_RE still redacts every home path).
GENERIC_ACCOUNTS = frozenset({"root", "runner", "ubuntu", "vscode", "user",
                              "builder", "docker", "nobody", "ci"})
WORD_PREFIX = "word:"
USER_PATH_RE = re.compile(r"(/home/|/Users/|[A-Za-z]:\\Users\\)(?!<)[^/\\\s\"']+")
LEAK_KINDS = (("uuid", UUID_RE), ("label", LABEL_RE), ("pci", PCI_RE),
              ("user_path", USER_PATH_RE))


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def canonical(report):
    return json.dumps(report, sort_keys=True, separators=(",", ":")).encode()


def report_hash(report):
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    return sha256_bytes(canonical(body))


def tool_digest():
    """Digest of the program files and interop.h: sha256 over `<sha256>  <name>` lines,
    in TOOL_FILES order, followed by `<sha256>  interop.h`.

    Recorded as tool.sha256; report intake looks it up in tools/tester/tool-hashes.json."""
    lines = ["%s  %s\n" % (sha256_bytes((HERE / name).read_bytes()), name)
             for name in TOOL_FILES]
    interop_h = CONSTS.find_interop_h(HERE)
    lines.append("%s  interop.h\n" % sha256_bytes(interop_h.read_bytes()))
    return sha256_bytes("".join(lines).encode())


def untracked_tool_modules(texts, present=None):
    """Return sorted tool module filenames (.py) referenced in texts not in TOOL_FILES."""
    if present is None:
        present = {p.name for p in HERE.glob("*.py")}
    found = set()
    for text in texts.values():
        for m in re.finditer(r"""load_sibling\(\s*["']([^"']+)["']\s*\)""", text):
            name = f"{m.group(1)}.py"
            if name in present:
                found.add(name)
        for m in re.finditer(r"""["']([a-zA-Z0-9_]+\.py)["']""", text):
            name = m.group(1)
            if name in present:
                found.add(name)
    return sorted(f for f in found if f not in TOOL_FILES)


# ------------------------------------------------------- execution class

def is_hardware(dev):
    return "TYPE_CPU" not in dev.get("device_type", "")


def derive_execution_class(devices):
    """hardware, software_vulkan (every device is CPU type) or no_vulkan (no device)."""
    if not devices:
        return "no_vulkan"
    return "hardware" if any(is_hardware(d) for d in devices) else "software_vulkan"


def mark_software_passes(stages, execution_class):
    """A needs_device pass on software Vulkan is functional evidence, never a GPU pass."""
    if execution_class != "software_vulkan":
        return stages
    for st in stages:
        if st["needs_device"] and st["status"] == "pass":
            st.update(status="pass_software",
                      reason="passed on software Vulkan (functional evidence only, not a GPU result)")
    return stages


def derive_claim(execution_class, stages, verdict):
    """gpu only for a passing run on hardware with at least one device stage passed."""
    ran = any(s["needs_device"] and s["status"] == "pass" for s in stages)
    return "gpu" if execution_class == "hardware" and verdict == "pass" and ran else "functional"


# ------------------------------------------------------------ device nodes

def observe_nodes(dev_root="/dev", icd_dirs=ICD_DIRS):
    """What the container was given: the NVIDIA control node and Vulkan ICD, the DRM render nodes."""
    root = Path(dev_root)
    try:
        names = sorted(os.listdir(root / "dri"))[:MAX_DEV_NODES]
    except OSError:
        names = []
    render = [root / "dri" / n for n in names if n.startswith("renderD")]
    usable = [p for p in render if os.access(p, os.R_OK | os.W_OK)]
    try:
        gid = os.stat(render[0]).st_gid if render else -1
    except OSError:
        gid = -1
    return {"nvidiactl": (root / "nvidiactl").exists(), "render": len(render),
            "render_usable": len(usable), "render_gid": gid,
            "nvidia_icd": any((Path(d) / "nvidia_icd.json").is_file() for d in icd_dirs)}


def no_device_reason(kit, nodes):
    """The reason a GPU stage is no_device, naming the option this kit lacks.

    None when the kit's device and driver are both in the container: a probe
    that then finds no Vulkan device is a failure, not a missing device."""
    if kit == "nvidia" and not nodes["nvidiactl"]:
        return ("no NVIDIA device in the container; start it with --gpus all "
                "(the host needs the NVIDIA Container Toolkit)")
    if kit == "nvidia" and nodes["nvidia_icd"]:
        return None
    if kit == "nvidia":
        return ("NVIDIA device nodes are present but no Vulkan driver was mounted; the NVIDIA "
                "Container Toolkit must provide the graphics capability (the image sets "
                "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics): update the toolkit "
                "or regenerate its CDI specification")
    if kit == "intel" and not nodes["render"]:
        return "no DRM render node in the container; start it with --device /dev/dri"
    if kit == "intel" and not nodes["render_usable"]:
        return ("render nodes are present but this user cannot open them; add --group-add %d "
                "(the group of /dev/dri/renderD*)" % nodes["render_gid"])
    if kit == "intel":
        return ("render nodes are present (--device /dev/dri) but Mesa found no hardware Vulkan "
                "device on them; ANV does not drive this GPU")
    if kit == "generic":
        return ("the generic tester image has no GPU driver; run the tester-nvidia image with "
                "--gpus all or the tester-intel image with --device /dev/dri")
    return NO_DEVICE_REASON


def runtime_kit(env):
    """(kit, error): PELORUS_TESTER_KIT from the image, `source` when unset."""
    kit = env.get("PELORUS_TESTER_KIT", "") or "source"
    if kit not in KITS:
        return None, "PELORUS_TESTER_KIT must be one of %s, got %r" % (", ".join(KITS), kit)
    return kit, ""


# ---------------------------------------------------------------- redaction

def local_literals():
    """Strings of this host that must never reach a report: (literal, token)."""
    found = []
    try:
        found.append((socket.gethostname(), "<host>"))
    except OSError:
        # No hostname available: nothing to redact.
        pass
    found.append((str(Path.home()), "<home>"))
    found.append((os.getcwd(), "<repo>"))
    user = user_literal(os.environ.get("USER") or os.environ.get("USERNAME") or "")
    if user:
        found.append(user)
    kept = [(lit, tok) for lit, tok in found if len(lit.removeprefix(WORD_PREFIX)) >= 3]
    return sorted(kept, key=lambda p: -len(p[0]))


def user_literal(user):
    """Whole-word literal for a person's login; None for a generic account."""
    if not user or user.lower() in GENERIC_ACCOUNTS:
        return None
    return (WORD_PREFIX + user, "<user>")


def literal_regex(lit):
    """Pattern for one literal; WORD_PREFIX marks a whole-word literal."""
    if lit.startswith(WORD_PREFIX):
        return re.compile(r"(?<![\w.-])" + re.escape(lit[len(WORD_PREFIX):]) + r"(?![\w-])")
    return re.compile(re.escape(lit))


def redact_text(text, literals, disabled=frozenset()):
    if "redaction" in disabled:
        return text
    for lit, tok in literals:
        text = literal_regex(lit).sub(tok, text)
    text = LABEL_RE.sub(lambda m: m.group(1) + " <uuid>", text)
    text = UUID_RE.sub("<uuid>", text)
    text = PCI_RE.sub("<pci>", text)
    return USER_PATH_RE.sub(lambda m: m.group(1) + "<user>", text)


def walk_strings(obj):
    """Yield (path, string) for every key and value; iterative and bounded."""
    stack = [("$", obj)]
    for _ in range(MAX_NODES):
        if not stack:
            return
        path, node = stack.pop()
        if isinstance(node, str):
            yield path, node
        elif isinstance(node, dict):
            for key, val in node.items():
                yield path + ".<key>", str(key)
                stack.append((path + "." + str(key), val))
        elif isinstance(node, list):
            for idx, val in enumerate(node):
                stack.append(("%s[%d]" % (path, idx), val))
    raise ValueError("report exceeds %d nodes" % MAX_NODES)


def find_leaks(report, forbid=()):
    """Return (path, kind) for each unredacted identifier in the report."""
    leaks = []
    for path, text in walk_strings(report):
        for kind, rx in LEAK_KINDS:
            hit = rx.search(text)
            if hit and not (kind == "label" and hit.group(0).endswith("<uuid>")):
                leaks.append((path, kind))
        leaks.extend((path, "literal") for lit in forbid
                     if lit and literal_regex(lit).search(text))
    return leaks


# ------------------------------------------------------------- JSON schema

type_ok = JSON_SHAPE.type_ok
check_scalar = JSON_SHAPE.check_scalar
expand_node = JSON_SHAPE.expand_node
validate_schema = JSON_SHAPE.validate_schema


# ------------------------------------------------------------- verdict rules

def gating_stages(stages, disabled):
    """The bench stage is non-gating performance data (ADR-0173 decision 3)."""
    return [s for s in stages if s["id"] != "bench" or "bench_nongating" in disabled]


def compute_verdict(stages, require_device, disabled=frozenset()):
    """Map stage statuses to (verdict, exit code, failed stage ids)."""
    stages = gating_stages(stages, disabled)
    status = [s["status"] for s in stages]
    bad = [s["id"] for s in stages if s["status"] in ("fail", "incomplete")]
    if "fail" in status and "stage_failure" not in disabled:
        return "fail", EXIT_BY_VERDICT["fail"], bad
    if "incomplete" in status:
        return "incomplete", EXIT_BY_VERDICT["incomplete"], bad
    if "no_device" in status and require_device:
        return "unavailable", EXIT_BY_VERDICT["unavailable"], bad
    if "no_device" in status and "no_device_nonfailure" in disabled:
        return "fail", EXIT_BY_VERDICT["fail"], bad
    return "pass", EXIT_BY_VERDICT["pass"], bad


def check_stages(report, disabled):
    errs = []
    stages = report.get("stages", [])
    ids = tuple(s.get("id") for s in stages if isinstance(s, dict))
    if "truncation" not in disabled:
        if ids != STAGE_IDS:
            errs.append("stages are %s, expected all of %s in order"
                        % (list(ids), list(STAGE_IDS)))
        if report.get("stage_count") != len(stages):
            errs.append("stage_count %r != %d stages"
                        % (report.get("stage_count"), len(stages)))
    if "reason_required" not in disabled:
        errs.extend("stage %s: status %s needs a reason" % (s["id"], s["status"])
                    for s in stages
                    if s.get("status") != "pass" and not s.get("reason"))
    return errs


def check_verdict(report, disabled):
    if "exit_mapping" in disabled:
        return []
    verdict, code, bad = compute_verdict(
        report["stages"], report["require_device"], disabled - {"stage_failure"})
    errs = []
    if report["verdict"] != verdict:
        errs.append("verdict %r, stages imply %r" % (report["verdict"], verdict))
    if report["exit_code"] != EXIT_BY_VERDICT.get(report["verdict"]):
        errs.append("exit_code %r does not map from verdict %r"
                    % (report["exit_code"], report["verdict"]))
    if report["failed_stages"] != bad:
        errs.append("failed_stages %r, stages imply %r"
                    % (report["failed_stages"], bad))
    return errs


def check_execution(report, disabled):
    """Rules that keep a software or absent device from claiming GPU evidence."""
    errs, klass = [], report["execution_class"]
    derived = derive_execution_class(report["devices"])
    if klass != derived and "execution_class_derived" not in disabled:
        errs.append("execution_class %r, devices imply %r" % (klass, derived))
    if (report["evidence_claim"] == "gpu" and klass != "hardware"
            and "claim_gpu_needs_hardware" not in disabled):
        errs.append("evidence_claim gpu needs execution_class hardware, not %r" % klass)
    for st in report["stages"]:
        if (st["needs_device"] and st["status"] == "pass" and klass != "hardware"
                and "software_pass_status" not in disabled):
            errs.append("stage %s: pass on %s; a software run reports pass_software"
                        % (st["id"], klass))
        if (st["status"] == "pass_software" and klass != "software_vulkan"
                and "pass_software_class" not in disabled):
            errs.append("stage %s: pass_software on %s" % (st["id"], klass))
    return errs


def check_kit(report, disabled):
    """A vendor kit's no_device stage names the docker option that kit lacks."""
    options = KIT_OPTIONS.get(report.get("kit", "source"), ())
    if not options or "no_device_option" in disabled:
        return []
    return ["stage %s: no_device reason names none of %s" % (st["id"], ", ".join(options))
            for st in report["stages"] if st["status"] == "no_device"
            and not any(o in st["reason"] for o in options)]


def check_legs(report, disabled):
    """A stage cannot pass with a failed leg, or without one passing leg of its own
    (a bitrate-control leg, rate_control set, does not count)."""
    if "legs_consistent" in disabled:
        return []
    errs = []
    for st in report["stages"]:
        states = [leg["status"] for leg in st.get("legs", [])]
        own = [leg["status"] for leg in st.get("legs", []) if "rate_control" not in leg]
        passed = st["status"] in ("pass", "pass_software")
        if passed and "fail" in states:
            errs.append("stage %s: %s with a failed leg" % (st["id"], st["status"]))
        elif passed and "legs" in st and "pass" not in own:
            errs.append("stage %s: %s without a passing leg" % (st["id"], st["status"]))
        errs.extend("stage %s: leg %s is %s without a reason" % (
            st["id"], " ".join([leg["encoder"]] + [leg[k] for k in ("rate_control",) if k in leg]),
            leg["status"]) for leg in st.get("legs", []) if leg["status"] != "pass" and not leg["reason"])
    return errs


def validate_report(report, schema, forbid=(), disabled=frozenset()):
    """Return a list of problems; an empty list means the report is valid."""
    sch = dict(schema)
    if "schema_version" in disabled:
        props = dict(sch["properties"])
        props["schema_version"] = {"type": "integer"}
        sch["properties"] = props
    errs = validate_schema(report, sch)
    if errs:
        return errs
    errs = (check_stages(report, disabled) + check_verdict(report, disabled)
            + check_execution(report, disabled) + check_kit(report, disabled)
            + check_legs(report, disabled))
    if report["report_sha256"] != report_hash(report):
        errs.append("report_sha256 does not match the report body")
    if "redaction" not in disabled:
        errs.extend("%s: unredacted %s" % leak
                    for leak in find_leaks(report, forbid))
    return errs


# ------------------------------------------------------------ process runner

def run_command(argv, timeout_s, env=None):
    """Run argv directly, bounded in time and captured bytes.

    Returns (returncode or None, output text, error text or "")."""
    if not argv or not all(isinstance(a, str) for a in argv):
        return None, "", "argv must be a non-empty list of strings"
    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen(argv, stdout=sink, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=env,
                                    start_new_session=(os.name == "posix"))
        except FileNotFoundError:
            return None, "", "command not found: %s" % argv[0]
        except OSError as exc:
            return None, "", "cannot start %s: %s" % (argv[0], exc.strerror)
        code, err = wait_bounded(proc, timeout_s)
        sink.seek(0)
        text = sink.read(MAX_OUTPUT_BYTES).decode("utf-8", "replace")
    return code, text, err


def wait_bounded(proc, timeout_s):
    try:
        return proc.wait(timeout=timeout_s), ""
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return None, "timed out after %ss" % timeout_s


# -------------------------------------------------------------------- stages

def parse_vulkaninfo(text):
    """Extract non-identifying device facts from `vulkaninfo --summary`."""
    devices, cur = [], None
    for line in text.splitlines()[:20000]:
        if re.match(r"^GPU\d+:\s*$", line):
            cur = {"name": "", "driver": "", "api_version": "",
                   "vendor_id": "", "device_type": ""}
            devices.append(cur)
            continue
        m = re.match(r"^\s+(\w+)\s*=\s*(.*?)\s*$", line)
        if cur is None or not m:
            continue
        key = {"deviceName": "name", "driverName": "driver",
               "apiVersion": "api_version", "vendorID": "vendor_id",
               "deviceType": "device_type"}.get(m.group(1))
        if key:
            cur[key] = m.group(2)
    return devices


def stage_record(sid, status, reason="", needs=False, **extra):
    rec = {"id": sid, "status": status, "reason": reason,
           "needs_device": needs, "duration_s": 0.0, "exit_code": None,
           "log_tail": ""}
    rec.update(extra)
    return rec


def exec_stage(sid, spec, ctx):
    """Run one stage command; returns (record, parsed devices or None)."""
    started = datetime.now().timestamp()
    code, text, err = run_command(spec["argv"], spec.get("timeout_s", DEFAULT_TIMEOUT_S))
    rec = stage_record(sid, "pass", needs=spec.get("needs_device", False),
                       exit_code=code)
    rec["log_tail"] = redact_text(text, ctx["literals"], ctx["disabled"])[-LOG_TAIL_CHARS:]
    rec["duration_s"] = round(datetime.now().timestamp() - started, 3)
    devices = parse_vulkaninfo(text) if spec.get("parser") == "vulkaninfo" else None
    if err.startswith("command not found"):
        rec.update(status="not_run", reason=err)
    elif err:
        rec.update(status="incomplete", reason=err)
    elif code != 0:
        rec.update(status="fail", reason="exit code %d" % code)
    elif spec.get("expect") and not re.search(spec["expect"], text):
        rec.update(status="fail", reason="output lacks expected /%s/" % spec["expect"])
    return rec, devices


def probe_adjust(rec, devices, reason=NO_DEVICE_REASON):
    """A failing vulkaninfo with no devices means no device, not a failure.

    With the kit's device and driver present (reason None) it stays a failure
    and names the loader's first line."""
    if reason is None and rec["status"] == "fail":
        tail = rec["log_tail"].strip().splitlines()[:1]
        rec["reason"] = (rec["reason"] + (": " + tail[0] if tail else "") +
                         "; the kit's device and Vulkan driver are present but no device loaded")[:1000]
    elif rec["status"] in ("fail", "not_run") and not devices:
        tail = rec["log_tail"].strip().splitlines()[:1]
        why = rec["reason"] + (": " + tail[0] if tail else "")
        rec.update(status="no_device", reason=(why + "; " + reason)[:1000])
    return rec


def run_builtin(sid, spec, ctx, needs):
    """Run the built-in runner of a stage, if the plan has one."""
    fn = STAGES.RUNNERS.get(sid) if spec.get("runner") else None
    if fn is None:
        return stage_record(sid, "not_run",
                            "stage runner is not part of this kit version (#227)", needs)
    started = datetime.now().timestamp()
    status, reason, log, legs = fn(ctx, spec)
    rec = stage_record(sid, status, redact_text(reason, ctx["literals"], ctx["disabled"])[:1000],
                       needs)
    rec["log_tail"] = redact_text(log, ctx["literals"], ctx["disabled"])[-LOG_TAIL_CHARS:]
    if legs is not None:
        rec["legs"] = [dict(leg, reason=redact_text(leg["reason"], ctx["literals"],
                                                    ctx["disabled"])[:400]) for leg in legs]
    rec["duration_s"] = round(datetime.now().timestamp() - started, 3)
    return rec


def run_stage(sid, spec, ctx):
    needs = spec.get("needs_device", False)
    if spec.get("opt_in") and not ctx["enabled"].get(sid):
        return stage_record(sid, "not_run", "opt-in stage; pass --bench", needs)
    if needs and ctx["probed"] and not ctx["hardware"] and ctx["no_device_reason"] is None:
        return stage_record(sid, "not_run", "the probe failed with the kit's device present", needs)
    if needs and ctx["probed"] and not ctx["hardware"]:
        return stage_record(sid, "no_device", ctx["no_device_reason"], needs)
    if spec.get("argv") is None:
        return run_builtin(sid, spec, ctx, needs)
    rec, devices = exec_stage(sid, spec, ctx)
    if devices is not None:
        ctx["probed"], ctx["devices"] = True, devices
        ctx["hardware"] = any(is_hardware(d) for d in devices)
        rec = probe_adjust(rec, devices, ctx["no_device_reason"])
    return rec


def merge_plan(plan_file):
    plan = {sid: dict(spec) for sid, spec in DEFAULT_PLAN.items()}
    if plan_file is None:
        return plan, ""
    try:
        data = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return plan, "cannot read plan %s: %s" % (plan_file, exc)
    stages = data.get("stages") if isinstance(data, dict) else None
    if not isinstance(stages, dict) or not set(stages) <= set(STAGE_IDS):
        return plan, "plan must map known stage ids under 'stages'"
    for sid, spec in stages.items():
        plan[sid].update(spec)
    return plan, ""


def build_report(plan, opts, disabled=frozenset()):
    env = dict(opts.get("env", os.environ))
    kit = runtime_kit(env)[0] or "source"
    ctx = {"literals": local_literals(), "disabled": disabled, "probed": False,
           "hardware": False, "devices": [], "enabled": {"bench": opts["bench"]},
           "env": env, "run": run_command, "is_hardware": is_hardware, "fixtures": FIXTURES,
           "no_device_reason": no_device_reason(kit, observe_nodes(
               opts.get("dev_root", "/dev"), opts.get("icd_dirs", ICD_DIRS)))}
    with tempfile.TemporaryDirectory(prefix="pelorus-tester-") as work:
        ctx["work"] = work
        stages = [run_stage(sid, plan[sid], ctx) for sid in STAGE_IDS]
    klass = derive_execution_class(ctx["devices"])
    stages = mark_software_passes(stages, klass)
    verdict, code, bad = compute_verdict(stages, opts["require_device"], disabled)
    report = {
        "schema_version": SCHEMA_VERSION,
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION, "sha256": tool_digest()},
        "generated_utc": now_utc(),
        "commit": os.environ.get("PELORUS_TESTER_COMMIT", "unknown"),
        "package": os.environ.get("PELORUS_TESTER_PACKAGE", "source-checkout"),
        "kit": kit,
        "host": host_facts(),
        "devices": [{k: redact_text(v, ctx["literals"], disabled) for k, v in d.items()}
                    for d in ctx["devices"]],
        "execution_class": klass,
        "evidence_claim": derive_claim(klass, stages, verdict),
        "require_device": opts["require_device"],
        "stage_count": len(stages),
        "stages": stages,
        "verdict": verdict,
        "exit_code": code,
        "failed_stages": bad,
        "note": redact_text(opts["note"], ctx["literals"], disabled),
        "redaction": {"applied": "redaction" not in disabled,
                      "rules": ["host", "home", "repo", "user", "uuid", "pci"]},
    }
    report["report_sha256"] = report_hash(report)
    return report, ctx["literals"]


def host_facts():
    import platform
    return {"os": platform.system(), "arch": platform.machine(),
            "cpu_count": os.cpu_count() or 0, "python": platform.python_version()}


# ------------------------------------------------------------------ output

def write_bundle(report, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    body = json.dumps(report, indent=2, sort_keys=True).encode() + b"\n"
    sums = ("%s  report.json\n" % sha256_bytes(body)).encode()
    manifest = {"files": ["report.json", "SHA256SUMS"],
                "sha256sums_sha256": sha256_bytes(sums),
                "note": "integrity only; no authenticity claim"}
    (out / "report.json").write_bytes(body)
    (out / "SHA256SUMS").write_bytes(sums)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n",
                                       encoding="utf-8")


def load_schema():
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def cmd_run(args, disabled=frozenset()):
    plan, err = merge_plan(args.plan)
    err = err or runtime_kit(os.environ)[1]
    if err:
        print("error: " + err, file=sys.stderr)
        return EXIT_BY_VERDICT["incomplete"]
    opts = {"bench": args.bench, "require_device": args.require_device,
            "note": args.note}
    report, literals = build_report(plan, opts, disabled)
    problems = validate_report(report, load_schema(), forbid=[l for l, _ in literals],
                               disabled=disabled)
    if problems:
        print("error: refusing to write an invalid report:", file=sys.stderr)
        print("\n".join("  " + p for p in problems[:20]), file=sys.stderr)
        return EXIT_BY_VERDICT["incomplete"]
    write_bundle(report, args.out)
    for st in report["stages"]:
        print("%-20s %-10s %s" % (st["id"], st["status"], st["reason"]))
    print("verdict: %s (exit %d); report: %s" % (
        report["verdict"], report["exit_code"], Path(args.out) / "report.json"))
    return report["exit_code"]


def cmd_validate(args):
    try:
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print("invalid: cannot parse %s: %s" % (args.report, exc), file=sys.stderr)
        return 1
    problems = validate_report(report, load_schema(), forbid=args.forbid)
    if args.kit and report.get("kit", "source") != args.kit:
        problems.append("kit %r, expected %r" % (report.get("kit", "source"), args.kit))
    for p in problems:
        print("invalid: " + p, file=sys.stderr)
    print("valid" if not problems else "%d problem(s)" % len(problems))
    return 1 if problems else 0


TOOL_HASHES_TAIL = "\n  ]\n}\n"


def append_tool_hash_text(text, entry, newline=None):
    """Return text with entry appended as the last list row; existing bytes stay verbatim."""
    nl = newline or ("\r\n" if "\r\n" in text else "\n")
    tail = nl + "  ]" + nl + "}" + nl
    if not text.endswith(tail):
        return None
    head = text[:-len(tail)]
    if head.rstrip().endswith("["):
        sep = nl
    else:
        sep = "," + nl
    return head + sep + "    " + json.dumps(entry) + tail


def update_tool_hashes(path, note, digest=None, version=None):
    """Load tool-hashes.json and append (digest, version, note) if not already listed."""
    digest = digest or tool_digest()
    version = version or TOOL_VERSION
    target = Path(path)
    text = target.read_bytes().decode("utf-8")
    data = json.loads(text)
    if not (isinstance(data, dict)
            and isinstance(data.get("entries"), list)
            and list(data)[-1] == "entries"):
        return "conflict", "error: %s: entries must be the last key of the top-level object" % target
    found_match = False
    for entry in data.get("entries", []):
        if not isinstance(entry, dict):
            return "conflict", "error: %s: entries rows must be JSON objects" % target
        if entry.get("sha256") == digest:
            if entry.get("tool_version") != version:
                return "conflict", (
                    "error: digest %s is already listed with different version %s (current %s)"
                    % (digest, entry.get("tool_version"), version)
                )
            found_match = True
    if found_match:
        return "already_listed", None
    new_entry = {"sha256": digest, "tool_version": version, "note": note}
    nl = "\r\n" if "\r\n" in text else "\n"
    new_text = append_tool_hash_text(text, new_entry, newline=nl)
    if new_text is None:
        return "conflict", "error: %s does not end with the entries list close" % target
    target.write_bytes(new_text.encode("utf-8"))
    return "appended", None


def cmd_tool_hash(args, path=None):
    digest, ver = tool_digest(), TOOL_VERSION
    if not args.write:
        print("%s  tool %s" % (digest, ver))
        return 0
    if not args.note:
        print("error: --note is required with --write", file=sys.stderr)
        return 1
    target = path or (HERE / "tool-hashes.json")
    status, err = update_tool_hashes(target, args.note, digest, ver)
    if status == "already_listed":
        print("already listed")
        return 0
    if status == "conflict":
        print(err, file=sys.stderr)
        return 1
    print("%s  tool %s" % (digest, ver))
    return 0


# ----------------------------------------------------------------- self-test

SYNTH_VULKANINFO = (
    "Devices:\n========\nGPU0:\n\tapiVersion         = 1.3.280\n"
    "\tvendorID           = 0x10de\n\tdeviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU\n"
    "\tdeviceName         = Planted GPU\n\tdriverName         = planted\n"
    "\tdeviceUUID         = 11111111-2222-3333-4444-555555555555\n")


SYNTH_LAVAPIPE = (
    "Devices:\n========\nGPU0:\n\tapiVersion         = 1.4.354\n"
    "\tvendorID           = 0x10005\n\tdeviceType         = PHYSICAL_DEVICE_TYPE_CPU\n"
    "\tdeviceName         = llvmpipe (LLVM 21.1.8, 256 bits)\n\tdriverName         = llvmpipe\n")


def py_stage(code, **extra):
    spec = {"argv": [sys.executable, "-I", "-c", code]}
    spec.update(extra)
    return spec


def good_report(tmp, plan_stages, **opt):
    plan, _ = merge_plan(None)
    for sid in STAGE_IDS:
        plan[sid].update(NO_RUNNERS[sid])   # a self-test never runs real GPU stages
    for sid, spec in plan_stages.items():
        plan[sid].update(spec)
    opts = {"bench": opt.get("bench", False), "note": "",
            "require_device": opt.get("require_device", False),
            "dev_root": opt.get("dev_root", "/dev"), "icd_dirs": opt.get("icd_dirs", ())}
    if "env" in opt:
        opts["env"] = opt["env"]
    return build_report(plan, opts, opt.get("disabled", frozenset()))


def planted_bad(report):
    """Yield (name, mutated report) pairs the validator must reject."""
    def mutate(name, fn):
        copy = json.loads(json.dumps(report))
        fn(copy)
        copy["report_sha256"] = report_hash(copy)
        return name, copy
    yield mutate("missing_field", lambda r: r.pop("host"))
    yield mutate("uuid_present", lambda r: r.update(
        note="deviceUUID 11111111-2222-3333-4444-555555555555"))
    yield mutate("pci_bus_present", lambda r: r.update(note="at 0000:01:00.0"))
    yield mutate("user_path_present", lambda r: r.update(note="in /home/alice/x"))
    yield mutate("wrong_exit_mapping", lambda r: r.update(exit_code=0, verdict="fail"))
    yield mutate("schema_version_mismatch", lambda r: r.update(schema_version=1))
    yield mutate("truncated_stage_list", lambda r: (
        r["stages"].pop(), r.update(stage_count=len(r["stages"]))))
    yield mutate("not_run_without_reason", lambda r: r["stages"][1].update(reason=""))


NO_RUNNERS = {sid: {"runner": None} for sid in STAGE_IDS}


def reseal(report, **changes):
    """Copy of `report` with `changes` applied and a fresh hash, for planted cases."""
    copy = json.loads(json.dumps(report))
    for key, val in changes.items():
        if key == "stage0":
            copy["stages"][3].update(val)
        else:
            copy[key] = val
    copy["report_sha256"] = report_hash(copy)
    return copy


def self_test_execution(expect, disabled, schema):
    """A software or absent device must not claim GPU evidence (#228)."""
    soft, _ = good_report(None, {**NO_RUNNERS,
                                 "probe": py_stage("print(%r)" % SYNTH_LAVAPIPE)}, disabled=disabled)
    expect("lavapipe_class", soft["execution_class"] == "software_vulkan"
           and soft["evidence_claim"] == "functional")
    expect("lavapipe_valid", not validate_report(soft, schema, disabled=disabled))
    hard, _ = good_report(None, {**NO_RUNNERS,
                                 "probe": py_stage("print(%r)" % SYNTH_VULKANINFO)}, disabled=disabled)
    expect("gpu_class", hard["execution_class"] == "hardware")
    none, _ = good_report(None, {"probe": py_stage("import sys; sys.exit(1)")},
                          disabled=disabled)
    expect("no_vulkan_class", none["execution_class"] == "no_vulkan")
    gpu_pass = reseal(hard, stage0={"status": "pass", "reason": ""}, evidence_claim="gpu")
    expect("gpu_claim_on_hardware_valid", not validate_report(gpu_pass, schema))
    marked = mark_software_passes([stage_record("format_matrix", "pass", needs=True)],
                                  "software_vulkan")
    expect("software_pass_marked", marked[0]["status"] == "pass_software" and marked[0]["reason"])
    expect("gpu_claim_needs_run", derive_claim("hardware", hard["stages"], "pass") == "functional")
    planted = {
        "rejects_lavapipe_gpu_claim": reseal(soft, evidence_claim="gpu"),
        "rejects_lavapipe_as_hardware": reseal(soft, execution_class="hardware"),
        "rejects_software_stage_pass": reseal(soft, stage0={"status": "pass", "reason": ""}),
        "rejects_pass_software_on_hardware": reseal(
            hard, stage0={"status": "pass_software", "reason": "x"}),
        "rejects_no_vulkan_as_software": reseal(none, execution_class="software_vulkan"),
    }
    for name, bad in planted.items():
        expect(name, bool(validate_report(bad, schema, disabled=disabled)))


def self_test_kits(expect, disabled, schema):
    """A vendor image without its device names the docker option it lacks (#229, #230)."""
    cpu_only = {"probe": py_stage("import sys; sys.exit(1)")}
    with tempfile.TemporaryDirectory(prefix="pelorus-dev-") as dev:
        for kit, want, never in (("nvidia", "--gpus all", "/dev/dri"),
                                 ("intel", "--device /dev/dri", "--gpus")):
            rep, _ = good_report(None, cpu_only, disabled=disabled, dev_root=dev,
                                 env=dict(os.environ, PELORUS_TESTER_KIT=kit))
            why = rep["stages"][3]["reason"]
            expect("no_device_names_option_" + kit, rep["stages"][3]["status"] == "no_device"
                   and want in why and never not in why and rep.get("kit") == kit)
            expect("no_device_valid_" + kit, not validate_report(rep, schema, disabled=disabled))
            expect("rejects_no_device_without_option_" + kit, bool(validate_report(reseal(
                rep, stage0={"reason": "no device"}), schema, disabled=disabled)))
        locked = {"nvidiactl": False, "render": 1, "render_usable": 0, "render_gid": 988,
                  "nvidia_icd": False}
        expect("render_not_readable_names_group_add",
               "--group-add 988" in no_device_reason("intel", locked))
        expect("unknown_kit_refused", runtime_kit({"PELORUS_TESTER_KIT": "intel-nonfree-local"})[0] is None)
        nv = dict(os.environ, PELORUS_TESTER_KIT="nvidia")
        Path(dev, "nvidiactl").write_text("")
        rep, _ = good_report(None, cpu_only, disabled=disabled, dev_root=dev, env=nv)
        expect("nvidia_without_icd_names_capability", rep["stages"][3]["status"] == "no_device"
               and "NVIDIA_DRIVER_CAPABILITIES" in rep["stages"][3]["reason"])
        Path(dev, "nvidia_icd.json").write_text("{}")
        rep, _ = good_report(None, cpu_only, disabled=disabled, dev_root=dev, env=nv, icd_dirs=(dev,))
        expect("nvidia_driver_present_probe_fails", rep["stages"][0]["status"] == "fail"
               and rep["stages"][3]["status"] == "not_run" and rep["exit_code"] == 1
               and not validate_report(rep, schema, disabled=disabled))


def with_legs(report, status, legs):
    """Copy of `report` whose steering stage carries `legs`, resealed."""
    copy = json.loads(json.dumps(report))
    copy["stages"][4].update(status=status, reason="planted", legs=legs)
    copy["report_sha256"] = report_hash(copy)
    return copy


def self_test_legs(expect, disabled, schema):
    """A stage cannot pass with a failed leg or without a passing one."""
    hard, _ = good_report(None, {**NO_RUNNERS, "probe": py_stage("print(%r)" % SYNTH_VULKANINFO)},
                          disabled=disabled)
    ok = {"encoder": "hevc_nvenc", "codec": "hevc", "status": "pass", "reason": ""}
    av1 = {"encoder": "av1_nvenc", "codec": "av1", "status": "not_run",
           "reason": "no AV1 encode on this GPU or driver"}
    bad = dict(ok, encoder="h264_nvenc", codec="h264", status="fail", reason="x")
    expect("legs_valid", not validate_report(with_legs(hard, "pass", [ok, av1]), schema,
                                             disabled=disabled))
    expect("rejects_pass_with_failed_leg", bool(validate_report(
        with_legs(hard, "pass", [ok, bad]), schema, disabled=disabled)))
    expect("rejects_pass_without_passing_leg", bool(validate_report(
        with_legs(hard, "pass", [av1]), schema, disabled=disabled)))
    expect("rejects_leg_without_reason", bool(validate_report(
        with_legs(hard, "pass", [ok, dict(av1, reason="")]), schema, disabled=disabled)))
    brc = dict(ok, encoder="hevc_qsv", rate_control="cbr_extbrc")
    no_huc = dict(brc, status="not_run", reason="hardware bitrate control needs HuC firmware",
                  rate_control="cbr_hw")
    expect("legs_rate_control_valid", not validate_report(
        with_legs(hard, "pass", [ok, brc, no_huc]), schema, disabled=disabled))
    expect("rejects_unknown_rate_control", bool(validate_report(
        with_legs(hard, "pass", [ok, dict(brc, rate_control="vbr")]), schema, disabled=disabled)))
    expect("rejects_brc_leg_without_reason", bool(validate_report(
        with_legs(hard, "pass", [ok, dict(no_huc, reason="")]), schema, disabled=disabled)))
    expect("rejects_pass_with_only_brc_leg_passing", bool(validate_report(
        with_legs(hard, "pass", [av1, brc]), schema, disabled=disabled)))


def self_test_stages(expect, disabled):
    """Plumbing of the built-in runners and the non-gating bench rule."""
    off = {"PELORUS_VALIDATE": "0", "FFMPEG_BIN": "/nonexistent/pelorus-ffmpeg"}
    runner_ids = ("format_matrix", "steering_smoke", "sidedata_roundtrip", "zero_copy_chain")
    gpu = {"probe": py_stage("print(%r)" % SYNTH_VULKANINFO),
           **{sid: {"runner": True} for sid in runner_ids}}
    rep, _ = good_report(None, gpu, disabled=disabled, env=off)
    got = [s["status"] for s in rep["stages"] if s["id"] in runner_ids]
    expect("runners_without_ffmpeg_not_run", got == ["not_run"] * 4 and rep["exit_code"] == 0)
    bench = {**NO_RUNNERS, "probe": gpu["probe"], "bench": py_stage("import sys; sys.exit(3)")}
    rep, _ = good_report(None, bench, disabled=disabled, bench=True)
    expect("bench_failure_is_nongating", rep["stages"][7]["status"] == "fail"
           and rep["exit_code"] == 0 and rep["failed_stages"] == [])


def self_test_user_literal(expect, disabled):
    """A bare login is private; a CI account or a substring of a word is not."""
    expect("generic_account_not_private", user_literal("runner") is None)
    person = user_literal("kilian")
    expect("person_login_is_literal", person == (WORD_PREFIX + "kilian", "<user>"))
    expect("login_whole_word_only",
           not find_leaks({"r": "the channel is open"}, [WORD_PREFIX + "ann"]))
    expect("login_leak_caught",
           bool(find_leaks({"r": "uid=1000(kilian)"}, [person[0]])))
    red = redact_text("uid=1000(kilian) at /home/kilian/x", [person], disabled)
    expect("login_redacted", "kilian" not in red or "redaction" in disabled)


def self_test_tool_hash_crlf(expect, tmp, orig_text):
    """CRLF copy of shipped tool-hashes.json preserved on append."""
    crlf_file = Path(tmp) / "tool-hashes-crlf.json"
    crlf_orig_bytes = orig_text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    crlf_file.write_bytes(crlf_orig_bytes)
    crlf_status, crlf_err = update_tool_hashes(
        crlf_file, "crlf test note", digest="c" * 64, version="9.9.9"
    )
    crlf_after_bytes = crlf_file.read_bytes()
    crlf_tail_bytes = b"\r\n  ]\r\n}\r\n"
    crlf_head_bytes = crlf_orig_bytes[:-len(crlf_tail_bytes)]
    try:
        crlf_data = json.loads(crlf_after_bytes.decode("utf-8"))
    except ValueError:
        crlf_data = None
    crlf_lines = crlf_after_bytes.splitlines(keepends=True)
    expect("tool_hash_crlf_preserved",
           crlf_status == "appended"
           and crlf_err is None
           and crlf_after_bytes.startswith(crlf_head_bytes)
           and len(crlf_lines) >= 3 and crlf_lines[-3].endswith(b"\r\n")
           and b"\n" not in crlf_after_bytes.replace(b"\r\n", b"")
           and crlf_data is not None)


def self_test_tool_hash_file(expect, tmp, orig_text, orig_data):
    """File-backed mutation and append checks in a temporary directory."""
    tmp_file = Path(tmp) / "tool-hashes.json"
    tmp_file.write_text(orig_text, encoding="utf-8")

    # 5. --write without --note refused
    old_stderr = sys.stderr
    try:
        sys.stderr = open(os.devnull, "w")
        res_no_note = cmd_tool_hash(argparse.Namespace(write=True, note=None), path=tmp_file)
        res_empty_note = cmd_tool_hash(argparse.Namespace(write=True, note=""), path=tmp_file)
    finally:
        sys.stderr.close()
        sys.stderr = old_stderr
    expect("tool_hash_write_requires_note", res_no_note != 0 and res_empty_note != 0)

    # 1. append to temp copy
    synth_sha = "0" * 64
    synth_ver = "9.9.9"
    status1, err1 = update_tool_hashes(tmp_file, "planted note", digest=synth_sha, version=synth_ver)
    text_after_append = tmp_file.read_text(encoding="utf-8")
    data_after_append = json.loads(text_after_append)
    expect("tool_hash_append", status1 == "appended" and err1 is None
           and data_after_append["entries"][-1] == {
               "sha256": synth_sha, "tool_version": synth_ver, "note": "planted note"
           })

    # 4. existing entries byte-identical after append
    orig_lines = orig_text.splitlines()
    after_lines = text_after_append.splitlines()
    expect("tool_hash_existing_entries_preserved",
           data_after_append["entries"][:-1] == orig_data["entries"]
           and after_lines[:len(orig_lines) - 3] == orig_lines[:len(orig_lines) - 3]
           and after_lines[len(orig_lines) - 3] == orig_lines[len(orig_lines) - 3] + ",")

    # 2. idempotent second run (bytes identical)
    bytes_before = tmp_file.read_bytes()
    status2, err2 = update_tool_hashes(tmp_file, "planted note", digest=synth_sha, version=synth_ver)
    bytes_after = tmp_file.read_bytes()
    expect("tool_hash_idempotent", status2 == "already_listed" and bytes_after == bytes_before)

    # 3. version-conflict refusal
    status3, err3 = update_tool_hashes(tmp_file, "diff note", digest=synth_sha, version="10.0.0")
    expect("tool_hash_version_conflict", status3 == "conflict" and bool(err3)
           and tmp_file.read_bytes() == bytes_after)

    self_test_tool_hash_shape(expect, tmp, synth_sha, synth_ver)


def self_test_tool_hash_shape(expect, tmp, synth_sha, synth_ver):
    """Planted cases: tool-hash --write refuses files the text append cannot extend."""
    # 6. entries not last key refused without writing
    not_last_file = Path(tmp) / "tool-hashes-not-last.json"
    not_last_text = '{\n  "entries": [],\n  "archive": [\n  ]\n}\n'
    not_last_file.write_text(not_last_text, encoding="utf-8")
    status_nl, err_nl = update_tool_hashes(
        not_last_file, "planted note", digest=synth_sha, version=synth_ver
    )
    expect("tool_hash_refuses_entries_not_last",
           status_nl == "conflict"
           and bool(err_nl)
           and not_last_file.read_bytes() == not_last_text.encode("utf-8"))

    # 7. non-object top-level refused without writing or raising
    non_obj_file = Path(tmp) / "tool-hashes-non-obj.json"
    non_obj_text = '[\n  ]\n'
    non_obj_file.write_text(non_obj_text, encoding="utf-8")
    status_no, err_no = update_tool_hashes(
        non_obj_file, "planted note", digest=synth_sha, version=synth_ver
    )
    expect("tool_hash_refuses_non_object",
           status_no == "conflict"
           and bool(err_no)
           and non_obj_file.read_bytes() == non_obj_text.encode("utf-8"))


def self_test_tool_hash(expect):
    """Planted cases for tool-hash --write: append, idempotency, conflict, formatting, note check."""
    orig_path = HERE / "tool-hashes.json"
    orig_text = orig_path.read_text(encoding="utf-8")
    orig_data = json.loads(orig_text)

    extra = '{\n  "entries": [\n    {"sha256": "1", "tool_version": "1", "note": "n", "x": 1}\n  ]\n}\n'
    grown = append_tool_hash_text(extra, {"sha256": "2"})
    expect("tool_hash_text_append_keeps_bytes", grown is not None and grown.startswith(extra[:-len(TOOL_HASHES_TAIL)])
           and json.loads(grown)["entries"][0].get("x") == 1)
    expect("tool_hash_refuses_unknown_tail", append_tool_hash_text(extra + " ", {"sha256": "2"}) is None)

    empty_with_blank = '{\n  "entries": [\n\n  ]\n}\n'
    empty_res = append_tool_hash_text(empty_with_blank, {"sha256": "planted", "tool_version": "0.1", "note": "t"})
    try:
        empty_data = json.loads(empty_res) if empty_res else None
    except ValueError:
        empty_data = None
    expect("tool_hash_empty_list_with_blank_line",
           bool(empty_data and len(empty_data.get("entries", [])) == 1))

    with tempfile.TemporaryDirectory(prefix="pelorus-th-") as tmp:
        self_test_tool_hash_file(expect, tmp, orig_text, orig_data)
        self_test_tool_hash_crlf(expect, tmp, orig_text)


def self_test(disabled=frozenset()):
    schema = load_schema()
    failures = []

    def expect(name, cond):
        if not cond:
            failures.append(name)

    self_test_user_literal(expect, disabled)
    self_test_tool_hash(expect)

    tester_texts = {p.name: p.read_text(encoding="utf-8") for p in HERE.glob("*.py")}
    expect("tool_files_cover_loaded_modules", not untracked_tool_modules(tester_texts))
    expect("tool_files_planted_module",
           untracked_tool_modules({"x.py": 'load_sibling("pelorus_new_mod")'},
                                  present={"pelorus_new_mod.py"}) == ["pelorus_new_mod.py"])

    cpu_only = {"probe": py_stage("import sys; sys.exit(1)")}
    rep, lit = good_report(None, cpu_only, disabled=disabled)
    expect("cpu_only_exit_0", rep["exit_code"] == 0)
    expect("cpu_only_gpu_stage_no_device",
           rep["stages"][3]["status"] == "no_device" and rep["stages"][3]["reason"])
    zero_copy = next(s for s in rep["stages"] if s["id"] == "zero_copy_chain")
    expect("zero_copy_no_device_nonfailure", zero_copy["status"] == "no_device"
           and bool(zero_copy["reason"]) and rep["exit_code"] == 0)
    expect("cpu_only_valid", not validate_report(rep, schema, disabled=disabled))
    rep, _ = good_report(None, cpu_only, require_device=True, disabled=disabled)
    expect("require_device_100", rep["exit_code"] == 100)
    gpu = {**NO_RUNNERS, "probe": py_stage("print(%r)" % SYNTH_VULKANINFO)}
    rep, lit = good_report(None, gpu, disabled=disabled)
    expect("gpu_probe_pass", rep["stages"][0]["status"] == "pass"
           and rep["devices"] and rep["stages"][3]["status"] == "not_run")
    expect("probe_log_redacted", "11111111-2222" not in json.dumps(rep) or "redaction" in disabled)
    expect("gpu_valid", not validate_report(rep, schema, disabled=disabled))
    failing = {"registration": py_stage("import sys; sys.exit(3)")}
    rep, _ = good_report(None, failing, disabled=disabled)
    expect("stage_failure_nonzero", rep["exit_code"] != 0)
    slow = {"registration": py_stage("import time; time.sleep(30)", timeout_s=1)}
    rep, _ = good_report(None, slow, disabled=disabled)
    expect("timeout_incomplete_2", rep["exit_code"] == 2)
    pat = {"registration": py_stage("print('hello')", expect="goodbye")}
    rep, _ = good_report(None, pat, disabled=disabled)
    expect("unmet_pass_rule_fails", rep["exit_code"] == 1)
    base, _ = good_report(None, cpu_only)
    for name, bad in planted_bad(base):
        expect("rejects_" + name, bool(validate_report(bad, schema, disabled=disabled)))
    expect("rejects_hostname_literal", bool(validate_report(
        base, schema, forbid=["pelorus-tester-report"], disabled=disabled)))
    expect("rejects_malformed_json", cmd_validate_text("{\"schema_ver", schema) != 0)
    self_test_stages(expect, disabled)
    self_test_execution(expect, disabled, schema)
    self_test_kits(expect, disabled, schema)
    self_test_legs(expect, disabled, schema)
    failures.extend(STAGES.self_test(disabled) + FIXTURES.self_test(disabled))
    for line in failures:
        print("SELF-TEST FAIL: " + line, file=sys.stderr)
    print("self-test: %s" % ("FAILED (%d)" % len(failures) if failures else "ok"))
    return 1 if failures else 0


def cmd_validate_text(text, schema):
    try:
        report = json.loads(text)
    except ValueError:
        return 1
    return 1 if validate_report(report, schema) else 0


def parse_args(argv):
    top = argparse.ArgumentParser(prog="pelorus_tester_report.py", description=__doc__.split("\n")[0])
    top.add_argument("--self-test", action="store_true", dest="self_test")
    top.add_argument("--disable", action="append", choices=RULES, default=[],
                     help="self-test mutation: switch one rule off; the self-test must fail")
    sub = top.add_subparsers(dest="cmd")
    run = sub.add_parser("run")
    run.add_argument("--plan")
    run.add_argument("--out", default="pelorus-tester-report")
    run.add_argument("--require-device", action="store_true")
    run.add_argument("--bench", action="store_true")
    run.add_argument("--note", default="")
    th = sub.add_parser("tool-hash")
    th.add_argument("--write", action="store_true", help="append current tool digest to tool-hashes.json")
    th.add_argument("--note", default=None, help="note for tool-hashes.json entry (required with --write)")
    val = sub.add_parser("validate")
    val.add_argument("report")
    val.add_argument("--forbid", action="append", default=[])
    val.add_argument("--kit", choices=KITS, help="the report must come from this image kit")
    return top.parse_args(argv), top


def main(argv):
    args, top = parse_args(argv)
    disabled = frozenset(args.disable)
    if args.self_test:
        return self_test(disabled)
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "validate":
        return cmd_validate(args)
    if args.cmd == "tool-hash":
        return cmd_tool_hash(args)
    top.print_usage(sys.stderr)
    return EXIT_BY_VERDICT["incomplete"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
