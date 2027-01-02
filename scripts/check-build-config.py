#!/usr/bin/env python3
"""Validate Pelorus's machine-maintained build dependency contract."""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tokenize
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "build-config.env"
# HISS-02: deadline for each subprocess call in the self-test fixtures; stays
# within the 30 s Meson default of the build-config-sync test.
SUBPROCESS_TIMEOUT_S = 30
FFMPEG_KEYS = ("FFMPEG_REMOTE", "FFMPEG_TAG", "FFMPEG_COMMIT")
# ADR-0185: the shared FFmpeg fix series Pelorus applies before its own stack,
# pinned by repository, release tag, tagged commit and tarball sha256. Renovate
# does not track it: a bump moves all four together from a verified release.
SERIES_KEYS = (
    "FFMPEG_SERIES_REPO",
    "FFMPEG_SERIES_TAG",
    "FFMPEG_SERIES_COMMIT",
    "FFMPEG_SERIES_SHA256",
)
GO_KEYS = ("GO_VERSION",)
EXPECTED_KEYS = set(FFMPEG_KEYS + SERIES_KEYS + GO_KEYS)
RENOVATE_MARKER = "# renovate: datasource=github-tags depName=FFmpeg/FFmpeg"
SERIES_COMMENT = (
    "# Shared FFmpeg fix series, applied before ffmpeg-patches/series.txt (ADR-0185)."
)
GO_RENOVATE_MARKER = "# renovate: datasource=golang-version depName=go"
CONFIG_RELATIVE = "build-config.env"
SERIES_REPO = "vidiko/ffmpeg-patches"
SERIES_FETCH = '"$ROOT/scripts/fetch-ffmpeg-series.sh"'
SERIES_TIP_ASSIGN = 'SERIES_TIP="$(git -C "$WORKTREE" rev-parse --verify HEAD)"'
CONSUMERS = (
    ROOT / "ffmpeg-patches" / "generate.sh",
    ROOT / "ffmpeg-patches" / "test" / "build-and-run.sh",
)
QSV_REPLAY = ROOT / "ffmpeg-patches" / "test" / "qsv-roi-regression.sh"
ABI_UPGRADE_TEST = ROOT / "scripts" / "test-abi-upgrade.sh"
STATIC_AVFILTER_CONSUMER = (
    ROOT / "ffmpeg-patches" / "test" / "static-libavfilter-consumer.c"
)
SVTAV1_ROI_PATCH = ROOT / "ffmpeg-patches" / "files" / "svtav1-pelorus-roi.patch"
LIBAOM_ROI_PATCH = ROOT / "ffmpeg-patches" / "files" / "libaom-pelorus-roi.patch"
LIBPELORUS_FILTERS = (
    "pelorus_analyze_vulkan",
    "pelorus_deband_vulkan",
    "pelorus_denoise_vulkan",
    "pelorus_grain_estimate_vulkan",
    "pelorus_mc_vulkan",
    "pelorus_scenecut",
)
WORKFLOWS = (
    ROOT / ".github" / "workflows" / "ci.yml",
    ROOT / ".github" / "workflows" / "release.yml",
    ROOT / ".github" / "workflows" / "release-build.yml",
)
# ADR-0149: the native Windows fast-suite leg of ci.yml. setup-msys2 is pinned by
# full commit digest with the release comment Renovate maintains. Per ADR-0151
# the checker reads that pin from ci.yml instead of copying it: it validates the
# shape, so a Renovate digest bump changes ci.yml alone and stays green.
WINDOWS_JOB = "windows"
WINDOWS_RUNNER = "windows-2025"
# Issue #170, ADR-0203: native arm64 CI lane on ubuntu-26.04-arm.
ARM64_JOB = "arm64"
ARM64_RUNNER = "ubuntu-26.04-arm"
# Issue #455, ADR-0242: the MSVC-ABI compiler leg (cl.exe and clang-cl).
WINDOWS_MSVC_JOB = "windows-msvc"
SEI_FIT_CI_JOBS = ("core", "sanitizers", WINDOWS_JOB, WINDOWS_MSVC_JOB)
CI_JOB_RUNNERS = {
    WINDOWS_JOB: WINDOWS_RUNNER,
    WINDOWS_MSVC_JOB: WINDOWS_RUNNER,
    ARM64_JOB: ARM64_RUNNER,
}
SETUP_MSYS2_PIN = re.compile(
    r"^[ ]+(?:- )?uses: msys2/setup-msys2@[0-9a-f]{40} # v\d+\.\d+\.\d+$", re.MULTILINE
)
WINDOWS_PACKAGES = tuple(
    f"mingw-w64-ucrt-x86_64-{name}"
    for name in ("gcc", "meson", "ninja", "python", "glslang", "shaderc")
)
# HISS-10 (Praetor 492a00f9 audit): every hosted Meson lane passes --werror on
# the meson setup command line; the gate does not read default_options.
WINDOWS_COMMANDS = (
    "meson setup --werror build && ninja -C build",
    "meson test -C build --suite=fast --print-errorlogs",
    "meson test -C build path-utf8 --verbose",
)
WINDOWS_MSVC_BLOCK_TOKENS = (
    "include:\n          - cc: cl\n          - cc: clang-cl\n",
    "CC: ${{ matrix.cc }}",
    "ImageOS",
    "ImageVersion",
)
WINDOWS_MSVC_COMMANDS = (
    "python -m pip install --require-hashes -r .config/msvc-ci/requirements.txt",
    "meson setup --vsenv --werror build",
    'grep -E "^C compiler for the host machine: ${CC} \\\\(" build/meson-logs/meson-log.txt',
    "meson compile -C build",
    "meson test -C build --suite=fast --print-errorlogs",
    "--require pelorus:path-utf8",
)
WINDOWS_MSVC_TOKENS = WINDOWS_MSVC_BLOCK_TOKENS + WINDOWS_MSVC_COMMANDS
PIN_PROJECTIONS = (
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    ROOT / "ffmpeg-patches" / "README.md",
    ROOT / "ffmpeg-patches" / "series.txt",
)
PIN_DIGEST_PROJECTIONS = PIN_PROJECTIONS[1:]
OPERATIONAL_GUIDANCE = (
    ROOT / "docs" / "development" / "build.md",
    ROOT / ".claude" / "skills" / "add-vulkan-filter" / "SKILL.md",
    ROOT / ".claude" / "skills" / "ffmpeg-apply-patches" / "SKILL.md",
    ROOT / ".claude" / "skills" / "ffmpeg-build-patches" / "SKILL.md",
    ROOT / ".claude" / "agents" / "ffmpeg-patch-reviewer.md",
)
EXPLICIT_COMMAND_GUIDANCE = (
    ROOT / "docs" / "development" / "build.md",
    ROOT / ".claude" / "skills" / "ffmpeg-apply-patches" / "SKILL.md",
    ROOT / ".claude" / "skills" / "ffmpeg-build-patches" / "SKILL.md",
)
LINK_GUIDANCE = (
    ROOT / ".claude" / "skills" / "add-vulkan-filter" / "SKILL.md",
    ROOT / ".claude" / "skills" / "ffmpeg-build-patches" / "SKILL.md",
    ROOT / ".agents" / "agents" / "ffmpeg-patch-reviewer.md",
    ROOT / ".claude" / "agents" / "ffmpeg-patch-reviewer.md",
    ROOT / ".codex" / "agents" / "ffmpeg-patch-reviewer.md",
    ROOT / ".codex" / "agents" / "ffmpeg-patch-reviewer.toml",
    ROOT / ".gemini" / "agents" / "ffmpeg-patch-reviewer.md",
    ROOT / ".github" / "agents" / "ffmpeg-patch-reviewer.md",
)
LIBPELORUS_FLOOR_INPUTS = tuple(
    ROOT / "ffmpeg-patches" / f".commit-msg-{name}.txt"
    for name in ("deband", "analyze", "denoise", "grain_estimate", "mc")
)
# ADR-0170: the docs job pins actions/setup-go and actionlint by shape, never by
# value. Renovate's github-actions manager bumps the setup-go digest and its
# `# vX.Y.Z` comment, and the regex manager for ci.yml bumps the actionlint tag,
# in ci.yml alone; a checker-held copy of either would turn every such bump red.
SETUP_GO_PIN = re.compile(
    r"^[ ]+(?:- )?uses: actions/setup-go@[0-9a-f]{40} # v\d+\.\d+\.\d+$", re.MULTILINE
)
ACTIONLINT_MODULE = "github.com/rhysd/actionlint"
ACTIONLINT_RUN = re.compile(
    r"^[ ]+run: go run github\.com/rhysd/actionlint/cmd/actionlint@(?P<tag>v\d+\.\d+\.\d+)$",
    re.MULTILINE,
)
CI_RELATIVE = ".github/workflows/ci.yml"
PYTHON_FLOOR_DOC = ROOT / "docs/development/build.md"
PYTHON_FLOOR_STEP_IDS = ("floor-py", "floor-py-scripts")
PYTHON_FLOOR_PATTERN = r"Python\s+(\d+\.\d+)\s+or\s+newer"
ACTIONLINT_RENOVATE_TEMPLATES = {
    "depNameTemplate": ACTIONLINT_MODULE,
    "datasourceTemplate": "go",
}
ACTIONLINT_GO_STEP = "- name: Set up Go for actionlint"
DOCS_PR_RENDER_STEP = "Changelog render owed at most 20 h on pull requests"
DOCS_PR_RENDER_IF = "if: github.event_name == 'pull_request'"
DOCS_PR_RENDER_COMMAND = "python3 -I scripts/release/check-changelog-staleness.py --pull-request --max-age-hours 20"
DOCS_PR_RENDER_ALLOWED_STEP_KEYS = frozenset({"name", "if", "run"})
DOCS_JOB_ALLOWED_KEYS = frozenset({"name", "runs-on", "timeout-minutes", "steps"})
# ADR-0251: top-level keys reach every job, the PR render step included
# (defaults: run: shell, env: GIT_DIR). Measured on ci.yml 2026-11-10.
CI_WORKFLOW_ALLOWED_TOP_KEYS = frozenset(
    {"name", "on", "permissions", "concurrency", "jobs"}
)
# #228: the hosted lavapipe lane (software Vulkan). It is functional evidence
# only. The Praetor hosted-gate draft step comes first (HISS-18), every later
# step carries the draft guard, and the lane keeps a bounded budget.
LAVAPIPE_JOB = "lavapipe"
LAVAPIPE_MAX_TIMEOUT_MINUTES = 45
LAVAPIPE_DRAFT_STEP = "- name: Stop on a draft pull request"
LAVAPIPE_DRAFT_GUARD = "if: github.event.pull_request.draft != true"
LAVAPIPE_PACKAGES = ("mesa-vulkan-drivers", "vulkan-tools", "vulkan-validationlayers")
LAVAPIPE_TOKENS = (
    "if: github.event.pull_request.draft == true",
    "KEEP_DIR=",
    "ffmpeg-patches/test/build-and-run.sh",
    "VK_DRIVER_FILES=",
    "echo \"PELORUS_VALIDATE=1\"",
    "ffmpeg-patches/test/vulkan-lavapipe-guard.sh --self-test --disable",
)
# Issue #466 review: a substring check accepts `echo <script>`, so each lane
# script must run as an executed command with exactly these arguments.
LAVAPIPE_COMMANDS = (
    "ffmpeg-patches/test/vulkan-lavapipe-filters.sh --self-test",
    "ffmpeg-patches/test/vulkan-lavapipe-report.sh --self-test",
    "ffmpeg-patches/test/vulkan-lavapipe-guard.sh",
    "ffmpeg-patches/test/vulkan-lavapipe-filters.sh",
    "ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak",
    "ffmpeg-patches/test/vulkan-format-matrix.sh",
    "ffmpeg-patches/test/vulkan-lavapipe-report.sh",
)
LAVAPIPE_FORBIDDEN = ("continue-on-error", "PELORUS_VALIDATE=0", "|| true")
# Issue #466: the CI soak runs the script's own SOAK_TABLE, frame counts and
# budgets. Any SOAK_ text in ci.yml (step, job or workflow env, a $GITHUB_ENV
# write, an inline assignment) could shrink it, so none is allowed.
SOAK_SETTING = "SOAK_"
# ADR-0185: every lane that replays or regenerates the stack fetches the shared
# FFmpeg fix series, so it needs cosign (the release.yml installer pin) and a
# token for gh attestation verify.
SERIES_WORKFLOW_TOKENS = (
    "uses: sigstore/cosign-installer@",
    "GH_TOKEN: ${{ github.token }}",
)
LAVAPIPE_TOKENS += SERIES_WORKFLOW_TOKENS
USES_LINE = re.compile(r"^\s+(?:- )?uses:\s*(\S+)", re.MULTILINE)
RENOVATE_CONFIG = ROOT / "renovate.json"
CHECKER_RELATIVE = "scripts/check-build-config.py"
GO_RENOVATE_TEMPLATES = {
    "depNameTemplate": "go",
    "datasourceTemplate": "golang-version",
}
RELEASE_TAG = re.compile(r"(?<![A-Za-z0-9_])n\d+\.\d+(?:\.\d+)?(?![A-Za-z0-9_])")
ACCEPTED_LIBPELORUS_LINK = re.compile(
    r"[A-Za-z0-9_*<>{}]+_(?:filter|bsf)_extralibs=libpelorus_extralibs"
)
LIBPELORUS_LINK_ERROR = "libpelorus_extralibs outside a per-filter assignment"
LIBPELORUS_LINK_FIX = (
    'assign it per filter: <name>_filter_extralibs="libpelorus_extralibs" '
    "(bitstream filter: <name>_bsf_extralibs)"
)
# Spellings of the retired global link that the guidance and generator checks must refuse.
GLOBAL_LINK_SPELLINGS = (
    ("single-line", "add_extralibs $libpelorus_extralibs"),
    ("Markdown wrap", "add_extralibs\n   $libpelorus_extralibs"),
    ("shell continuation", "add_extralibs \\\n    $libpelorus_extralibs"),
    ("two spaces", "add_extralibs  $libpelorus_extralibs"),
    ("tab", "add_extralibs\t$libpelorus_extralibs"),
    ("double-quoted", 'add_extralibs "$libpelorus_extralibs"'),
    ("single-quoted", "add_extralibs '$libpelorus_extralibs'"),
    ("braced", "add_extralibs ${libpelorus_extralibs}"),
    ("braced default", "add_extralibs ${libpelorus_extralibs:-}"),
    ("quoted command", '"add_extralibs" "$libpelorus_extralibs"'),
    ("continuation in token", 'add_extralibs "$libpelorus_extra\\\nlibs"'),
    ("CRLF continuation in token", 'add_extralibs "$libpelorus_extra\\\r\nlibs"'),
    ("split code span", "`add_extralibs` `$libpelorus_extralibs`"),
    ("escaped letter", 'add_extra\\libs "$libpelorus_extralibs"'),
    ("other argument first", "add_extralibs $other_extralibs $libpelorus_extralibs"),
    ("Markdown escaped underscore", "add\\_extralibs $libpelorus\\_extralibs"),
    ("code span in name", "add_extralibs `$libpelorus_`extralibs"),
    ("global variable", 'extralibs="libpelorus_extralibs"'),
    ("library-wide assignment", 'avfilter_extralibs="libpelorus_extralibs"'),
    ("program assignment", 'ffmpeg_extralibs="libpelorus_extralibs"'),
)
REFUSED_BY_DESIGN = (
    (
        "conditional expansion",
        "add_extralibs ${libpelorus_extralibs:+$other_extralibs}",
    ),
    ("split quoted name", 'add_extralibs "$libpelorus_extra"libs'),
    ("prose mention", "the $libpelorus_extralibs variable is assigned per filter"),
)
ACCEPTED_LINK_FORMS = (
    'pelorus_x_vulkan_filter_extralibs="libpelorus_extralibs"',
    '`pelorus_<name>_vulkan_filter_extralibs="libpelorus_extralibs"`',
    '*_filter_extralibs="libpelorus_extralibs"',
    'pelorus_fgs_bsf_extralibs="libpelorus_extralibs"',
    "return (f'{name}_filter_extralibs=\"libpelorus_extralibs\"\\n'",
    "add_extralibs $other_extralibs",
)
FORMAT_PATCH_CONFIG = (
    "format.mboxrd=false",
    "format.pretty=medium",
    "format.encodeEmailHeaders=true",
    "diff.orderFile=/dev/null",
)
GIT_AM_CONFIG = (
    "user.name=Pelorus-Replay",
    "user.email=replay@pelorus.invalid",
    "commit.gpgSign=false",
    "core.hooksPath=/dev/null",
    "diff.orderFile=/dev/null",
)
GIT_AM_CONFIG_PATTERN = r"\s+".join(
    rf"-c\s+{re.escape(setting)}" for setting in GIT_AM_CONFIG
)
# Anchored (re.MULTILINE) to the start of a line whose first token is `git`, so the
# canonical command inside a comment or after another word does not satisfy it (#65).
GIT_AM_COMMAND_PATTERN = (
    r'(?m)^[ \t]*git\s+-C\s+"\$WORKTREE"\s+'
    + GIT_AM_CONFIG_PATTERN
    + r"\s+am\s+--3way\s+--no-gpg-sign\s+--no-verify\s"
)
# Environment the replay scripts export so global/system Git configuration and
# GIT_COMMITTER_* never reach `git am` or the worktree checkout (#65).
GIT_HERMETIC_ENV_LINES = (
    "export GIT_CONFIG_GLOBAL=/dev/null",
    "export GIT_CONFIG_NOSYSTEM=1",
    "unset GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_COMMITTER_DATE",
)
FORMAT_PATCH_OPTIONS = (
    "--zero-commit",
    "--full-index",
    "--binary",
    "--default-prefix",
    "--find-renames=50%",
    "--diff-algorithm=myers",
    "--indent-heuristic",
    "--unified=3",
    "--inter-hunk-context=0",
    "--stat",
    "--stat-width=80",
    "--stat-name-width=60",
    "--stat-graph-width=20",
    "--no-ext-diff",
    "--no-textconv",
    "--no-signature",
    "--no-thread",
    "--no-cover-letter",
    "--numbered",
    "--suffix=.patch",
    "--subject-prefix=PATCH",
    "--no-signoff",
    "--no-base",
    "--no-attach",
    "--no-to",
    "--no-cc",
    "--no-add-header",
    "--no-from",
    "--no-force-in-body-from",
    "--no-notes",
    "--filename-max-length=64",
    "--start-number=1",
    "--quiet",
)


def parse_assignments(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse the deliberately tiny KEY=value format without executing it."""
    values: dict[str, str] = {}
    errors: list[str] = []

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=([^\s]+)", line)
        if match is None:
            errors.append(f"build-config.env:{line_number}: invalid assignment")
            continue
        key, value = match.groups()
        if key in values:
            errors.append(f"build-config.env:{line_number}: duplicate {key}")
            continue
        values[key] = value

    unknown = sorted(values.keys() - EXPECTED_KEYS)
    if unknown:
        errors.append(f"build-config.env: unexpected keys: {', '.join(unknown)}")
    missing = sorted(EXPECTED_KEYS - values.keys())
    if missing:
        errors.append(f"build-config.env: missing keys: {', '.join(missing)}")
    return values, errors


def validate_config(text: str) -> list[str]:
    """Validate both values and the contiguous layout Renovate extracts."""
    values, errors = parse_assignments(text)

    if RENOVATE_MARKER not in text.splitlines():
        errors.append("build-config.env: missing FFmpeg Renovate marker")
    if values.get("FFMPEG_REMOTE") != "https://github.com/FFmpeg/FFmpeg.git":
        errors.append("FFMPEG_REMOTE: expected the official FFmpeg GitHub remote")
    if not re.fullmatch(r"n\d+\.\d+(?:\.\d+)?", values.get("FFMPEG_TAG", "")):
        errors.append("FFMPEG_TAG: expected nMAJOR.MINOR or nMAJOR.MINOR.PATCH")
    if not re.fullmatch(r"[0-9a-f]{40}", values.get("FFMPEG_COMMIT", "")):
        errors.append("FFMPEG_COMMIT: expected a lowercase 40-hex commit")
    if values.get("FFMPEG_SERIES_REPO") != SERIES_REPO:
        errors.append(f"FFMPEG_SERIES_REPO: expected {SERIES_REPO}")
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:-rc\.\d+)?", values.get("FFMPEG_SERIES_TAG", "")):
        errors.append("FFMPEG_SERIES_TAG: expected vMAJOR.MINOR.PATCH or vMAJOR.MINOR.PATCH-rc.N")
    if not re.fullmatch(r"[0-9a-f]{40}", values.get("FFMPEG_SERIES_COMMIT", "")):
        errors.append("FFMPEG_SERIES_COMMIT: expected a lowercase 40-hex commit")
    if not re.fullmatch(r"[0-9a-f]{64}", values.get("FFMPEG_SERIES_SHA256", "")):
        errors.append("FFMPEG_SERIES_SHA256: expected a lowercase 64-hex sha256")
    if GO_RENOVATE_MARKER not in text.splitlines():
        errors.append("build-config.env: missing Go Renovate marker")
    if not re.fullmatch(r"\d+\.\d+\.\d+", values.get("GO_VERSION", "")):
        errors.append("GO_VERSION: expected MAJOR.MINOR.PATCH")

    if not errors:
        canonical = "\n".join(
            (RENOVATE_MARKER,)
            + tuple(f"{key}={values[key]}" for key in FFMPEG_KEYS)
            + (SERIES_COMMENT,)
            + tuple(f"{key}={values[key]}" for key in SERIES_KEYS)
            + (GO_RENOVATE_MARKER,)
            + tuple(f"{key}={values[key]}" for key in GO_KEYS)
            + ("",)
        )
        if text != canonical:
            errors.append(
                "build-config.env: assignments must remain in the canonical "
                "contiguous Renovate block, then the shared series block, "
                "then the Go block"
            )

    return errors


def read_tracked_text(path: Path) -> tuple[str, list[str]]:
    """Read a required tracked projection with a repository-relative diagnostic."""
    relative = path.relative_to(ROOT).as_posix()
    if not path.is_file():
        return "", [f"{relative}: missing"]
    try:
        return path.read_text(encoding="utf-8"), []
    except (OSError, UnicodeDecodeError) as error:
        return "", [f"{relative}: could not read: {error}"]


def validate_pin_projection_text(
    relative: str,
    source: str,
    tag: str,
    commit: str,
    require_commit: bool,
) -> list[str]:
    """Validate one present-tense projection of the authoritative FFmpeg pin."""
    errors: list[str] = []
    if tag not in source:
        errors.append(f"{relative}: missing configured FFmpeg tag {tag}")
    copied = sorted(set(RELEASE_TAG.findall(source)) - {tag})
    if copied:
        errors.append(
            f"{relative}: contains stale/currently unsupported FFmpeg tags: "
            f"{', '.join(copied)}"
        )
    if require_commit and commit not in source:
        errors.append(f"{relative}: missing configured FFmpeg commit {commit}")
    return errors


def libpelorus_link_violations(text: str) -> list[str]:
    """Allow-list per-component assignments; report every other occurrence.

    Shell drops quotes and backslashes before splitting words; Markdown adds
    backticks and backslash escapes. Remove backslash-newlines first, then
    remaining backslashes and quote marks, preserving whitespace for matching.
    Refuse by design: ${libpelorus_extralibs:+$other_extralibs},
    "$libpelorus_extra"libs, and prose such as "the $libpelorus_extralibs
    variable is assigned per filter"; guidance spells the assignment instead.
    Limit: indirection such as add_extralibs $pelorus_x_vulkan_filter_extralibs
    is not tracked. A trailing \\n escape in generated assignments is allowed.
    """
    normalised = re.sub(r"\\\r?\n", "", text)
    for mark in ("\\", "'", '"', "`"):
        normalised = normalised.replace(mark, "")
    accepted = {
        match.end() - len("libpelorus_extralibs")
        for match in ACCEPTED_LIBPELORUS_LINK.finditer(normalised)
    }
    return [
        " ".join(normalised[max(0, match.start() - 40) : match.end()].split())
        for match in re.finditer("libpelorus_extralibs", normalised)
        if match.start() not in accepted
    ]


def _libpelorus_link_errors(relative: str, text: str) -> list[str]:
    """Share the first violation's diagnostic and repair across text validators."""
    violations = libpelorus_link_violations(text)
    if not violations:
        return []
    return [
        f"{relative}: {LIBPELORUS_LINK_ERROR} near {violations[0]!r}; "
        f"{LIBPELORUS_LINK_FIX}"
    ]


def validate_guidance_text(
    relative: str, source: str, require_command: bool, *, require_link: bool = False
) -> list[str]:
    """Reject retired command, shader, and configure models from live guidance."""
    errors: list[str] = []
    forbidden = (
        "/home/kilian/dev/ffmpeg",
        "BASE_TAG=",
        "n8.1.1",
        "n9.0.1",
        "spirv_library",
        "filter's inline GLSL",
        "mirrored inline",
    )
    collapsed = " ".join(source.split())
    for token in forbidden:
        if token in collapsed:
            errors.append(f"{relative}: contains obsolete guidance {token}")
    errors.extend(_libpelorus_link_errors(relative, source))
    if require_command and "FFMPEG_REPO=/absolute/path" not in source:
        errors.append(f"{relative}: missing explicit FFMPEG_REPO command")
    if require_link and '_filter_extralibs="libpelorus_extralibs"' not in source:
        errors.append(f"{relative}: missing per-filter libpelorus_extralibs guidance")
    return errors


def validate_operational_guidance() -> list[str]:
    """Check each operational guidance file for retired and missing configure models."""
    errors: list[str] = []
    for path in dict.fromkeys((*OPERATIONAL_GUIDANCE, *LINK_GUIDANCE)):
        relative = path.relative_to(ROOT).as_posix()
        source, read_errors = read_tracked_text(path)
        errors.extend(read_errors)
        if read_errors:
            continue
        errors.extend(
            validate_guidance_text(
                relative,
                source,
                path in EXPLICIT_COMMAND_GUIDANCE,
                require_link=path in LINK_GUIDANCE,
            )
        )
    return errors


def validate_current_surfaces(values: dict[str, str]) -> list[str]:
    """Keep current documentation and agent guidance projected from authority."""
    errors: list[str] = []
    tag = values.get("FFMPEG_TAG", "")
    commit = values.get("FFMPEG_COMMIT", "")

    for path in PIN_PROJECTIONS:
        relative = path.relative_to(ROOT).as_posix()
        source, read_errors = read_tracked_text(path)
        errors.extend(read_errors)
        if read_errors:
            continue
        errors.extend(
            validate_pin_projection_text(
                relative,
                source,
                tag,
                commit,
                path in PIN_DIGEST_PROJECTIONS,
            )
        )

    errors.extend(validate_operational_guidance())

    for path in LIBPELORUS_FLOOR_INPUTS:
        relative = path.relative_to(ROOT).as_posix()
        source, read_errors = read_tracked_text(path)
        errors.extend(read_errors)
        if read_errors:
            continue
        if "Requires libpelorus >= 0.2.0" not in source:
            errors.append(f"{relative}: libpelorus compatibility floor drifted")
        if "Requires libpelorus >= 0.1.0" in source:
            errors.append(f"{relative}: retains obsolete libpelorus floor")

    meson, meson_errors = read_tracked_text(ROOT / "meson.build")
    errors.extend(meson_errors)
    version_match = re.search(r"^\s*version:\s*'([^']+)'", meson, re.MULTILINE)
    if version_match is None:
        errors.append("meson.build: project version not found")
    else:
        release = f"v{version_match.group(1)}"
        for path in (ROOT / "README.md", ROOT / "AGENTS.md"):
            relative = path.relative_to(ROOT).as_posix()
            source, read_errors = read_tracked_text(path)
            errors.extend(read_errors)
            if not read_errors and release not in source:
                errors.append(f"{relative}: current project release must be {release}")
    return errors


def run_fixture_commands(
    context: str, commands: tuple[tuple[str, ...], ...]
) -> list[str]:
    """Run fixture setup without leaking subprocess exceptions from the validator."""
    for command in commands:
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return [f"{context}: could not run {shlex.join(command)}: {error}"]
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            suffix = f": {detail[-1]}" if detail else ""
            return [
                f"{context}: command failed ({result.returncode}): "
                f"{shlex.join(command)}{suffix}"
            ]
    return []


def fixture_commit(repo: str, message: str) -> tuple[str, ...]:
    """Build a synthetic commit command isolated from user signing and hooks."""
    return (
        "git",
        "-C",
        repo,
        "-c",
        "user.name=Pelorus test",
        "-c",
        "user.email=test@pelorus.invalid",
        "-c",
        "commit.gpgSign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "diff.orderFile=/dev/null",
        "commit",
        "--no-gpg-sign",
        "--no-verify",
        "--allow-empty",
        "-qm",
        message,
    )


def validator_regressions() -> list[str]:
    """Exercise layouts that parse as shell assignments but break Renovate."""
    canonical = "\n".join(
        (
            RENOVATE_MARKER,
            "FFMPEG_REMOTE=https://github.com/FFmpeg/FFmpeg.git",
            "FFMPEG_TAG=n1.2.3",
            f"FFMPEG_COMMIT={'a' * 40}",
            SERIES_COMMENT,
            f"FFMPEG_SERIES_REPO={SERIES_REPO}",
            "FFMPEG_SERIES_TAG=v0.1.0-rc.1",
            f"FFMPEG_SERIES_COMMIT={'b' * 40}",
            f"FFMPEG_SERIES_SHA256={'c' * 64}",
            GO_RENOVATE_MARKER,
            "GO_VERSION=1.2.3",
            "",
        )
    )
    cases = {
        "reordered": canonical.replace(
            "FFMPEG_REMOTE=https://github.com/FFmpeg/FFmpeg.git\nFFMPEG_TAG=n1.2.3",
            "FFMPEG_TAG=n1.2.3\nFFMPEG_REMOTE=https://github.com/FFmpeg/FFmpeg.git",
        ),
        "indented": canonical.replace("FFMPEG_TAG=", " FFMPEG_TAG="),
        "blank-separated": canonical.replace("FFMPEG_TAG=", "\nFFMPEG_TAG="),
        # ADR-0185: the series pin is complete, well formed and after the FFmpeg block.
        "series pin without sha256": canonical.replace(f"FFMPEG_SERIES_SHA256={'c' * 64}\n", ""),
        "short series sha256": canonical.replace("c" * 64, "c" * 63),
        "series commit abbreviated": canonical.replace("b" * 40, "b" * 12),
        "series from another repository": canonical.replace(SERIES_REPO, "someone/ffmpeg-patches"),
        "series tag without v": canonical.replace("=v0.1.0-rc.1", "=0.1.0-rc.1"),
        "series block inside the Renovate block": canonical.replace(
            f"FFMPEG_COMMIT={'a' * 40}\n{SERIES_COMMENT}\n", f"{SERIES_COMMENT}\n"
        ).replace(f"FFMPEG_SERIES_SHA256={'c' * 64}\n", f"FFMPEG_SERIES_SHA256={'c' * 64}\nFFMPEG_COMMIT={'a' * 40}\n"),
        "series block without its comment": canonical.replace(SERIES_COMMENT + "\n", ""),
        "go block without marker": canonical.replace(GO_RENOVATE_MARKER + "\n", ""),
        "missing GO_VERSION": canonical.replace("GO_VERSION=1.2.3\n", ""),
        "malformed GO_VERSION": canonical.replace("GO_VERSION=1.2.3", "GO_VERSION=v1.2.3"),
    }
    failures = []
    if validate_config(canonical):
        failures.append("validator regression: canonical example was rejected")
    for name, text in cases.items():
        if not validate_config(text):
            failures.append(f"validator regression: {name} layout was accepted")
    return failures


def _consumer_generator_tag_and_cleanup_regressions(
    source: str, relative: str
) -> list[str]:
    failures: list[str] = []
    tag_ref = '"refs/tags/${FFMPEG_TAG}^{commit}"'
    ambiguous_ref = '"${FFMPEG_TAG}^{commit}"'
    ambiguous = source.replace(tag_ref, ambiguous_ref)
    if not any(
        "fully-qualified FFmpeg tag ref" in error
        for error in validate_consumer_text(relative, ambiguous)
    ):
        failures.append(
            "consumer regression: a same-named branch can satisfy the tag check"
        )

    unsafe_cleanup = "\n".join(
        (
            source,
            'git -C "$FFMPEG_REPO" worktree remove --force "$WORKTREE"',
            "",
        )
    )
    if not any(
        "must not remove caller-selected WORKTREE" in error
        for error in validate_consumer_text(relative, unsafe_cleanup)
    ):
        failures.append(
            "consumer regression: force-removal of caller WORKTREE was accepted"
        )

    non_force_owned_cleanup = source.replace(
        'worktree remove --force "$OWNED_WORKTREE"',
        'worktree remove "$OWNED_WORKTREE"',
        1,
    )
    if non_force_owned_cleanup == source:
        failures.append(
            "consumer regression: owned cleanup mutation did not change fixture"
        )
    elif not any(
        "cleanup must force-remove invocation-owned failure residue" in error
        for error in validate_consumer_text(relative, non_force_owned_cleanup)
    ):
        failures.append("consumer regression: non-force owned cleanup was accepted")
    return failures


def _consumer_generator_path_regressions(source: str, relative: str) -> list[str]:
    failures: list[str] = []
    path_mutations = {
        "relative FFMPEG_REPO": source.replace(
            'FFMPEG_REPO="$(canonicalize_existing_dir "$FFMPEG_REPO")"',
            'FFMPEG_REPO="$FFMPEG_REPO"',
            1,
        ),
        "relative WORKTREE": source.replace(
            'WORKTREE="$(canonicalize_new_path "$WORKTREE")"',
            'WORKTREE="$WORKTREE"',
            1,
        ),
    }
    for name, unsafe_source in path_mutations.items():
        if unsafe_source == source:
            failures.append(
                f"consumer regression: {name} mutation did not change fixture"
            )
        elif not any(
            "must canonicalize caller paths before use" in error
            for error in validate_consumer_text(relative, unsafe_source)
        ):
            failures.append(f"consumer regression: {name} was accepted")
    return failures


def _consumer_generator_worktree_hook_regressions(
    source: str, relative: str
) -> list[str]:
    failures: list[str] = []
    hookful_worktree = source.replace(
        'git -C "$FFMPEG_REPO" -c core.hooksPath=/dev/null \\\n'
        '    worktree add --no-checkout --detach "$WORKTREE" "$FFMPEG_COMMIT"',
        'git -C "$FFMPEG_REPO" \\\n'
        '    worktree add --no-checkout --detach "$WORKTREE" "$FFMPEG_COMMIT"',
        1,
    )
    if hookful_worktree == source:
        failures.append(
            "consumer regression: hookful worktree mutation changed nothing"
        )
    elif not any(
        "worktree creation must disable Git hooks" in error
        for error in validate_consumer_text(relative, hookful_worktree)
    ):
        failures.append("consumer regression: hookful worktree creation was accepted")

    eager_checkout = source.replace("--no-checkout ", "", 1)
    if eager_checkout == source:
        failures.append("consumer regression: eager checkout mutation changed nothing")
    elif not any(
        "worktree creation must defer checkout" in error
        for error in validate_consumer_text(relative, eager_checkout)
    ):
        failures.append("consumer regression: eager worktree checkout was accepted")

    hookful_checkout = source.replace(
        'git -C "$WORKTREE" -c core.hooksPath=/dev/null \\\n'
        '    checkout --force --detach "$FFMPEG_COMMIT"',
        'git -C "$WORKTREE" \\\n' '    checkout --force --detach "$FFMPEG_COMMIT"',
        1,
    )
    if hookful_checkout == source:
        failures.append(
            "consumer regression: hookful checkout mutation changed nothing"
        )
    elif not any(
        "deferred checkout must disable Git hooks" in error
        for error in validate_consumer_text(relative, hookful_checkout)
    ):
        failures.append("consumer regression: hookful deferred checkout was accepted")
    return failures


def _consumer_generator_format_regressions(source: str) -> list[str]:
    failures: list[str] = []
    non_hermetic_format = source.replace("--no-signature", "", 1)
    if non_hermetic_format == source:
        failures.append("consumer regression: format mutation did not change fixture")
    elif not any(
        "format-patch invocation must neutralize Git configuration" in error
        for error in validate_generator_text(non_hermetic_format)
    ):
        failures.append("consumer regression: configured format signature was accepted")
    unsigned_commit = source.replace("commit_patch ", "git commit ", 1)
    if unsigned_commit == source:
        failures.append("consumer regression: commit mutation did not change fixture")
    elif not any(
        "synthetic commits must disable signing and hooks" in error
        for error in validate_generator_text(unsigned_commit)
    ):
        failures.append(
            "consumer regression: policy-dependent synthetic commit accepted"
        )
    return failures


def _consumer_replay_am_and_trap_regressions(
    replay: str, replay_relative: str
) -> list[str]:
    failures: list[str] = []
    parent_chdir = replay.replace("configure_ffmpeg() (", "configure_ffmpeg() {", 1)
    if not any(
        "configure must run in a subshell" in error
        for error in validate_replay_text(parent_chdir)
    ):
        failures.append("consumer regression: parent-shell configure cd was accepted")
    late_trap = replay.replace("trap cleanup EXIT\n", "", 1).replace(
        'mkdir "$LOG_DIR"\n', 'mkdir "$LOG_DIR"\ntrap cleanup EXIT\n', 1
    )
    if not any(
        "cleanup trap must precede fallible setup" in error
        for error in validate_consumer_text(replay_relative, late_trap)
    ):
        failures.append(
            "consumer regression: cleanup trap installed after mkdir was accepted"
        )
    hookful_am = replay.replace("            -c core.hooksPath=/dev/null \\\n", "", 1)
    if hookful_am == replay:
        failures.append("consumer regression: hookful git-am mutation changed nothing")
    elif not any(
        "git am must neutralize Git configuration" in error
        for error in validate_replay_text(hookful_am)
    ):
        failures.append("consumer regression: hookful git am was accepted")
    return failures


def _consumer_replay_identity_regressions(replay: str) -> list[str]:
    failures: list[str] = []
    mutations = {
        "identityless git am": replay.replace(
            "            -c user.name=Pelorus-Replay \\\n"
            "            -c user.email=replay@pelorus.invalid \\\n",
            "",
            1,
        ),
        "signing git am": replay.replace(
            "am --3way --no-gpg-sign --no-verify", "am --3way --no-verify", 1
        ),
        "verifying git am": replay.replace(
            "am --3way --no-gpg-sign --no-verify", "am --3way --no-gpg-sign", 1
        ),
    }
    for name, mutated in mutations.items():
        if mutated == replay:
            failures.append(f"consumer regression: {name} mutation changed nothing")
        elif not any(
            "git am must neutralize Git configuration" in error
            for error in validate_replay_text(mutated)
        ):
            failures.append(f"consumer regression: {name} was accepted")
    return failures


def hermetic_and_anchor_mutations(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of a replay script that the hermetic/anchored checks must refuse.

    Maps a case name to (mutated source, expected error fragment).
    """
    # Locate the multi-line command in the raw text (continuations intact).
    am_start = re.search(
        r'(?m)^[ \t]*git[ \t]+-C[ \t]+"\$WORKTREE"[ \t]*\\\n'
        r"(?:[ \t]*-c [^\n]*\\\n)+[ \t]*am [^\n]*$",
        source,
    )
    cases: dict[str, tuple[str, str]] = {}
    if am_start is not None:
        am_end = am_start.end()
        command = source[am_start.start() : am_end]
        # Negative: the canonical command survives only inside a comment.
        # A single comment line, as a maintainer would paste it, defeats an
        # unanchored search; the command itself is gone from the script.
        joined = " ".join(
            line.strip().removesuffix("\\").strip() for line in command.split("\n")
        )
        commented = f"# {joined}\n"
        cases["am only in a comment"] = (
            source[: am_start.start()] + commented + source[am_end + 1 :],
            "git am must neutralize Git configuration",
        )
        # Negative: the command follows another word, so it is not a command start.
        cases["am after another word"] = (
            source[: am_start.start()] + "echo " + source[am_start.start() :],
            "git am must neutralize Git configuration",
        )
    for line in GIT_HERMETIC_ENV_LINES:
        cases[f"missing {line.split()[1]}"] = (
            source.replace(line + "\n", "", 1),
            "must run git hermetically",
        )
        cases[f"commented {line.split()[1]}"] = (
            source.replace(line + "\n", "# " + line + "\n", 1),
            "must run git hermetically",
        )
    # Boundary: the exports exist but only after the first git am.
    exports = "".join(line + "\n" for line in GIT_HERMETIC_ENV_LINES)
    if exports in source:
        cases["exports after am"] = (
            source.replace(exports, "", 1) + "\n" + exports,
            "must precede the first git am",
        )
    return cases


def _hermetic_regressions(label: str, source: str, validate) -> list[str]:
    failures: list[str] = []
    cases = hermetic_and_anchor_mutations(source)
    if len(cases) < 2 + 2 * len(GIT_HERMETIC_ENV_LINES):
        failures.append(f"{label} regression: hermetic mutations were not generated")
    for name, (mutated, expected) in cases.items():
        if mutated == source:
            failures.append(f"{label} regression: {name} mutation changed nothing")
        elif not any(expected in error for error in validate(mutated)):
            failures.append(f"{label} regression: {name} was accepted")
    return failures


def _consumer_replay_sdk_and_query_regressions(replay: str) -> list[str]:
    failures: list[str] = []
    missing_optional_sdk = replay.replace(
        "configure_extra+=(--enable-libsvtav1)",
        "configure_extra+=(--encoder-sdk-removed)",
        1,
    )
    if missing_optional_sdk == replay:
        failures.append(
            "consumer regression: optional SDK mutation did not change fixture"
        )
    elif not any(
        "must compile SVT-AV1 consumers when available" in error
        for error in validate_replay_text(missing_optional_sdk)
    ):
        failures.append("consumer regression: missing optional SDK gate was accepted")

    missing_static_query = replay.replace(
        "pkg-config --static --libs libavfilter",
        "pkg-config --libs libavfilter",
        1,
    )
    if missing_static_query == replay:
        failures.append(
            "consumer regression: static pkg-config mutation did not change fixture"
        )
    elif not any(
        "must query libavfilter's static link closure" in error
        for error in validate_replay_text(missing_static_query)
    ):
        failures.append(
            "consumer regression: non-static libavfilter query was accepted"
        )

    missing_export_contract = replay.replace("vulkan-export-contract.c", "")
    if missing_export_contract == replay:
        failures.append(
            "consumer regression: export contract mutation did not change fixture"
        )
    elif not any(
        "must run the Vulkan export contract test" in error
        for error in validate_replay_text(missing_export_contract)
    ):
        failures.append(
            "consumer regression: replay without the export contract test was accepted"
        )
    return failures


def _libpelorus_link_regressions(
    source: str, validate: Callable[[str], list[str]], label: str
) -> list[str]:
    """Exercise shared refused and accepted forms through either text validator."""
    failures: list[str] = []
    for name, link in (*GLOBAL_LINK_SPELLINGS, *REFUSED_BY_DESIGN):
        if not any(
            LIBPELORUS_LINK_ERROR in error for error in validate(source + f"\n{link}\n")
        ):
            failures.append(f"{label}: libpelorus link {name} was accepted")
    for accepted in ACCEPTED_LINK_FORMS:
        if any(
            LIBPELORUS_LINK_ERROR in error
            for error in validate(source + f"\n{accepted}\n")
        ):
            failures.append(
                f"{label}: accepted libpelorus text was rejected: {accepted}"
            )
    return failures


def _consumer_generator_packaging_regressions(source: str) -> list[str]:
    failures: list[str] = []
    missing_filter_closure = source.replace(
        '_filter_extralibs="libpelorus_extralibs"',
        '_filter_extralibs="static-closure-removed"',
    )
    if missing_filter_closure == source:
        failures.append(
            "consumer regression: filter closure mutation did not change fixture"
        )
    elif not any(
        "must assign libpelorus_extralibs to consuming filters" in error
        for error in validate_generator_text(missing_filter_closure)
    ):
        failures.append("consumer regression: missing filter closure was accepted")

    missing_pkg_probe = source.replace(
        "&& require_pkg_config libpelorus", "&& static-probe-removed"
    )
    if missing_pkg_probe == source:
        failures.append(
            "consumer regression: guarded pkg-config mutation changed nothing"
        )
    elif not any(
        "must retain the guarded libpelorus pkg-config probe" in error
        for error in validate_generator_text(missing_pkg_probe)
    ):
        failures.append("consumer regression: missing libpelorus probe was accepted")

    failures.extend(
        _libpelorus_link_regressions(
            source, validate_generator_text, "consumer regression"
        )
    )

    unknown_filter_dep = source.replace(
        'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"',
        'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler libpelorus"',
        1,
    )
    if unknown_filter_dep == source:
        failures.append(
            "consumer regression: unknown filter dep mutation changed nothing"
        )
    elif not any(
        "must not put libpelorus in filter dependencies" in error
        for error in validate_generator_text(unknown_filter_dep)
    ):
        failures.append("consumer regression: unknown libpelorus dep was accepted")
    return failures


def _abi_upgrade_hermetic_cases(source: str) -> dict[str, tuple[str, str]]:
    """Planted mutations for scripts/test-abi-upgrade.sh hermetic Git checks."""
    exports = "".join(line + "\n" for line in GIT_HERMETIC_ENV_LINES)
    return {
        "missing GIT_CONFIG_GLOBAL": (
            source.replace("export GIT_CONFIG_GLOBAL=/dev/null\n", "", 1),
            "must run git hermetically",
        ),
        "exports after worktree": (
            source.replace(exports, "", 1) + "\n" + exports,
            "must precede the first git worktree command",
        ),
        "unisolated worktree remove": (
            re.sub(
                r'env -u GIT_DIR[^\n]*(?:\\\n[^\n]*)*worktree remove --force "\$OLD_TREE"',
                'git -C "$REPO_ROOT" worktree remove --force "$OLD_TREE"',
                source,
                count=1,
            ),
            "git worktree command must isolate GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE",
        ),
        "unisolated worktree add": (
            re.sub(
                r'env -u GIT_DIR[^\n]*(?:\\\n[^\n]*)*worktree add --detach "\$OLD_TREE" "\$OLD_REF"',
                'git -C "$REPO_ROOT" worktree add --detach "$OLD_TREE" "$OLD_REF"',
                source,
                count=1,
            ),
            "git worktree command must isolate GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE",
        ),
    }


def _abi_upgrade_hermetic_regressions() -> list[str]:
    """Prove validate_abi_upgrade_text rejects non-hermetic worktree calls."""
    if not ABI_UPGRADE_TEST.is_file():
        return ["abi-upgrade regression: scripts/test-abi-upgrade.sh is missing"]
    source = ABI_UPGRADE_TEST.read_text(encoding="utf-8")
    failures: list[str] = []
    if validate_abi_upgrade_text(source):
        failures.append("abi-upgrade regression: shipped script was rejected")
    for name, (mutated, expected) in _abi_upgrade_hermetic_cases(source).items():
        if mutated == source:
            failures.append(f"abi-upgrade regression: {name} mutation changed nothing")
        elif not any(expected in err for err in validate_abi_upgrade_text(mutated)):
            failures.append(f"abi-upgrade regression: {name} was accepted")
    return failures


def consumer_validator_regressions() -> list[str]:
    """Exercise unsafe consumer patterns that previously escaped the gate."""
    relative = "ffmpeg-patches/generate.sh"
    source = CONSUMERS[0].read_text(encoding="utf-8")
    replay_relative = "ffmpeg-patches/test/build-and-run.sh"
    replay = CONSUMERS[1].read_text(encoding="utf-8")

    failures: list[str] = []
    failures.extend(_consumer_generator_tag_and_cleanup_regressions(source, relative))
    failures.extend(_consumer_generator_path_regressions(source, relative))
    failures.extend(_consumer_generator_worktree_hook_regressions(source, relative))
    failures.extend(_consumer_generator_format_regressions(source))
    failures.extend(_consumer_generator_packaging_regressions(source))
    failures.extend(_consumer_replay_am_and_trap_regressions(replay, replay_relative))
    failures.extend(_consumer_replay_identity_regressions(replay))
    failures.extend(_consumer_replay_sdk_and_query_regressions(replay))
    failures.extend(_consumer_replay_keep_regressions(replay))
    failures.extend(_hermetic_regressions("replay", replay, validate_replay_text))
    failures.extend(_hermetic_regressions("generator", source, validate_generator_text))
    failures.extend(_series_first_regressions(source, replay))
    failures.extend(_abi_upgrade_hermetic_regressions())
    return failures


def _series_first_regressions(source: str, replay: str) -> list[str]:
    """ADR-0185: the generator and the replay cannot skip or reorder the shared series."""
    series_loop = 'done < "$SERIES_DIR/series.txt"'
    pelorus_add = 'PATCHES+=("$PATCHDIR/$patch")'
    series_add = 'PATCHES+=("$SERIES_DIR/patches/$patch")'
    swapped = (
        replay.replace(series_add, "SWAP", 1).replace(pelorus_add, series_add, 1).replace("SWAP", pelorus_add, 1)
    )
    generator_cases = {
        "generator range from the FFmpeg base": (
            source.replace('"${SERIES_TIP}..HEAD"', '"${FFMPEG_COMMIT}..HEAD"', 1),
            "format-patch range must start at the shared series tip",
        ),
        "generator without the series fetch": (
            source.replace(SERIES_FETCH, '"$ROOT/scripts/other.sh"', 1),
            "must fetch and verify the shared FFmpeg fix series",
        ),
        "generator without the series patches": (
            source.replace(series_loop, 'done < "$HERE/series.txt"', 1),
            "must apply the verified shared series in its series.txt order",
        ),
        "generator records the tip after a Pelorus commit": (
            source.replace(SERIES_TIP_ASSIGN + "\n", "", 1).replace(
                "# Pelorus libavcodec edit (NOT a filter): make NVENC honor ROI",
                SERIES_TIP_ASSIGN + "\n# Pelorus libavcodec edit (NOT a filter): make NVENC honor ROI",
                1,
            ),
            "record SERIES_TIP before the first Pelorus commit",
        ),
    }
    replay_cases = {
        "replay without the series fetch": (
            replay.replace(SERIES_FETCH, '"$ROOT/scripts/other.sh"', 1),
            "must fetch and verify the shared FFmpeg fix series",
        ),
        "replay applies the series after the Pelorus stack": (
            swapped,
            "must apply the shared FFmpeg fix series before the Pelorus stack",
        ),
    }
    failures: list[str] = []
    for label, cases, validate, original in (
        ("generator", generator_cases, validate_generator_text, source),
        ("replay", replay_cases, validate_replay_text, replay),
    ):
        for name, (mutated, expected) in cases.items():
            if mutated == original:
                failures.append(f"consumer regression: {name} mutation changed nothing")
            elif not any(expected in error for error in validate(mutated)):
                failures.append(f"consumer regression: {name} was accepted")
    if validate_generator_text(source) or validate_replay_text(replay):
        failures.append("consumer regression: the shipped generator or replay is rejected")
    return failures


def _consumer_replay_keep_regressions(replay: str) -> list[str]:
    mutated = replay.replace("KEEP_DIR", "KEEP_REMOVED")
    if mutated == replay:
        return ["consumer regression: KEEP_DIR mutation did not change fixture"]
    if not any(
        "must keep the linked binary for the lavapipe lane" in error
        for error in validate_replay_text(mutated)
    ):
        return ["consumer regression: replay without KEEP_DIR was accepted"]
    untidied = replay.replace("tidy-ffmpeg-tree.sh", "tidy-removed.sh")
    if untidied == replay:
        return [
            "consumer regression: tidy-ffmpeg-tree.sh mutation did not change fixture"
        ]
    if not any(
        "must run the FFmpeg-tree clang-tidy lane" in error
        for error in validate_replay_text(untidied)
    ):
        return [
            "consumer regression: replay without tidy-ffmpeg-tree.sh was accepted"
        ]
    return []


def static_consumer_validator_regressions() -> list[str]:
    """Prove the external smoke keeps a real Pelorus filter lookup."""
    source = STATIC_AVFILTER_CONSUMER.read_text(encoding="utf-8")
    mutated = source.replace(
        'avfilter_get_by_name("pelorus_scenecut")', "avfilter_version()", 1
    )
    if mutated == source:
        return ["static consumer regression: lookup mutation changed nothing"]
    if not any(
        "must resolve a Pelorus filter through libavfilter" in error
        for error in validate_static_consumer_text(mutated)
    ):
        return ["static consumer regression: missing filter lookup was accepted"]
    return []


LIBAOM_MAP_ALLOC = re.compile(
    r"(?P<free>^\+[ \t]*av_freep\(&ctx->pelorus_roi_seg_map\);[ \t]*\n)?"
    r"^\+[ \t]*ctx->pelorus_roi_seg_map[ \t]*=[ \t]*(?:\n\+[ \t]*)?av_calloc\(",
    re.MULTILINE,
)


def validate_libaom_roi_patch_text(relative: str, source: str) -> list[str]:
    """Require a release immediately before every added ROI map allocation."""
    allocations = list(LIBAOM_MAP_ALLOC.finditer(source))
    if not allocations:
        return [f"{relative}: missing pelorus_roi_seg_map allocation"]
    if any(not match["free"] for match in allocations):
        return [f"{relative}: av_freep must precede pelorus_roi_seg_map allocation"]
    return []


def libaom_roi_patch_validator_regression() -> list[str]:
    """Remove only the reconfiguration release, leaving aom_free intact."""
    source = LIBAOM_ROI_PATCH.read_text(encoding="utf-8")
    match = LIBAOM_MAP_ALLOC.search(source)
    if not match or not match["free"]:
        return ["libaom regression: no release to remove"]
    mutated = source[: match.start()] + source[match.end("free") :]
    errors = validate_libaom_roi_patch_text(LIBAOM_ROI_PATCH.name, mutated)
    if not any("av_freep must precede" in error for error in errors):
        return ["libaom regression: leaked ROI map was accepted"]
    return []


def validate_svtav1_roi_patch_text(source: str) -> list[str]:
    """Keep the SVT-AV1 boolean assignment portable across supported SDKs."""
    if "enable_roi_map = 1;" not in source or "enable_roi_map = true;" in source:
        return [
            "ffmpeg-patches/files/svtav1-pelorus-roi.patch: enable_roi_map must "
            "use an SDK-neutral integer boolean"
        ]
    return []


def svtav1_roi_patch_validator_regression() -> list[str]:
    """Prove the Ubuntu 26.04 SVT-AV1 2.x boolean spelling is required."""
    source = SVTAV1_ROI_PATCH.read_text(encoding="utf-8")
    mutated = source.replace("enable_roi_map = 1;", "enable_roi_map = true;", 1)
    if mutated == source:
        return ["SVT-AV1 regression: boolean mutation changed nothing"]
    if not validate_svtav1_roi_patch_text(mutated):
        return ["SVT-AV1 regression: SDK-dependent true token was accepted"]
    return []


def qsv_validator_regressions() -> list[str]:
    """Prove the focused QSV gate cannot bypass the shared pin or Git policy."""
    source = QSV_REPLAY.read_text(encoding="utf-8")
    cases = {
        "copied tag": (
            source + "\n# n1.2.3\n",
            "contains copied FFmpeg tag",
        ),
        "missing pin authority": (
            source.replace('source "$ROOT/build-config.env"', "", 1),
            "must source root build-config.env",
        ),
        "hookful worktree": (
            source.replace(
                'git -C "$FFMPEG_REPO" -c core.hooksPath=/dev/null \\\n'
                "    worktree add --no-checkout --detach",
                'git -C "$FFMPEG_REPO" \\\n' "    worktree add --no-checkout --detach",
                1,
            ),
            "worktree creation must be pinned and hook-neutral",
        ),
        "implicit checkout": (
            source.replace("--no-checkout ", "", 1),
            "worktree creation must be pinned and hook-neutral",
        ),
        "implicit committer": (
            source.replace("        -c user.name=Pelorus-Replay \\\n", "", 1),
            "git am must neutralize Git configuration",
        ),
        "no shared series": (
            source.replace(SERIES_FETCH, '"$ROOT/scripts/other.sh"', 1),
            "must fetch and verify the shared FFmpeg fix series",
        ),
        "shared series after the Pelorus patches": (
            source.replace('PATCHES+=("$SERIES_DIR/patches/$patch")', "SWAP", 1)
            .replace('PATCHES+=("$PATCHDIR/$patch")', 'PATCHES+=("$SERIES_DIR/patches/$patch")', 1)
            .replace("SWAP", 'PATCHES+=("$PATCHDIR/$patch")', 1),
            "must apply the shared FFmpeg fix series before the Pelorus stack",
        ),
    }
    failures: list[str] = []
    for name, (mutated, expected) in cases.items():
        if mutated == source:
            failures.append(f"QSV regression: {name} mutation changed nothing")
            continue
        errors = validate_qsv_replay_text(mutated)
        if not any(expected in error for error in errors):
            failures.append(f"QSV regression: {name} was accepted")
    failures.extend(_hermetic_regressions("QSV", source, validate_qsv_replay_text))
    return failures


def surface_validator_regressions() -> list[str]:
    """Prove current guidance cannot retain a copied pin or retired model."""
    values, parse_errors = parse_assignments(CONFIG.read_text(encoding="utf-8"))
    if parse_errors:
        return ["surface regression: canonical build-config.env did not parse"]
    tag = values["FFMPEG_TAG"]
    commit = values["FFMPEG_COMMIT"]
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    stale_tag = readme.replace(tag, "n1.2.3")
    if not any(
        "missing configured FFmpeg tag" in error
        for error in validate_pin_projection_text(
            "README.md", stale_tag, tag, commit, False
        )
    ):
        return ["surface regression: stale README pin was accepted"]

    path = ROOT / ".claude" / "skills" / "ffmpeg-apply-patches" / "SKILL.md"
    skill = path.read_text(encoding="utf-8")
    retired = skill + '\n`*_filter_deps="vulkan spirv_library"`\n'
    if not any(
        "contains obsolete guidance spirv_library" in error
        for error in validate_guidance_text(
            path.relative_to(ROOT).as_posix(), retired, True
        )
    ):
        return ["surface regression: retired shader dependency was accepted"]
    wrapped = skill + "\nthe filter's\ninline GLSL\n"
    if not any(
        "contains obsolete guidance filter's inline GLSL" in error
        for error in validate_guidance_text(
            path.relative_to(ROOT).as_posix(), wrapped, True
        )
    ):
        return ["surface regression: wrapped inline GLSL guidance was accepted"]
    return link_guidance_validator_regressions()


def tracked_reviewer_agent_copies() -> tuple[list[str], list[str]]:
    """List every tracked ffmpeg-patch-reviewer agent copy, repository-relative."""
    command = (
        "git",
        "-C",
        str(ROOT),
        "ls-files",
        "-z",
        "--",
        "*/agents/ffmpeg-patch-reviewer.md",
        "*/agents/ffmpeg-patch-reviewer.toml",
    )
    try:
        result = subprocess.run(  # nosec B603 - constant git ls-files argv, no shell, explicit timeout  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit - argv is a constant git command plus the repository root, no shell, explicit deadline
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return [], [f"surface regression: could not run {shlex.join(command)}: {error}"]
    copies = sorted(name for name in result.stdout.split("\0") if name)
    if result.returncode != 0 or not copies:
        return [], [
            f"surface regression: no tracked reviewer-agent copy from "
            f"{shlex.join(command)} (rc {result.returncode})"
        ]
    return copies, []


def link_guidance_validator_regressions() -> list[str]:
    """Reject global libpelorus links and require the per-filter guidance."""
    copies, errors = tracked_reviewer_agent_copies()
    if errors:
        return errors
    for relative in copies:
        if ROOT / relative not in LINK_GUIDANCE:
            return [
                f"surface regression: reviewer-agent copy {relative} "
                "missing from link guidance"
            ]
    for path in LINK_GUIDANCE:
        errors = _link_guidance_path_regressions(path)
        if errors:
            return errors
    return []


def _link_guidance_path_regressions(path: Path) -> list[str]:
    """Exercise retired, missing, and current per-filter links in one file."""
    relative = path.relative_to(ROOT).as_posix()
    skill = path.read_text(encoding="utf-8")
    errors = _libpelorus_link_regressions(
        skill,
        lambda text: validate_guidance_text(relative, text, False, require_link=True),
        f"surface regression: {relative}",
    )
    if errors:
        return errors
    missing = skill.replace(
        '_filter_extralibs="libpelorus_extralibs"',
        '_filter_extralibs="other_extralibs"',
    )
    if missing == skill:
        return [
            f"surface regression: per-filter link mutation changed nothing: {relative}"
        ]
    if not any(
        "missing per-filter libpelorus_extralibs guidance" in error
        for error in validate_guidance_text(relative, missing, False, require_link=True)
    ):
        return [
            f"surface regression: missing per-filter libpelorus link was accepted: {relative}"
        ]
    if validate_guidance_text(relative, skill, False, require_link=True):
        return [
            f"surface regression: current per-filter libpelorus link was rejected: {relative}"
        ]
    return []


def fixture_subprocess_regression() -> list[str]:
    """Require fixture setup failures to become validator diagnostics."""
    helper = globals().get("run_fixture_commands")
    if not callable(helper):
        return ["fixture regression: subprocess diagnostic helper is missing"]
    errors = helper(
        "deliberate fixture failure",
        (("pelorus-command-that-must-not-exist",),),
    )
    if len(errors) != 1 or "deliberate fixture failure" not in errors[0]:
        return ["fixture regression: subprocess failure was not a clear diagnostic"]
    return []


def git_fixture_policy_regression() -> list[str]:
    """Prove signing and hook policy cannot break synthetic fixture commits."""
    with tempfile.TemporaryDirectory(prefix="pelorus-hostile-hooks-") as temp_dir:
        hook = Path(temp_dir) / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
        hook.chmod(0o500)
        hostile = {
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "commit.gpgSign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "gpg.program",
            "GIT_CONFIG_VALUE_1": "/bin/false",
            "GIT_CONFIG_KEY_2": "core.hooksPath",
            "GIT_CONFIG_VALUE_2": temp_dir,
            "GIT_CONFIG_KEY_3": "diff.orderFile",
            "GIT_CONFIG_VALUE_3": "/definitely/missing/order-file",
        }
        saved = {key: os.environ.get(key) for key in hostile}
        os.environ.update(hostile)
        try:
            errors = git_tag_ref_regression()
        except (OSError, subprocess.SubprocessError):
            return ["fixture regression: hostile Git policy escaped as an exception"]
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    if errors:
        return ["fixture regression: hostile Git policy blocked synthetic commit"]
    return []


def git_tag_ref_regression() -> list[str]:
    """Prove a branch cannot stand in for the configured release tag ref."""
    with tempfile.TemporaryDirectory(prefix="pelorus-tag-ref-") as temp_dir:
        errors = run_fixture_commands(
            "git tag fixture init", (("git", "init", "-q", temp_dir),)
        )
        if errors:
            return errors
        (Path(temp_dir) / "tracked.txt").write_text("fixture\n", encoding="utf-8")
        (Path(temp_dir) / "second.txt").write_text("fixture\n", encoding="utf-8")
        errors = run_fixture_commands(
            "git tag fixture setup",
            (
                ("git", "-C", temp_dir, "add", "tracked.txt", "second.txt"),
                fixture_commit(temp_dir, "fixture"),
                ("git", "-C", temp_dir, "branch", "n1.2.3"),
            ),
        )
        if errors:
            return errors

        try:
            ambiguous = subprocess.run(
                (
                    "git",
                    "-C",
                    temp_dir,
                    "rev-parse",
                    "--verify",
                    "n1.2.3^{commit}",
                ),
                check=False,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_S,
            )
            qualified = subprocess.run(
                (
                    "git",
                    "-C",
                    temp_dir,
                    "rev-parse",
                    "--verify",
                    "refs/tags/n1.2.3^{commit}",
                ),
                check=False,
                capture_output=True,
                text=True,
                timeout=SUBPROCESS_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return [f"git tag fixture probe failed: {error}"]
    failures = []
    if ambiguous.returncode != 0:
        failures.append("git tag regression: ambiguous branch fixture did not resolve")
    if qualified.returncode == 0:
        failures.append("git tag regression: missing fully-qualified tag resolved")
    return failures


def _probe_dirty_worktree_removal(repo: Path, worktree: Path) -> (
    tuple[
        subprocess.CompletedProcess,
        bool,
        subprocess.CompletedProcess,
        subprocess.CompletedProcess,
        bool,
    ]
    | list[str]
):
    """Plant untracked residue, then try a plain and a forced ``git worktree remove``.

    Returns (plain result, worktree still present after it, forced result,
    ``worktree list`` result, removed after the force), or error lines when a
    git call cannot run.
    """
    (worktree / "failure-residue").write_text("untracked\n", encoding="utf-8")
    try:
        non_force = subprocess.run(
            ("git", "-C", str(repo), "worktree", "remove", str(worktree)),
            check=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        still_present = worktree.exists()
        forced = subprocess.run(
            (
                "git",
                "-C",
                str(repo),
                "worktree",
                "remove",
                "--force",
                str(worktree),
            ),
            check=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        removed = not worktree.exists()
        registered = subprocess.run(
            ("git", "-C", str(repo), "worktree", "list", "--porcelain"),
            check=False,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        return non_force, still_present, forced, registered, removed
    except (OSError, subprocess.SubprocessError) as error:
        return [f"worktree cleanup fixture probe failed: {error}"]


def git_dirty_worktree_cleanup_regression() -> list[str]:
    """Prove owned forced cleanup removes untracked failure residue."""
    with tempfile.TemporaryDirectory(prefix="pelorus-worktree-cleanup-") as temp_dir:
        repo = Path(temp_dir) / "repo"
        worktree = Path(temp_dir) / "owned-worktree"
        commands = (
            ("git", "init", "-q", str(repo)),
            fixture_commit(str(repo), "fixture"),
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "--detach",
                str(worktree),
                "HEAD",
            ),
        )
        errors = run_fixture_commands("worktree cleanup fixture setup", commands)
        if errors:
            return errors

        probe = _probe_dirty_worktree_removal(repo, worktree)
        if isinstance(probe, list):
            return probe
        non_force, still_present, forced, registered, removed = probe

    failures = []
    if non_force.returncode == 0 or not still_present:
        failures.append("worktree cleanup regression: non-force removed dirty fixture")
    if (
        forced.returncode != 0
        or registered.returncode != 0
        or not removed
        or str(worktree) in registered.stdout
    ):
        failures.append("worktree cleanup regression: owned force cleanup failed")
    return failures


def _git_force_remove_worktree(
    repo: Path, worktree: Path
) -> subprocess.CompletedProcess:
    """Force-remove ``worktree`` from ``repo`` with hooks turned off."""
    return subprocess.run(
        (
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "remove",
            "--force",
            str(worktree),
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


def _git_worktree_list(repo: Path) -> subprocess.CompletedProcess:
    """Return ``git worktree list --porcelain`` for ``repo``."""
    return subprocess.run(
        ("git", "-C", str(repo), "worktree", "list", "--porcelain"),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


def _probe_ordinary_worktree_hook(repo: Path, ordinary: Path, hooks: Path) -> tuple[
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
]:
    """Add a detached worktree with ``hooks`` active, list worktrees, then remove it.

    Returns the add, list and cleanup results.
    """
    ordinary_add = subprocess.run(
        (
            "git",
            "-C",
            str(repo),
            "-c",
            f"core.hooksPath={hooks}",
            "worktree",
            "add",
            "--detach",
            str(ordinary),
            "HEAD",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    ordinary_list = _git_worktree_list(repo)
    ordinary_cleanup = _git_force_remove_worktree(repo, ordinary)
    return ordinary_add, ordinary_list, ordinary_cleanup


def _probe_hardened_worktree_hook(repo: Path, hardened: Path) -> tuple[
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
]:
    """Add a worktree with hooks off and no checkout, check it out, then remove it.

    Returns the add, checkout, cleanup and final list results.
    """
    hardened_add = subprocess.run(
        (
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "--no-checkout",
            "--detach",
            str(hardened),
            "HEAD",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    hardened_checkout = subprocess.run(
        (
            "git",
            "-C",
            str(hardened),
            "-c",
            "core.hooksPath=/dev/null",
            "checkout",
            "--force",
            "--detach",
            "HEAD",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    hardened_cleanup = _git_force_remove_worktree(repo, hardened)
    final_list = _git_worktree_list(repo)
    return hardened_add, hardened_checkout, hardened_cleanup, final_list


def git_worktree_hook_regression() -> list[str]:
    """Prove checkout hooks cannot mutate or strand invocation worktrees."""
    with tempfile.TemporaryDirectory(prefix="pelorus-worktree-hooks-") as temp_dir:
        root = Path(temp_dir)
        repo = root / "repo"
        ordinary = root / "ordinary"
        hardened = root / "hardened"
        hooks = root / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
        hook.chmod(0o500)

        errors = run_fixture_commands(
            "worktree hook fixture setup",
            (
                ("git", "init", "-q", str(repo)),
                fixture_commit(str(repo), "fixture"),
                (
                    "git",
                    "-C",
                    str(repo),
                    "config",
                    "core.hooksPath",
                    str(hooks),
                ),
            ),
        )
        if errors:
            return errors

        ordinary_add, ordinary_list, ordinary_cleanup = _probe_ordinary_worktree_hook(
            repo, ordinary, hooks
        )
        hardened_add, hardened_checkout, hardened_cleanup, final_list = (
            _probe_hardened_worktree_hook(repo, hardened)
        )

    failures = []
    if ordinary_add.returncode == 0 or str(ordinary) not in ordinary_list.stdout:
        failures.append(
            "worktree hook regression: hostile post-checkout did not strand the "
            "ordinary worktree fixture"
        )
    if ordinary_cleanup.returncode != 0:
        failures.append("worktree hook regression: ordinary residue cleanup failed")
    if hardened_add.returncode != 0 or hardened_checkout.returncode != 0:
        failures.append("worktree hook regression: hook-neutralized checkout failed")
    if (
        hardened_cleanup.returncode != 0
        or final_list.returncode != 0
        or str(ordinary) in final_list.stdout
        or str(hardened) in final_list.stdout
    ):
        failures.append("worktree hook regression: invocation worktree leaked")
    return failures


def _setup_am_hook_repo_and_patch(
    root: Path, repo: Path
) -> tuple[Path | None, list[str]]:
    """Create a one-file fixture repo with a ``base`` branch and one patch commit.

    Returns the ``format-patch`` file under ``root`` and no errors, or None and
    the error lines.
    """
    errors = run_fixture_commands(
        "git am hook fixture setup",
        (("git", "init", "-q", str(repo)),),
    )
    if errors:
        return None, errors
    sample = repo / "sample.txt"
    sample.write_text("base\n", encoding="utf-8")
    errors = run_fixture_commands(
        "git am hook fixture commits",
        (
            ("git", "-C", str(repo), "add", "sample.txt"),
            fixture_commit(str(repo), "base"),
            ("git", "-C", str(repo), "branch", "base"),
        ),
    )
    if errors:
        return None, errors
    sample.write_text("base\npatched\n", encoding="utf-8")
    errors = run_fixture_commands(
        "git am hook fixture patch",
        (
            ("git", "-C", str(repo), "add", "sample.txt"),
            fixture_commit(str(repo), "patch"),
        ),
    )
    if errors:
        return None, errors
    patch_result = subprocess.run(
        ("git", "-C", str(repo), "format-patch", "-1", "--stdout"),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    if patch_result.returncode != 0:
        return None, ["git am hook regression: could not create fixture patch"]
    patch = root / "fixture.patch"
    patch.write_text(patch_result.stdout, encoding="utf-8")
    return patch, []


def _setup_am_hook_worktrees(repo: Path, ordinary: Path, hardened: Path) -> list[str]:
    return run_fixture_commands(
        "git am hook fixture worktrees",
        (
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "--detach",
                str(ordinary),
                "base",
            ),
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "--detach",
                str(hardened),
                "base",
            ),
        ),
    )


def _setup_am_hook_policy(repo: Path, hooks: Path) -> list[str]:
    for name in ("applypatch-msg", "pre-applypatch", "post-applypatch"):
        hook = hooks / name
        hook.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
        hook.chmod(0o500)
    return run_fixture_commands(
        "git am hook fixture policy",
        (
            (
                "git",
                "-C",
                str(repo),
                "config",
                "core.hooksPath",
                str(hooks),
            ),
            (
                "git",
                "-C",
                str(repo),
                "config",
                "commit.gpgSign",
                "true",
            ),
            (
                "git",
                "-C",
                str(repo),
                "config",
                "gpg.program",
                "/bin/false",
            ),
            (
                "git",
                "-C",
                str(repo),
                "config",
                "diff.orderFile",
                "/definitely/missing/order-file",
            ),
        ),
    )


def _run_ordinary_am_probe(
    ordinary: Path, patch: Path, hooks: Path, env: dict[str, str]
) -> subprocess.CompletedProcess:
    """Apply ``patch`` with ``git am --3way`` and ``hooks`` active, then abort.

    Returns the ``git am`` result; the abort's own result is not checked.
    """
    ordinary_am = subprocess.run(
        (
            "git",
            "-C",
            str(ordinary),
            "-c",
            "user.name=Pelorus-Replay",
            "-c",
            "user.email=replay@pelorus.invalid",
            "-c",
            "commit.gpgSign=false",
            "-c",
            f"core.hooksPath={hooks}",
            "-c",
            "diff.orderFile=/dev/null",
            "am",
            "--3way",
            str(patch),
        ),
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    subprocess.run(
        (
            "git",
            "-C",
            str(ordinary),
            "-c",
            "core.hooksPath=/dev/null",
            "am",
            "--abort",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    return ordinary_am


def _run_hardened_am_probe(
    hardened: Path, patch: Path, env: dict[str, str]
) -> tuple[subprocess.CompletedProcess, str]:
    """Apply ``patch`` with ``git am --3way`` and hooks turned off.

    Returns the ``git am`` result and the patched ``sample.txt`` text.
    """
    hardened_am = subprocess.run(
        (
            "git",
            "-C",
            str(hardened),
            "-c",
            "user.name=Pelorus-Replay",
            "-c",
            "user.email=replay@pelorus.invalid",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "diff.orderFile=/dev/null",
            "am",
            "--3way",
            str(patch),
        ),
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    patched = (hardened / "sample.txt").read_text(encoding="utf-8")
    return hardened_am, patched


def git_am_hook_regression() -> list[str]:
    """Prove applypatch hooks cannot block or mutate deterministic replay."""
    with tempfile.TemporaryDirectory(prefix="pelorus-am-hooks-") as temp_dir:
        root = Path(temp_dir)
        repo = root / "repo"
        ordinary = root / "ordinary"
        hardened = root / "hardened"
        hooks = root / "hooks"
        hooks.mkdir()

        patch, patch_errors = _setup_am_hook_repo_and_patch(root, repo)
        if patch_errors or patch is None:
            return patch_errors
        worktree_errors = _setup_am_hook_worktrees(repo, ordinary, hardened)
        if worktree_errors:
            return worktree_errors
        policy_errors = _setup_am_hook_policy(repo, hooks)
        if policy_errors:
            return policy_errors

        clean_git_env = os.environ.copy()
        clean_git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        clean_git_env["GIT_CONFIG_NOSYSTEM"] = "1"
        ordinary_am = _run_ordinary_am_probe(ordinary, patch, hooks, clean_git_env)
        hardened_am, patched = _run_hardened_am_probe(hardened, patch, clean_git_env)

    failures = []
    if ordinary_am.returncode == 0:
        failures.append("git am hook regression: hostile applypatch hook did not run")
    if hardened_am.returncode != 0 or patched != "base\npatched\n":
        failures.append("git am hook regression: hook-neutralized replay failed")
    return failures


def _setup_smudge_cleanup_fixture(repo: Path, worktree: Path) -> list[str]:
    errors = run_fixture_commands(
        "smudge cleanup fixture setup",
        (("git", "init", "-q", str(repo)),),
    )
    if errors:
        return errors
    (repo / ".gitattributes").write_text(
        "payload.txt filter=pelorus-fail\n", encoding="utf-8"
    )
    (repo / "payload.txt").write_text("fixture\n", encoding="utf-8")
    return run_fixture_commands(
        "smudge cleanup fixture commit",
        (
            ("git", "-C", str(repo), "add", ".gitattributes", "payload.txt"),
            fixture_commit(str(repo), "fixture"),
            (
                "git",
                "-C",
                str(repo),
                "config",
                "filter.pelorus-fail.smudge",
                "/bin/false",
            ),
            (
                "git",
                "-C",
                str(repo),
                "config",
                "filter.pelorus-fail.required",
                "true",
            ),
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "worktree",
                "add",
                "--no-checkout",
                "--detach",
                str(worktree),
                "HEAD",
            ),
        ),
    )


def _probe_smudge_cleanup(repo: Path, worktree: Path) -> tuple[
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
    subprocess.CompletedProcess,
]:
    """Force-checkout ``worktree`` with hooks off, remove it, and list what ``repo`` keeps.

    Returns the checkout, cleanup and list results.
    """
    checkout = subprocess.run(
        (
            "git",
            "-C",
            str(worktree),
            "-c",
            "core.hooksPath=/dev/null",
            "checkout",
            "--force",
            "--detach",
            "HEAD",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    cleanup = _git_force_remove_worktree(repo, worktree)
    registered = _git_worktree_list(repo)
    return checkout, cleanup, registered


def git_smudge_cleanup_regression() -> list[str]:
    """Prove a required-filter checkout failure leaves no owned worktree."""
    with tempfile.TemporaryDirectory(prefix="pelorus-smudge-cleanup-") as temp_dir:
        root = Path(temp_dir)
        repo = root / "repo"
        worktree = root / "owned-worktree"
        errors = _setup_smudge_cleanup_fixture(repo, worktree)
        if errors:
            return errors
        checkout, cleanup, registered = _probe_smudge_cleanup(repo, worktree)

    failures = []
    if checkout.returncode == 0:
        failures.append("smudge cleanup regression: required filter did not fail")
    if (
        cleanup.returncode != 0
        or registered.returncode != 0
        or worktree.exists()
        or str(worktree) in registered.stdout
    ):
        failures.append("smudge cleanup regression: owned worktree leaked")
    return failures


HOSTILE_FORMAT_SETTINGS = (
    ("format.signature", "HOSTILE"),
    ("format.noprefix", "true"),
    ("format.suffix", ".evil"),
    ("format.thread", "deep"),
    ("format.coverLetter", "true"),
    ("format.numbered", "false"),
    ("format.subjectPrefix", "HOSTILE"),
    ("format.signOff", "true"),
    ("format.attach", "true"),
    ("format.to", "hostile@example.invalid"),
    ("format.cc", "hostile-cc@example.invalid"),
    ("format.headers", "X-Hostile: yes"),
    ("format.useAutoBase", "true"),
    ("format.from", "hostile@example.invalid"),
    ("format.forceInBodyFrom", "true"),
    ("format.filenameMaxLength", "20"),
    ("format.mboxrd", "true"),
    ("format.pretty", "oneline"),
    ("format.encodeEmailHeaders", "false"),
    ("diff.noprefix", "true"),
    ("diff.mnemonicPrefix", "true"),
    ("diff.srcPrefix", "old/"),
    ("diff.dstPrefix", "new/"),
    ("diff.renames", "false"),
    ("diff.algorithm", "patience"),
    ("diff.indentHeuristic", "false"),
    ("diff.context", "0"),
    ("diff.interHunkContext", "99"),
    ("diff.orderFile", "/definitely/missing/order-file"),
    ("diff.external", "/bin/false"),
)


def _setup_format_fixture_patches(
    repo: Path, sample: Path, base_lines: list[str], helper
) -> list[str]:
    changed_lines = base_lines.copy()
    changed_lines[3] = "line-04 changed\n"
    changed_lines[34] = "line-35 changed\n"
    sample.write_text("".join(changed_lines), encoding="utf-8")
    errors = helper(
        "format fixture first patch",
        (
            ("git", "-C", str(repo), "add", "sample.txt"),
            fixture_commit(str(repo), "one\n\nFrom config-sensitive body"),
        ),
    )
    if errors:
        return errors
    renamed = repo / "renamed.txt"
    sample.rename(renamed)
    renamed.write_text("".join(changed_lines) + "tail\n", encoding="utf-8")
    return helper(
        "format fixture second patch",
        (
            ("git", "-C", str(repo), "add", "-A"),
            fixture_commit(str(repo), "two"),
            (
                "git",
                "-C",
                str(repo),
                "-c",
                "core.hooksPath=/dev/null",
                "notes",
                "add",
                "-m",
                "configured note",
                "HEAD",
            ),
        ),
    )


def _setup_format_fixture_history(repo: Path, helper) -> list[str]:
    setup = (
        ("git", "init", "-q", str(repo)),
        ("git", "-C", str(repo), "config", "user.name", "Pelorus test"),
        (
            "git",
            "-C",
            str(repo),
            "config",
            "user.email",
            "test@pelorus.invalid",
        ),
    )
    errors = helper("format fixture setup", setup)
    if errors:
        return errors
    sample = repo / "sample.txt"
    base_lines = [f"line-{number:02d}\n" for number in range(1, 41)]
    sample.write_text("".join(base_lines), encoding="utf-8")
    errors = helper(
        "format fixture base",
        (
            ("git", "-C", str(repo), "add", "sample.txt"),
            fixture_commit(str(repo), "base"),
            ("git", "-C", str(repo), "branch", "base"),
        ),
    )
    if errors:
        return errors
    return _setup_format_fixture_patches(repo, sample, base_lines, helper)


def _run_format_patch_comparison(
    repo: Path, clean_output: Path, hostile_output: Path, helper
) -> list[str]:
    format_command = (
        "git",
        "-C",
        str(repo),
        *(item for value in FORMAT_PATCH_CONFIG for item in ("-c", value)),
        "format-patch",
        *FORMAT_PATCH_OPTIONS,
    )
    errors = helper(
        "clean format-patch",
        (format_command + ("--output-directory", str(clean_output), "base..HEAD"),),
    )
    if errors:
        return errors

    errors = helper(
        "hostile format configuration",
        tuple(
            ("git", "-C", str(repo), "config", key, value)
            for key, value in HOSTILE_FORMAT_SETTINGS
        ),
    )
    if errors:
        return errors
    errors = helper(
        "hostile format-patch",
        (format_command + ("--output-directory", str(hostile_output), "base..HEAD"),),
    )
    if errors:
        return errors

    clean = {path.name: path.read_bytes() for path in sorted(clean_output.iterdir())}
    hostile = {
        path.name: path.read_bytes() for path in sorted(hostile_output.iterdir())
    }
    if clean != hostile:
        return ["format regression: hostile Git configuration changed patch bytes"]
    if len(clean) != 2 or not all(name.endswith(".patch") for name in clean):
        return ["format regression: fixture did not produce two patch artifacts"]
    return []


def git_format_config_regression() -> list[str]:
    """Prove hostile repository format settings cannot change patch bytes."""
    helper = globals().get("run_fixture_commands")
    if not callable(helper):
        return ["format regression: subprocess diagnostic helper is missing"]
    with tempfile.TemporaryDirectory(prefix="pelorus-format-patch-") as temp_dir:
        repo = Path(temp_dir) / "repo"
        clean_output = Path(temp_dir) / "clean"
        hostile_output = Path(temp_dir) / "hostile"
        repo.mkdir()
        clean_output.mkdir()
        hostile_output.mkdir()

        errors = _setup_format_fixture_history(repo, helper)
        if errors:
            return errors

        return _run_format_patch_comparison(repo, clean_output, hostile_output, helper)


def _validate_consumer_required_tokens(relative: str, text: str) -> list[str]:
    errors: list[str] = []
    required = {
        'source "$ROOT/build-config.env"': "must source root build-config.env",
        "FFMPEG_COMMIT": "must consume the immutable FFmpeg commit",
        '"refs/tags/${FFMPEG_TAG}^{commit}"': (
            "must resolve the fully-qualified FFmpeg tag ref"
        ),
        "mktemp -d": "must create a private run directory",
        'OWNED_WORKTREE=""': "must initialize explicit worktree ownership",
        "am --abort": "cleanup must abort an in-progress git am",
        "trap cleanup EXIT": "must install EXIT cleanup",
        'FFMPEG_REPO="$(canonicalize_existing_dir "$FFMPEG_REPO")"': (
            "must canonicalize caller paths before use"
        ),
        'WORKTREE="$(canonicalize_new_path "$WORKTREE")"': (
            "must canonicalize caller paths before use"
        ),
    }
    for token, message in required.items():
        if token not in text:
            errors.append(f"{relative}: {message}")

    if not re.search(r':\s*"\$\{FFMPEG_REPO:\?[^}]+\}"', text):
        errors.append(f"{relative}: FFMPEG_REPO must be explicitly required")
    return errors


def _validate_consumer_worktree_lifecycle(
    relative: str, text: str, shell_text: str
) -> list[str]:
    errors: list[str] = []
    worktree_pattern = re.compile(
        r'git\s+-C\s+"\$FFMPEG_REPO"\s+-c\s+core\.hooksPath=/dev/null\s+'
        r"worktree\s+add\s+--no-checkout\s+--detach\s+"
        r'"\$WORKTREE"\s+"\$FFMPEG_COMMIT"'
    )
    worktree_match = worktree_pattern.search(shell_text)
    if worktree_match is None:
        if not re.search(
            r'worktree\s+add\s+.*"\$WORKTREE"\s+"\$FFMPEG_COMMIT"', shell_text
        ):
            errors.append(f"{relative}: worktree base must be FFMPEG_COMMIT")
        if "--no-checkout" not in text:
            errors.append(f"{relative}: worktree creation must defer checkout")
        if not re.search(
            r'git\s+-C\s+"\$FFMPEG_REPO"\s+-c\s+'
            r"core\.hooksPath=/dev/null\s+worktree\s+add",
            shell_text,
        ):
            errors.append(f"{relative}: worktree creation must disable Git hooks")
    checkout_pattern = re.compile(
        r'git\s+-C\s+"\$WORKTREE"\s+-c\s+core\.hooksPath=/dev/null\s+'
        r'checkout\s+--force\s+--detach\s+"\$FFMPEG_COMMIT"'
    )
    checkout_match = checkout_pattern.search(shell_text)
    if checkout_match is None:
        errors.append(f"{relative}: deferred checkout must disable Git hooks")
    worktree_add = -1 if worktree_match is None else worktree_match.end()
    ownership_assignment = shell_text.find('OWNED_WORKTREE="$WORKTREE"')
    checkout_start = -1 if checkout_match is None else checkout_match.start()
    if ownership_assignment < worktree_add or checkout_start < ownership_assignment:
        errors.append(
            f"{relative}: worktree ownership must be recorded between registration "
            "and checkout"
        )
    if not re.search(
        r'git\s+-C\s+"\$OWNED_WORKTREE"\s+-c\s+core\.hooksPath=/dev/null\s+'
        r"am\s+--abort",
        shell_text,
    ):
        errors.append(f"{relative}: cleanup git am must disable Git hooks")
    return errors


def _validate_consumer_cleanup_and_paths(relative: str, text: str) -> list[str]:
    errors: list[str] = []
    owned_guard = text.find('if [[ -n "$OWNED_WORKTREE" ]]; then')
    safe_removal = 'worktree remove --force "$OWNED_WORKTREE"'
    owned_removal = text.find(f'git -C "$FFMPEG_REPO" {safe_removal}')
    if owned_guard < 0 or owned_removal < owned_guard:
        errors.append(
            f"{relative}: cleanup must force-remove invocation-owned failure residue"
        )
    removal_lines = (line for line in text.splitlines() if "worktree remove" in line)
    if any(safe_removal not in line for line in removal_lines):
        errors.append(
            f"{relative}: must not remove caller-selected WORKTREE with force or "
            "without ownership"
        )
    if not re.search(
        r'\[\[\s+-e\s+"\$WORKTREE"\s+\|\|\s+-L\s+"\$WORKTREE"\s+\]\]', text
    ):
        errors.append(f"{relative}: caller WORKTREE must be rejected when it exists")
    if RELEASE_TAG.search(text):
        errors.append(f"{relative}: contains a copied FFmpeg release tag")
    if "/home/kilian/" in text:
        errors.append(f"{relative}: contains a workstation-specific path")
    if re.search(r'FFMPEG_REPO="\$\{FFMPEG_REPO:-', text):
        errors.append(f"{relative}: gives FFMPEG_REPO an implicit default")
    if re.search(r'WORKTREE="\$\{WORKTREE:-/', text):
        errors.append(f"{relative}: gives WORKTREE a shared fixed-path default")
    mktemp_position = text.find("mktemp -d")
    trap_position = text.find("trap cleanup EXIT")
    fallible_positions = tuple(
        position
        for marker in ('mkdir "$LOG_DIR"', 'git -C "$FFMPEG_REPO" rev-parse')
        if (position := text.find(marker)) >= 0
    )
    if trap_position < mktemp_position:
        errors.append(
            f"{relative}: cleanup trap must follow successful scratch creation"
        )
    if fallible_positions and trap_position > min(fallible_positions):
        errors.append(
            f"{relative}: cleanup trap must precede fallible setup after mktemp"
        )
    return errors


def validate_consumer_text(relative: str, text: str) -> list[str]:
    """Check that an FFmpeg consumer follows the shared, safe pin contract."""
    shell_text = text.replace("\\\n", " ")
    errors: list[str] = []
    errors.extend(_validate_consumer_required_tokens(relative, text))
    errors.extend(_validate_consumer_worktree_lifecycle(relative, text, shell_text))
    errors.extend(_validate_consumer_cleanup_and_paths(relative, text))
    return errors


def validate_consumer(path: Path) -> list[str]:
    """Read and validate one operational FFmpeg consumer."""
    relative = path.relative_to(ROOT).as_posix()
    if not path.is_file():
        return [f"{relative}: missing"]
    return validate_consumer_text(relative, path.read_text(encoding="utf-8"))


def _validate_series_first(relative: str, text: str) -> list[str]:
    """ADR-0185: the shared series is fetched, verified and applied before Pelorus."""
    errors: list[str] = []
    fetch = text.find(SERIES_FETCH)
    series_order = text.find('done < "$SERIES_DIR/series.txt"')
    series = text.find('"$SERIES_DIR/patches/')
    if fetch < 0:
        errors.append(
            f"{relative}: must fetch and verify the shared FFmpeg fix series "
            "with scripts/fetch-ffmpeg-series.sh"
        )
    if series < 0 or series_order < 0 or series < fetch:
        errors.append(
            f"{relative}: must apply the verified shared series in its series.txt order"
        )
    pelorus = text.find('"$PATCHDIR/$patch"')
    if pelorus >= 0 and (series < 0 or series > pelorus):
        errors.append(
            f"{relative}: must apply the shared FFmpeg fix series before the Pelorus stack"
        )
    return errors


PATCH_NOTICE = ROOT / "scripts" / "release" / "write-patch-notice.sh"


def validate_patch_notice_text(text: str) -> list[str]:
    """ADR-0185: the released patch archive says which shared series it needs first."""
    relative = PATCH_NOTICE.relative_to(ROOT).as_posix()
    errors = [
        f"{relative}: the NOTICE must take {key} from build-config.env"
        for key in SERIES_KEYS
        if f'"$(value {key})"' not in text
    ]
    for token in (
        "Needs first: the shared FFmpeg fix series ${series_tag}",
        "https://github.com/${series_repo} (commit ${series_commit})",
        "${series_sha256}",
        "This archive does not contain it.",
    ):
        if token not in text:
            errors.append(f"{relative}: the NOTICE must state the shared series dependency ({token})")
    return errors


def patch_notice_regressions() -> list[str]:
    """Prove the NOTICE cannot drop the shared series pin."""
    text = PATCH_NOTICE.read_text(encoding="utf-8")
    cases = {
        "notice without the series sha256": text.replace("            ${series_sha256}\n", "", 1),
        "notice without the series tag": text.replace("series ${series_tag} of", "series of", 1),
        "notice with a copied series commit": text.replace(
            '"$(value FFMPEG_SERIES_COMMIT)"', '"ea78aa5"', 1
        ),
    }
    failures: list[str] = []
    if validate_patch_notice_text(text):
        failures.append("patch notice regression: the shipped script is rejected")
    for name, mutated in cases.items():
        if mutated == text:
            failures.append(f"patch notice regression: {name} mutation changed nothing")
        elif not validate_patch_notice_text(mutated):
            failures.append(f"patch notice regression: {name} was accepted")
    return failures


def _validate_generator_series(generator: str) -> list[str]:
    """ADR-0185: the Pelorus patches are the range above the applied shared series."""
    errors: list[str] = []
    relative = "ffmpeg-patches/generate.sh"
    if '"${SERIES_TIP}..HEAD"' not in generator or '"${FFMPEG_COMMIT}..HEAD"' in generator:
        errors.append(
            f"{relative}: format-patch range must start at the shared series tip "
            "(SERIES_TIP)"
        )
    errors.extend(_validate_series_first(relative, generator))
    shell_generator = generator.replace("\\\n", " ")
    if not re.search(GIT_AM_COMMAND_PATTERN, shell_generator):
        errors.append(f"{relative}: git am must neutralize Git configuration")
    errors.extend(validate_hermetic_git_env(relative, shell_generator))
    tip = generator.find(SERIES_TIP_ASSIGN)
    first_commit = generator.find('commit_patch "$HERE/')
    if tip < 0 or first_commit < 0 or tip > first_commit:
        errors.append(
            f"{relative}: must apply the shared FFmpeg fix series and record "
            "SERIES_TIP before the first Pelorus commit"
        )
    return errors


def validate_generator_text(generator: str) -> list[str]:
    """Validate requirements specific to patch generation."""
    errors = _validate_generator_series(generator)
    hermetic_tokens = (
        tuple(f"-c {setting}" for setting in FORMAT_PATCH_CONFIG) + FORMAT_PATCH_OPTIONS
    )
    missing = [token for token in hermetic_tokens if token not in generator]
    if missing:
        errors.append(
            "ffmpeg-patches/generate.sh: format-patch invocation must neutralize "
            f"Git configuration (missing {', '.join(missing)})"
        )
    commit_tokens = (
        "commit_patch()",
        "commit.gpgSign=false",
        "core.hooksPath=/dev/null",
        "diff.orderFile=/dev/null",
        "commit --no-gpg-sign --no-verify",
    )
    if any(token not in generator for token in commit_tokens) or re.search(
        r"^\s*git\s+commit\b", generator, re.MULTILINE
    ):
        errors.append(
            "ffmpeg-patches/generate.sh: synthetic commits must disable signing "
            "and hooks"
        )
    errors.extend(_libpelorus_link_errors("ffmpeg-patches/generate.sh", generator))
    if re.search(r"_filter_deps=[^\n]*\blibpelorus\b", generator):
        errors.append(
            "ffmpeg-patches/generate.sh: must not put libpelorus in filter "
            "dependencies"
        )
    if '_filter_extralibs="libpelorus_extralibs"' not in generator:
        errors.append(
            "ffmpeg-patches/generate.sh: must assign libpelorus_extralibs to "
            "consuming filters"
        )
    guarded_probe = "f'enabled {name}_filter && require_pkg_config libpelorus '"
    if guarded_probe not in generator:
        errors.append(
            "ffmpeg-patches/generate.sh: must retain the guarded libpelorus "
            "pkg-config probe"
        )
    for filter_name in LIBPELORUS_FILTERS:
        if f'libpelorus_link("{filter_name}")' not in generator:
            errors.append(
                "ffmpeg-patches/generate.sh: missing static link closure for "
                f"{filter_name}_filter"
            )
    return errors


def _validate_replay_tokens_and_filters(replay: str) -> list[str]:
    errors: list[str] = []
    replay_required = {
        "--libdir=lib": "must install libpelorus into a private lib directory",
        "PKG_CONFIG_PATH": "must prefer the private libpelorus pkg-config file",
        "LD_LIBRARY_PATH": "must load the private libpelorus at runtime",
        "scripts/run-meson-test.py": "must test the current libpelorus worktree",
        "scripts/check-testlog-credentials.py": "must scan the libpelorus testlogs for credentials",
        "meson install": "must install the current libpelorus worktree",
        "--enable-vulkan": "must enable Vulkan",
        "--enable-libaom": "must compile libaom consumers when available",
        "--enable-libsvtav1": "must compile SVT-AV1 consumers when available",
        "--disable-doc": "must disable FFmpeg documentation",
        "KEEP_DIR": "must keep the linked binary for the lavapipe lane",
        "pelorus_fgs": "must verify the Pelorus FGS bitstream filter",
        "libaom-av1": "must verify the libaom Pelorus option",
        "libsvtav1": "must verify the SVT-AV1 Pelorus option",
        "h264_qsv": "must verify the QSV Pelorus option",
        "av1_nvenc": "must verify the NVENC Pelorus options",
        "h264_vulkan": "must verify the Vulkan encoder Pelorus option",
        "pelorus_me_hints": "must verify NVENC motion-hint registration",
        "pelorus_film_grain": "must verify NVENC film-grain registration",
        "static-libavfilter-consumer.c": (
            "must compile the external static libavfilter consumer"
        ),
        "pkg-config --static --libs libavfilter": (
            "must query libavfilter's static link closure"
        ),
        "-lpelorus": "must assert libavfilter's static closure contains -lpelorus",
        "vulkan-export-contract.c": (
            "must run the Vulkan export contract test (#104, ADR-0221)"
        ),
        "tidy-ffmpeg-tree.sh": "must run the FFmpeg-tree clang-tidy lane",
    }
    for token, message in replay_required.items():
        if token not in replay:
            errors.append(f"ffmpeg-patches/test/build-and-run.sh: {message}")
    for filter_name in (
        "pelorus_aa_vulkan",
        "pelorus_analyze_vulkan",
        "pelorus_borderfix_vulkan",
        "pelorus_deband_vulkan",
        "pelorus_deblock_vulkan",
        "pelorus_dehalo_vulkan",
        "pelorus_denoise_vulkan",
        "pelorus_grain_estimate_vulkan",
        "pelorus_mc_vulkan",
        "pelorus_scenecut",
    ):
        if filter_name not in replay:
            errors.append(
                "ffmpeg-patches/test/build-and-run.sh: missing registration "
                f"check for {filter_name}"
            )
    return errors


def _validate_replay_structure(replay: str, shell_replay: str) -> list[str]:
    errors: list[str] = []
    for forbidden in ("--enable-libshaderc", "--disable-programs"):
        if forbidden in replay:
            errors.append(
                "ffmpeg-patches/test/build-and-run.sh: forbidden configure flag "
                f"{forbidden}"
            )
    if not re.search(
        GIT_AM_COMMAND_PATTERN,
        shell_replay,
    ):
        errors.append(
            "ffmpeg-patches/test/build-and-run.sh: git am must neutralize Git configuration"
        )
    if "configure_ffmpeg() (" not in replay or "exec ./configure" not in replay:
        errors.append(
            "ffmpeg-patches/test/build-and-run.sh: configure must run in a subshell"
        )
    for module in ("vpl", "aom", "SvtAv1Enc", "ffnvcodec"):
        if f"pkg-config --exists {module}" not in replay:
            errors.append(
                "ffmpeg-patches/test/build-and-run.sh: missing optional SDK probe "
                f"{module}"
            )
    return errors


GIT_WORKTREE_COMMAND_PATTERN = re.compile(
    r"(?m)^[ \t]*(?:if\s+!\s+)?(?:timeout\s+\S+\s+)?(?:env\s+(?:-\S+\s+\S+\s+)*)?"
    r"git\s+-C\s+\S+(?:\s+-c\s+\S+)*\s+worktree\s+(?:add|remove)\b"
)
GIT_WORKTREE_ISOLATED_PATTERN = re.compile(
    r"env\s+-u\s+GIT_DIR\s+-u\s+GIT_WORK_TREE\s+-u\s+GIT_INDEX_FILE\b"
    r"[^\n]*\bgit\s+-C\s+\S+\s+-c\s+core\.hooksPath=/dev/null\s+worktree\s+(?:add|remove)\b"
)


def _validate_worktree_env_isolation(relative: str, shell_text: str) -> list[str]:
    """Require worktree add/remove lines in non-am scripts to scrub repo env and hooks."""
    worktree_lines = [
        line
        for line in shell_text.splitlines()
        if not line.lstrip().startswith("#")
        and re.search(r"\bworktree\s+(?:add|remove)\b", line)
    ]
    if len(worktree_lines) < 2:
        return [f"{relative}: missing git worktree add/remove commands"]
    if any(not GIT_WORKTREE_ISOLATED_PATTERN.search(line) for line in worktree_lines):
        return [
            f"{relative}: git worktree command must isolate "
            "GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE and disable Git hooks"
        ]
    return []


def validate_hermetic_git_env(relative: str, shell_text: str) -> list[str]:
    """Require the hermetic Git environment on active lines before git am or worktree."""
    errors: list[str] = []
    am_match = re.search(GIT_AM_COMMAND_PATTERN, shell_text)
    wt_match = GIT_WORKTREE_COMMAND_PATTERN.search(shell_text)
    for line in GIT_HERMETIC_ENV_LINES:
        match = re.search(rf"(?m)^[ \t]*{re.escape(line)}[ \t]*$", shell_text)
        if match is None:
            errors.append(
                f"{relative}: must run git hermetically; missing active line: {line}"
            )
        elif am_match is not None and match.start() > am_match.start():
            errors.append(f"{relative}: `{line}` must precede the first git am")
        elif wt_match is not None and match.start() > wt_match.start():
            errors.append(
                f"{relative}: `{line}` must precede the first git worktree command"
            )
    if am_match is None:
        errors.extend(_validate_worktree_env_isolation(relative, shell_text))
    return errors


def validate_abi_upgrade_text(source: str) -> list[str]:
    """Validate that scripts/test-abi-upgrade.sh isolates its Git worktree calls."""
    shell_text = source.replace("\\\n", " ")
    return validate_hermetic_git_env("scripts/test-abi-upgrade.sh", shell_text)


def validate_replay_text(replay: str) -> list[str]:
    """Validate requirements specific to full stack replay."""
    shell_replay = replay.replace("\\\n", " ")
    errors: list[str] = []
    errors.extend(_validate_replay_tokens_and_filters(replay))
    errors.extend(_validate_replay_structure(replay, shell_replay))
    errors.extend(_validate_series_first("ffmpeg-patches/test/build-and-run.sh", replay))
    errors.extend(
        validate_hermetic_git_env("ffmpeg-patches/test/build-and-run.sh", shell_replay)
    )
    return errors


def validate_static_consumer_text(source: str) -> list[str]:
    """Validate the minimal out-of-tree libavfilter link fixture."""
    errors: list[str] = []
    required = {
        "#include <libavfilter/avfilter.h>": "must include libavfilter's public API",
        "int main(void)": "must provide a standalone entry point",
        'avfilter_get_by_name("pelorus_scenecut")': (
            "must resolve a Pelorus filter through libavfilter"
        ),
    }
    for token, message in required.items():
        if token not in source:
            errors.append(
                f"ffmpeg-patches/test/static-libavfilter-consumer.c: {message}"
            )
    return errors


def _validate_qsv_replay_tokens(relative: str, replay: str) -> list[str]:
    errors: list[str] = []
    required = {
        'source "$ROOT/build-config.env"': "must source root build-config.env",
        ': "${FFMPEG_REPO:?': "must explicitly require FFMPEG_REPO",
        'FFMPEG_REPO="$(canonicalize_existing_dir "$FFMPEG_REPO")"': (
            "must canonicalize FFMPEG_REPO"
        ),
        '"refs/tags/${FFMPEG_TAG}^{commit}"': (
            "must resolve the fully-qualified FFmpeg tag ref"
        ),
        '"$FFMPEG_COMMIT"': "must consume the immutable FFmpeg commit",
        "mktemp -d": "must create a private run directory",
        'OWNED_WORKTREE=""': "must initialize worktree ownership",
        "trap cleanup EXIT": "must install EXIT cleanup",
        "am --abort": "cleanup must abort an in-progress git am",
        "clang-asan-ubsan": "must run the sanitizer configuration",
        "-DQSV_HAVE_MBQP=0": "must compile the MBQP-absent branch",
    }
    for token, message in required.items():
        if token not in replay:
            errors.append(f"{relative}: {message}")
    return errors


def validate_qsv_replay_text(replay: str) -> list[str]:
    """Validate the focused QSV gate's immutable pin and owned-worktree policy."""
    relative = "ffmpeg-patches/test/qsv-roi-regression.sh"
    errors: list[str] = []
    shell_replay = replay.replace("\\\n", " ")
    errors.extend(_validate_qsv_replay_tokens(relative, replay))
    errors.extend(_validate_series_first(relative, replay))

    worktree = re.search(
        r'git\s+-C\s+"\$FFMPEG_REPO"\s+-c\s+core\.hooksPath=/dev/null\s+'
        r"worktree\s+add\s+--no-checkout\s+--detach\s+"
        r'"\$WORKTREE"\s+"\$FFMPEG_COMMIT"',
        shell_replay,
    )
    checkout = re.search(
        r'git\s+-C\s+"\$WORKTREE"\s+-c\s+core\.hooksPath=/dev/null\s+'
        r'checkout\s+--force\s+--detach\s+"\$FFMPEG_COMMIT"',
        shell_replay,
    )
    if worktree is None:
        errors.append(f"{relative}: worktree creation must be pinned and hook-neutral")
    if checkout is None:
        errors.append(f"{relative}: checkout must be pinned and hook-neutral")
    ownership = shell_replay.find('OWNED_WORKTREE="$WORKTREE"')
    if (
        worktree is None
        or checkout is None
        or ownership < worktree.end()
        or checkout.start() < ownership
    ):
        errors.append(
            f"{relative}: ownership must be recorded between registration and checkout"
        )
    if 'worktree remove --force "$OWNED_WORKTREE"' not in shell_replay:
        errors.append(f"{relative}: cleanup must remove only the owned worktree")
    if not re.search(
        GIT_AM_COMMAND_PATTERN,
        shell_replay,
    ):
        errors.append(f"{relative}: git am must neutralize Git configuration")
    errors.extend(validate_hermetic_git_env(relative, shell_replay))
    for token in ("BASE_TAG=", "/home/kilian/", "n8.1.1", "n9.0.1"):
        if token in replay:
            errors.append(f"{relative}: contains obsolete pin input {token}")
    copied_tags = RELEASE_TAG.findall(replay)
    if copied_tags:
        errors.append(f"{relative}: contains copied FFmpeg tag {copied_tags[0]}")
    return errors


WORKFLOW_JOB_START = re.compile(r"  ([A-Za-z0-9_-]+):\s*(?:#.*)?\n?")


def _jobs_section(lines: list[str]) -> range:
    """Line indices inside the first top-level `jobs:` mapping; comments stay inside."""
    first = next(
        (index + 1 for index, line in enumerate(lines) if line.rstrip() == "jobs:"),
        None,
    )
    if first is None:
        return range(0)
    for index in range(first, len(lines)):
        line = lines[index]
        if line.strip() and not line.startswith((" ", "\t", "#")):
            return range(first, index)
    return range(first, len(lines))


def _validate_job_names(relative: str, text: str) -> list[str]:
    """ADR-0251: every job key is a plain `  <name>:` line set once.

    workflow_job_blocks starts a block only at such a line and keeps the last
    block per name, so a quoted, flow-style or repeated job key would hide a
    job from every check that reads the blocks.
    """
    lines = text.splitlines(keepends=True)
    errors: list[str] = []
    names: list[str] = []
    for index in _jobs_section(lines):
        line = lines[index]
        body = line[2:]
        if line[:2] != "  " or not body.strip() or body[0] in " #":
            continue
        match = WORKFLOW_JOB_START.fullmatch(line)
        if match is None:
            errors.append(
                f"{relative}:{index + 1}: job key line must be a plain `  <name>:` key"
            )
        else:
            names.append(match.group(1))
    for repeated in _repeated_keys(names):
        errors.append(f"{relative}: workflow sets job {repeated} more than once")
    return errors


def workflow_job_blocks(text: str) -> dict[str, str]:
    """Extract top-level workflow job blocks without executing YAML."""
    lines = text.splitlines(keepends=True)
    starts: list[tuple[str, int]] = []
    section = _jobs_section(lines)
    for index in section:
        match = WORKFLOW_JOB_START.fullmatch(lines[index])
        if match:
            starts.append((match.group(1), index))

    blocks: dict[str, str] = {}
    for position, (name, start) in enumerate(starts):
        end = starts[position + 1][1] if position + 1 < len(starts) else section.stop
        blocks[name] = "".join(lines[start:end])
    return blocks


def msys2_install_list(block: str) -> list[str]:
    """Return the package names of the setup-msys2 folded `install: >-` list."""
    match = re.search(
        r"^(?P<indent>[ ]+)install:\s*>-[ ]*\n(?P<body>(?:(?P=indent)[ ]+\S.*\n?)+)",
        block,
        re.MULTILINE,
    )
    return match.group("body").split() if match else []


def validate_windows_job(relative: str, block: str | None) -> list[str]:
    """Validate the native Windows fast-suite leg as strictly as the Linux jobs."""
    if block is None:
        return [f"{relative}: missing Windows job {WINDOWS_JOB}"]
    prefix = f"{relative}: Windows job"
    errors: list[str] = []
    autocrlf = block.find("git config --global core.autocrlf false")
    checkout = block.find("uses: actions/checkout@")
    if autocrlf < 0 or autocrlf > checkout:
        errors.append(f"{prefix} must disable core.autocrlf before checkout")
    pin = SETUP_MSYS2_PIN.search(block)
    if block.count("msys2/setup-msys2@") != 1 or pin is None:
        errors.append(
            f"{prefix} must pin msys2/setup-msys2 once by full commit digest "
            "with its `# vX.Y.Z` release comment"
        )
    elif pin.start() > block.find("name: Load build configuration"):
        errors.append(f"{prefix} must install MSYS2 before its first msys2 step")
    for token in ("shell: msys2 {0}", "msystem: UCRT64", "update: false"):
        if token not in block:
            errors.append(f"{prefix} must set {token}")
    packages = msys2_install_list(block)
    for package in sorted(set(WINDOWS_PACKAGES) - set(packages)):
        errors.append(f"{prefix} must install MSYS2 package {package}")
    for package in sorted(set(packages) - set(WINDOWS_PACKAGES)):
        errors.append(f"{prefix} installs unexpected MSYS2 package {package}")
    for token in WINDOWS_COMMANDS + (
        "ImageOS",
        "ImageVersion",
        "pacman -Q " + " ".join(WINDOWS_PACKAGES),
        "gcc --version",
        "glslc --version",
        "glslangValidator --version",
    ):
        if token not in block:
            errors.append(f"{prefix} is missing {token}")
    return errors


def _join_command_continuations(raw_lines: list[str]) -> list[str]:
    """Join shell backslash continuations after dropping comment lines."""
    result: list[str] = []
    current: list[str] = []
    for line in (line.strip() for line in raw_lines if not line.lstrip().startswith("#")):
        if not line:
            continue
        if line.endswith("\\"):
            current.append(line[:-1].rstrip())
        else:
            current.append(line)
            result.append(" ".join(current))
            current = []
    if current:
        result.append(" ".join(current))
    return result


def _extract_run_body(
    lines: list[str], index: int, key_indent: int, first: str
) -> tuple[list[str], int]:
    """Read the scalar or block body of a step-level `run:` key starting at `index`."""
    if first and not first.startswith(("|", ">")):
        return [first], index
    body: list[str] = []
    while index < len(lines):
        sub = lines[index]
        if sub.strip() and len(sub) - len(sub.lstrip(" ")) <= key_indent:
            break
        if sub.strip():
            body.append(sub.strip())
        index += 1
    return body, index


def job_executed_run_commands(block: str) -> str:
    """Extract executed run commands from steps; comments dropped, continuations joined."""
    lines = block.splitlines()
    try:
        steps_idx = next(i for i, line in enumerate(lines) if line.strip() == "steps:")
    except StopIteration:
        return ""
    steps_indent = len(lines[steps_idx]) - len(lines[steps_idx].lstrip(" "))
    commands: list[str] = []
    step_indent: int | None = None
    i = steps_idx + 1
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= steps_indent and not stripped.startswith("-"):
            break
        item = re.match(r"^(\s*)-\s+(.*)$", line)
        if item and (step_indent is None or len(item.group(1)) == step_indent):
            step_indent = len(item.group(1))
            run_match = re.match(r"^run:\s*(.*)$", item.group(2))
            key_indent = step_indent + 2
        elif step_indent is not None and indent == step_indent + 2:
            run_match = re.match(r"^run:\s*(.*)$", stripped)
            key_indent = indent
        else:
            run_match = None
            key_indent = 0
        if not run_match:
            i += 1
            continue
        body, i = _extract_run_body(lines, i + 1, key_indent, run_match.group(1).strip())
        commands.extend(_join_command_continuations(body))
    return "\n".join(commands)


def sei_fit_planted_rules(meson_text: str) -> list[str]:
    """Extract planted rules from meson.build foreach rule : [...] after test('sei-fit')."""
    pos = meson_text.find("test('sei-fit'")
    if pos < 0:
        return []
    match = re.search(r"foreach\s+rule\s*:\s*\[([^\]]+)\]", meson_text[pos:])
    if not match:
        return []
    return re.findall(r"['\"]([A-Za-z0-9_-]+)['\"]", match.group(1))


def executed_command_tokens(executed: str) -> list[list[str]]:
    """Split executed run command lines into simple command token sequences."""
    commands: list[list[str]] = []
    delimiters = {"&&", "||", ";", "|"}
    for line in executed.splitlines():
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            continue
        current: list[str] = []
        for token in tokens:
            if token in delimiters:
                if current:
                    commands.append(current)
                    current = []
            else:
                current.append(token)
        if current:
            commands.append(current)
    return commands


PYTHON_INTERPRETER = re.compile(r"^(python(3(\.\d+)?)?|py)$")
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_check_test_skips_command(cmd: list[str]) -> bool:
    """True when cmd invokes check-test-skips.py directly or under a Python interpreter."""
    idx = 0
    while idx < len(cmd) and ENV_ASSIGNMENT.match(cmd[idx]):
        idx += 1
    if idx >= len(cmd):
        return False
    first = Path(cmd[idx]).name
    if PYTHON_INTERPRETER.match(first):
        idx += 1
        while idx < len(cmd) and cmd[idx].startswith("-"):
            if cmd[idx] == "-m" or cmd[idx].startswith("-m"):
                return False
            idx += 1
        if idx >= len(cmd):
            return False
        script = cmd[idx]
    else:
        script = cmd[idx]
    return Path(script).name == "check-test-skips.py"


def check_test_skips_requires(executed: str) -> list[set[str]]:
    """Extract --require values per check-test-skips.py invocation in executed commands."""
    invocations: list[set[str]] = []
    for cmd in executed_command_tokens(executed):
        if not _is_check_test_skips_command(cmd):
            continue
        requires: set[str] = set()
        i = 0
        while i < len(cmd):
            token = cmd[i]
            if token == "--require":  # noqa: S105 - argv token, not a credential
                if i + 1 < len(cmd):
                    requires.add(cmd[i + 1])
                    i += 1
            elif token.startswith("--require="):
                requires.add(token[len("--require=") :])
            i += 1
        invocations.append(requires)
    return invocations


def validate_ci_check_test_skips(
    relative: str, jobs: dict[str, str], meson_text: str | None = None
) -> list[str]:
    """Require every planted rule from meson.build in check-test-skips invocations."""
    if Path(relative).name != "ci.yml":
        return []
    if meson_text is None:
        meson, meson_errors = read_tracked_text(ROOT / "meson.build")
        if meson_errors:
            return meson_errors
        meson_text = meson
    rules = sei_fit_planted_rules(meson_text)
    if not rules:
        return [f"{relative}: no sei-fit planted rules found in meson.build"]
    errors: list[str] = []
    for name in SEI_FIT_CI_JOBS:
        if name not in jobs:
            errors.append(
                f"{relative}: job {name} must run check-test-skips.py with --require pelorus:sei-fit"
            )
    for name, block in jobs.items():
        executed = job_executed_run_commands(block)
        invocations = check_test_skips_requires(executed)
        relevant = [
            inv
            for inv in invocations
            if any(v.startswith("pelorus:sei-fit") for v in inv)
        ]
        if not relevant:
            if name in SEI_FIT_CI_JOBS:
                errors.append(
                    f"{relative}: job {name} must run check-test-skips.py with --require pelorus:sei-fit"
                )
            continue
        for inv in relevant:
            for target in ("sei-fit", *(f"sei-fit-planted-{r}" for r in rules)):
                expected = f"pelorus:{target}"
                if expected not in inv:
                    errors.append(
                        f"{relative}: job {name} is missing --require {expected}"
                    )
    return errors


def validate_windows_msvc_job(relative: str, block: str | None) -> list[str]:
    """ADR-0242: cl.exe and clang-cl build libpelorus under --werror and run the suite."""
    if block is None:
        return [f"{relative}: missing MSVC Windows job {WINDOWS_MSVC_JOB}"]
    prefix = f"{relative}: MSVC Windows job"
    errors: list[str] = []
    autocrlf = block.find("git config --global core.autocrlf false")
    checkout = block.find("uses: actions/checkout@")
    if autocrlf < 0 or autocrlf > checkout:
        errors.append(f"{prefix} must disable core.autocrlf before checkout")
    for action in USES_LINE.findall(block):
        if not action.startswith("./") and not re.fullmatch(
            r"[\w./-]+@[0-9a-f]{40}", action
        ):
            errors.append(f"{prefix} must pin {action} by full commit digest")
    for token in WINDOWS_MSVC_BLOCK_TOKENS:
        if token not in block:
            errors.append(f"{prefix} is missing {token}")
    executed = job_executed_run_commands(block)
    commands = executed_command_tokens(executed)
    requires = check_test_skips_requires(executed)
    for command in WINDOWS_MSVC_COMMANDS:
        if command.startswith("--require "):
            val = command[len("--require ") :].strip()
            if not any(val in reqs for reqs in requires):
                errors.append(f"{prefix} is missing {command}")
        else:
            want = shlex.split(command)
            if not any(cmd[: len(want)] == want for cmd in commands):
                errors.append(f"{prefix} is missing {command}")
    return errors


def validate_lavapipe_job(relative: str, block: str | None) -> list[str]:
    """Validate the lavapipe lane: draft stop first, bounded, pinned, guarded."""
    if block is None:
        return [f"{relative}: missing lavapipe job {LAVAPIPE_JOB}"]
    prefix = f"{relative}: lavapipe job"
    errors: list[str] = []
    steps = re.findall(r"^      - (?:name|uses):", block, re.MULTILINE)
    first = block.find("\n      - ")
    if first < 0 or not block[first + 1 :].lstrip().startswith(LAVAPIPE_DRAFT_STEP):
        errors.append(f"{prefix} must start with the draft stop step")
    if block.count(LAVAPIPE_DRAFT_GUARD) != len(steps) - 1:
        errors.append(f"{prefix} must guard every step after the draft stop with draft != true")
    timeout = re.search(r"^    timeout-minutes:\s*(\d+)\s*$", block, re.MULTILINE)
    if timeout is None or int(timeout.group(1)) > LAVAPIPE_MAX_TIMEOUT_MINUTES:
        errors.append(
            f"{prefix} must set timeout-minutes of at most {LAVAPIPE_MAX_TIMEOUT_MINUTES}"
        )
    for action in USES_LINE.findall(block):
        if not action.startswith("./") and not re.fullmatch(
            r"[\w./-]+@[0-9a-f]{40}", action
        ):
            errors.append(f"{prefix} must pin {action} by full commit digest")
    install_start = block.find("sudo apt-get install")
    install_end = block.find("\n      - name:", install_start)
    install = block[install_start:install_end] if install_start >= 0 else ""
    for package in LAVAPIPE_PACKAGES:
        if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(package)}(?![A-Za-z0-9_-])", install):
            errors.append(f"{prefix} must install {package}")
    for token in LAVAPIPE_TOKENS:
        if token not in block:
            errors.append(f"{prefix} is missing {token.strip()}")
    commands = executed_command_tokens(job_executed_run_commands(block))
    for command in LAVAPIPE_COMMANDS:
        if shlex.split(command) not in commands:
            errors.append(f"{prefix} is missing {command}")
    for token in LAVAPIPE_FORBIDDEN:
        if token in block:
            errors.append(f"{prefix} must not contain {token}")
    return errors


def validate_soak_defaults(relative: str, text: str) -> list[str]:
    """Reject any SOAK_ setting in ci.yml, so every CI soak runs the script defaults (issue #466)."""
    if SOAK_SETTING in text:
        return [f"{relative}: must not set {SOAK_SETTING} variables; the CI soak runs the script defaults"]
    return []


CI_CALL_USES = "uses: ./.github/workflows/ci.yml"
# ADR-0266: the first release job refuses a tag the forge reads as unverified or
# by another tagger; the ci call, and so everything after it, needs that job.
TAG_IDENTITY_JOB = "tag-identity"
TAG_IDENTITY_NEEDS = f"needs: {TAG_IDENTITY_JOB}"
# The whole job is agreed text, so no added key, step or command can hide a
# refused tag. The update bot may move the action pin and the runner version.
TAG_IDENTITY_TEXT = """\
  tag-identity:
    runs-on: ubuntu-<version>
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@<pin>
        with:
          persist-credentials: false
      - name: Load build configuration
        uses: ./.github/actions/load-build-config
      - name: Tag is verified and by the declared tagger
        if: startsWith(github.ref, 'refs/tags/')
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          python3 -I scripts/release/check-tag-identity.py forge "$GITHUB_REF_NAME" \\
            --sha "$GITHUB_SHA" --repo "$GITHUB_REPOSITORY"
"""
RELEASE_ALLOWED_TOP_KEYS = frozenset({"name", "on", "permissions", "jobs"})
TAG_GUARD = "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')"
# ADR-0169: release.yml calls the reusable release build, which builds, attests
# SLSA provenance, writes the SBOM and signs SHA256SUMS in one job; the publish
# job only downloads those files and creates the release on a tag push.
RELEASE_BUILD_CALL_USES = "uses: ./.github/workflows/release-build.yml"
RELEASE_BUILD_JOB = "build"
PUBLISH_JOB = "publish"
RELEASE_FILE_STEM = "pelorus-ffmpeg-patches-${artifact_label}"
RELEASE_ASSETS = (
    f'"{RELEASE_FILE_STEM}.tar.gz"',
    f'"{RELEASE_FILE_STEM}.spdx.json"',
    f'"{RELEASE_FILE_STEM}.provenance.sigstore.json"',
    "SHA256SUMS \\",
    "SHA256SUMS.sigstore.json",
)
# In file order: an attestation counts as SLSA Build Level 3 only when a build
# step of its own job runs before it (Praetor internal/forge MeasureProvenance).
RELEASE_BUILD_ORDER = (
    "run: meson setup --werror build",
    "run: make build BUILD_DIR=build",
    "name: Release tag shape and rc numbering",
    "name: Tag matches the project version",
    "name: Candidate legs are green on this commit",
    "name: Package the FFmpeg patch stack",
    "uses: anchore/sbom-action@",
    "uses: actions/attest-build-provenance@",
    "run: cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json SHA256SUMS",
    "cosign verify-blob",
    "uses: actions/upload-artifact@",
)
RELEASE_BUILD_TOKENS = (
    "actions: read",
    "prerelease: ${{ steps.tag.outputs.prerelease }}",
    "id-token: write",
    "attestations: write",
    "upload-artifact: false",
    "upload-release-assets: false",
    "format: spdx-json",
    '--certificate-identity-regexp "$identity"',
    'identity="^${GITHUB_SERVER_URL//./\\\\.}/${GITHUB_REPOSITORY//./\\\\.}/\\.github/workflows/release-build\\.yml@"',
    "--certificate-oidc-issuer https://token.actions.githubusercontent.com",
    "GITHUB_REF_NAME//\\//-",
    "ARTIFACT_LABEL",
)
# Any of these before the attestation would make it attest files the job did
# not build (Level 2); the reusable release build uses none of them.
RELEASE_BUILD_IMPORTS = ("actions/download-artifact", "actions/cache", "gh run download")


def is_job_call(block: str) -> bool:
    """True when a job calls a reusable workflow of this repository."""
    return re.search(r"^    uses: \./\.github/workflows/", block, re.MULTILINE) is not None


def workflow_triggers(text: str) -> list[str]:
    """The event names of the top-level `on:` mapping, in file order."""
    match = re.search(r"^on:[ ]*\n(?P<body>(?:(?:[ ]+.*|[ ]*)\n)+)", text, re.MULTILINE)
    if match is None:
        return []
    return re.findall(r"^  ([A-Za-z_]+):", match.group("body"), re.MULTILINE)


def is_reusable_ci_call(block: str) -> bool:
    """True when a job only calls ci.yml, at most after the tag identity job."""
    body = [
        line.strip()
        for line in block.splitlines()[1:]
        if line.strip() and not line.strip().startswith("#")
    ]
    return body in ([CI_CALL_USES], [TAG_IDENTITY_NEEDS, CI_CALL_USES])


def job_needs(block: str) -> set[str]:
    """Names in a job's `needs:` (scalar, flow list or block list)."""
    inline = re.search(
        r"^    needs:[ ]*(?P<value>[^\s#].*?)\s*(?:#.*)?$", block, re.MULTILINE
    )
    if inline:
        return set(re.findall(r"[A-Za-z0-9_-]+", inline.group("value")))
    listed = re.search(
        r"^    needs:[ ]*(?:#.*)?\n(?P<body>(?:      -[ ]+\S.*\n?)+)",
        block,
        re.MULTILINE,
    )
    if listed:
        return set(
            re.findall(
                r"^      -[ ]+([A-Za-z0-9_-]+)", listed.group("body"), re.MULTILINE
            )
        )
    return set()


def _tag_identity_text(block: str) -> str:
    """Return the job without comments, its pin and runner version left open."""
    lines = [
        line
        for line in block.splitlines(keepends=True)
        if line.strip() and not line.lstrip().startswith("#")
    ]
    text = re.sub(
        r"(?m)(actions/checkout@)[0-9a-f]{40} # v[0-9.]+$", r"\1<pin>", "".join(lines)
    )
    return re.sub(r"(?m)^(    runs-on: ubuntu-)[0-9.]+$", r"\1<version>", text)


def _validate_tag_identity(
    relative: str, text: str, jobs: dict[str, str], calls: list[str]
) -> list[str]:
    """ADR-0266: the tag identity job runs its check and precedes the ci call."""
    errors = [
        f"{relative}: release.yml must not set top-level {key}"
        for key in _mapping_keys(text, 0)
        if key not in RELEASE_ALLOWED_TOP_KEYS
    ]
    if _tag_identity_text(jobs.get(TAG_IDENTITY_JOB, "")) != TAG_IDENTITY_TEXT:
        errors.append(
            f"{relative}: job {TAG_IDENTITY_JOB} must check the pushed tag on the forge "
            "with the text in TAG_IDENTITY_TEXT"
        )
    if any(TAG_IDENTITY_JOB not in job_needs(jobs[name]) for name in calls):
        errors.append(f"{relative}: the ci call must need {TAG_IDENTITY_JOB}")
    # is_reusable_ci_call already refuses any extra key on the ci call.
    if re.search(r"^    if:", jobs.get(RELEASE_BUILD_JOB, ""), re.MULTILINE):
        errors.append(
            f"{relative}: job {RELEASE_BUILD_JOB} must not run after a refused tag"
        )
    return errors


def _validate_release_gate(relative: str, text: str, jobs: dict[str, str]) -> list[str]:
    """A14/A15 + ADR-0169: CI call -> release build call -> tag-only publish."""
    errors: list[str] = []
    calls = [name for name, block in jobs.items() if is_reusable_ci_call(block)]
    if not calls:
        errors.append(f"{relative}: missing job that calls ./.github/workflows/ci.yml")
    errors.extend(_validate_tag_identity(relative, text, jobs, calls))
    build = jobs.get(RELEASE_BUILD_JOB, "")
    if RELEASE_BUILD_CALL_USES not in build:
        errors.append(
            f"{relative}: job {RELEASE_BUILD_JOB} must call "
            "./.github/workflows/release-build.yml"
        )
    if calls and not set(calls) & job_needs(build):
        errors.append(
            f"{relative}: release build job must list the ci call "
            f"({', '.join(calls)}) in needs"
        )
    publish = jobs.get(PUBLISH_JOB, "")
    if RELEASE_BUILD_JOB not in job_needs(publish):
        errors.append(f"{relative}: publish job must need the release build")
    if f"    {TAG_GUARD}\n" not in publish:
        errors.append(f"{relative}: publish job must run only on a v* tag push")
    for token in (
        "uses: actions/download-artifact@",
        "needs.build.outputs.artifact-name",
        "gh release create",
        "GITHUB_REF_NAME//\\//-",
        "PRERELEASE: ${{ needs.build.outputs.prerelease }}",
        "true) kind=(--prerelease --latest=false) ;;",
        "false) kind=() ;;",
        '"${kind[@]}"',
        "*) echo \"::error::release build did not classify",
        "gh release view",
        "--json isPrerelease",
    ) + RELEASE_ASSETS:
        if token not in publish:
            errors.append(f"{relative}: publish job is missing {token}")
    if "uses: actions/checkout@" in publish:
        errors.append(f"{relative}: publish job must publish the attested files only")
    writers = [n for n, b in jobs.items() if "contents: write" in b]
    if writers != [PUBLISH_JOB]:
        errors.append(f"{relative}: only the publish job may hold contents: write")
    return errors


def _validate_tag_version_step(relative: str, block: str) -> list[str]:
    """A15: a tag push fails unless the tag equals the meson.build version."""
    step = block.find("name: Tag matches the project version")
    if step < 0:
        return [f"{relative}: release build is missing the tag==version step"]
    end = block.find("\n      - name:", step)
    body = block[step:] if end < 0 else block[step:end]
    return [
        f"{relative}: tag==version step is missing {token}"
        for token in (
            TAG_GUARD,
            "GITHUB_REF_NAME#v",
            "meson introspect --projectinfo build",
            "::error::",
            "exit 1",
            "python3 -I scripts/release/verify-release.py version",
            "--meson-version",
            "libpelorus/include/pelorus/pelorus.h",
        )
        if token not in body
    ]


def _step_body(block: str, name: str) -> str | None:
    """The text of one named step, up to the next step; None when absent."""
    start = block.find(f"name: {name}")
    if start < 0:
        return None
    end = block.find("\n      - ", start)
    return block[start:] if end < 0 else block[start:end]


def _validate_rc_steps(relative: str, block: str) -> list[str]:
    """ADR-0176: tag shape, rc numbering and candidate legs before any build output."""
    errors: list[str] = []
    shape = _step_body(block, "Release tag shape and rc numbering")
    if shape is None:
        return [f"{relative}: release build is missing the tag shape and rc numbering step"]
    for token in (
        "id: tag",
        TAG_GUARD.removeprefix("if: "),
        "git ls-remote --tags --refs origin",
        "test -s",
        "python3 -I scripts/release/verify-release.py tag",
        "--tags-file",
        'gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/releases?per_page=100"',
        "--releases-file",
        "set -o pipefail",
        "GITHUB_OUTPUT",
    ):
        if token not in shape:
            errors.append(f"{relative}: tag shape step is missing {token}")
    legs = _step_body(block, "Candidate legs are green on this commit")
    if legs is None:
        return errors + [f"{relative}: release build is missing the candidate legs step"]
    for token in (
        "steps.tag.outputs.prerelease == 'true'",
        TAG_GUARD.removeprefix("if: ").split(" && ")[0],
        "python3 -I scripts/release/check-candidate-legs.py",
        '--sha "$GITHUB_SHA"',
        "dist/CANDIDATE_LEGS.json",
        "GH_TOKEN: ${{ github.token }}",
    ):
        if token not in legs:
            errors.append(f"{relative}: candidate legs step is missing {token}")
    return errors


def _validate_release_notes_step(relative: str, block: str) -> list[str]:
    """Release notes come from the "## [<version>]" section, never [Unreleased]."""
    step = block.find("name: Extract release notes")
    if step < 0:
        return [f"{relative}: release build is missing the release notes step"]
    end = block.find("\n      - name:", step)
    body = block[step:] if end < 0 else block[step:end]
    errors = [
        f"{relative}: release notes step is missing {token}"
        for token in (
            "meson introspect --projectinfo build",
            "scripts/release/extract-release-notes.sh",
            '"$project_version"',
        )
        if token not in body
    ]
    if "UNRELEASED" in body or "Unreleased" in body:
        errors.append(f"{relative}: release notes step must not read [Unreleased]")
    return errors


def _validate_patch_notice(relative: str, block: str) -> list[str]:
    """#236: the patch archive carries a NOTICE that names the repository and the commit."""
    notice = _step_body(block, "Notice for the patch archive")
    package = _step_body(block, "Package the FFmpeg patch stack")
    if notice is None or package is None:
        return [f"{relative}: release build is missing the patch archive notice step"]
    errors = [
        f"{relative}: patch archive notice step is missing {token}"
        for token in ("bash scripts/release/write-patch-notice.sh", '"$GITHUB_REF_NAME" "$GITHUB_SHA"')
        if token not in notice
    ]
    if block.find("name: Notice for the patch archive") > block.find("name: Package the FFmpeg patch stack"):
        errors.append(f"{relative}: the patch archive notice must be written before the archive")
    if 'NOTICE' not in package or "LICENSES/LGPL-2.1-or-later.txt" not in package or "LICENSES/EUPL-1.2.txt" not in package:
        errors.append(f"{relative}: the patch archive must ship NOTICE and both licence texts")
    return errors


def _validate_release_build(relative: str, text: str, jobs: dict[str, str]) -> list[str]:
    """ADR-0169: build, SBOM, Level 3 attestation and cosign in one called job."""
    errors: list[str] = []
    if workflow_triggers(text) != ["workflow_call"]:
        errors.append(f"{relative}: release-build.yml must be triggered by workflow_call only")
    block = jobs.get(RELEASE_BUILD_JOB)
    if block is None:
        return errors + [f"{relative}: missing job {RELEASE_BUILD_JOB}"]
    errors.extend(_validate_rc_steps(relative, block))
    errors.extend(_validate_tag_version_step(relative, block))
    errors.extend(_validate_release_notes_step(relative, block))
    errors.extend(_validate_patch_notice(relative, block))
    for token in RELEASE_BUILD_TOKENS:
        if token not in block:
            errors.append(f"{relative}: release build is missing {token}")
    for token in RELEASE_BUILD_IMPORTS:
        if token in text:
            errors.append(f"{relative}: release build must not use {token}")
    positions = [block.find(token) for token in RELEASE_BUILD_ORDER]
    for token, position in zip(RELEASE_BUILD_ORDER, positions):
        if position < 0:
            errors.append(f"{relative}: release build is missing {token}")
    found = [position for position in positions if position >= 0]
    if found != sorted(found):
        errors.append(
            f"{relative}: release build steps are out of order (expected: "
            + " -> ".join(RELEASE_BUILD_ORDER)
            + ")"
        )
    return errors


# The load step selects its keys with one grep; a shell loop over the file
# has no scalar bound (HISS-02).
LOAD_STEP_LOOP = re.compile(r"^\s*(?:while|until|for)\s", re.MULTILINE)
LOAD_STEP_APPEND = re.compile(r'>>\s*"?\$GITHUB_ENV"?')
LOAD_STEP_GREP = re.compile(r"\bgrep\b")


def _step_text(block: str, start: int) -> str:
    """The text of the step holding offset `start`, up to the next step.

    The next step is the next list item at this step's dash indent, whatever
    its first key (`- id:`, `- run:`, `- name:`, `- uses:`).
    """
    line_start = block.rfind("\n", 0, start) + 1
    line = block[line_start:start]
    indent = len(line) - len(line.lstrip(" "))
    if not line.lstrip(" ").startswith("- "):
        indent -= 2
    following = re.compile(rf"^ {{{indent}}}- ", re.MULTILINE).search(block, start)
    return block[start : following.start() if following else len(block)]


def _step_block(text: str, first_line: str, prefix: str = "      - ") -> str:
    """The whole step whose item line is `prefix + first_line`; "" when absent.

    Self-tests derive step text from the workflow under test, so a Renovate
    action bump never strands a spelled digest (ADR-0170).
    """
    idx = text.find(prefix + first_line)
    if idx < 0:
        return ""
    return prefix + _step_text(text, idx + len(prefix))


LOAD_CONFIG_ACTION = (
    ROOT / ".github" / "actions" / "load-build-config" / "action.yml"
)
LOAD_CONFIG_ACTION_USES = "uses: ./.github/actions/load-build-config"
LOAD_ACTION_TOKENS = (
    "name: Load build configuration",
    "using: composite",
    "shell: bash",
    "build-config.env",
    "FFMPEG_REMOTE",
    "FFMPEG_TAG",
    "FFMPEG_COMMIT",
    "GO_VERSION",
    "GITHUB_ENV",
)
FORBIDDEN_LOAD_CONFIG_TRIGGERS = ("pull_request_target", "workflow_run")
INLINE_BUILD_CONFIG_APPEND = re.compile(
    r'build-config\.env[^\n]*>>\s*"?\$\{?GITHUB_ENV\}?"?'
)


def _action_run_lines(text: str) -> list[str]:
    """Lines of all run: blocks in the action, preserving indentation and comments."""
    lines = text.splitlines()
    run_lines: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if match:
            indent = len(match.group(1))
            first = match.group(2).strip()
            if first and not first.startswith(("|", ">")):
                run_lines.append(first)
            i += 1
            while i < len(lines):
                sub = lines[i]
                if sub.strip() and (len(sub) - len(sub.lstrip(" "))) <= indent:
                    break
                if sub.strip():
                    run_lines.append(sub.strip())
                i += 1
            continue
        i += 1
    return run_lines


def validate_load_config_action_text(relative: str, text: str) -> list[str]:
    """Validate the composite action that loads build-config.env into GITHUB_ENV."""
    errors = [
        f"{relative}: build-config action is missing {token}"
        for token in LOAD_ACTION_TOKENS
        if token not in text
    ]
    if not LOAD_STEP_APPEND.search(text):
        errors.append(f'{relative}: build-config action is missing >> "$GITHUB_ENV"')
    if not LOAD_STEP_GREP.search(text):
        errors.append(f"{relative}: build-config action is missing grep")
    if LOAD_STEP_LOOP.search(text):
        errors.append(
            f"{relative}: build-config action must not loop; "
            "select the keys with one grep"
        )
    run_lines = _action_run_lines(text)
    export_lines = [
        line
        for line in run_lines
        if LOAD_STEP_GREP.search(line) and LOAD_STEP_APPEND.search(line)
    ]
    if any(
        line.startswith(("#", '"', "'")) or re.match(r"^\s*(?:echo|printf)\b", line)
        for line in export_lines
    ):
        errors.append(
            f"{relative}: build-config action must execute the export; "
            "export inside echo, printf, quotes or comment is refused"
        )
    executing = [
        line
        for line in run_lines
        if re.match(r"^\s*grep\b", line)
        and LOAD_STEP_APPEND.search(line)
        and "build-config.env" in line
        and all(
            k in line
            for k in ("FFMPEG_REMOTE", "FFMPEG_TAG", "FFMPEG_COMMIT", "GO_VERSION")
        )
        and not LOAD_STEP_LOOP.search(line)
    ]
    if not executing:
        errors.append(
            f"{relative}: build-config action must execute the export in run: body"
        )
    return errors


def workflow_on_section(text: str) -> str:
    """Return the uncommented lines of the top-level `on:` section."""
    match = re.search(
        r"^(?:on|'on'|\"on\")[ \t]*:[ ]*(?P<rest>[^\n]*\n(?:(?:[ ]+[^\n]*|[ ]*)\n)*)",
        text,
        re.MULTILINE,
    )
    if match is None:
        return ""
    return "\n".join(
        line.split("#", 1)[0]
        for line in match.group("rest").splitlines()
        if not line.lstrip().startswith("#")
    )


def _validate_load_config_triggers(relative: str, text: str) -> list[str]:
    """Refuse pull_request_target and workflow_run in workflows using load-build-config."""
    if ".github/actions/load-build-config" not in text and not re.search(
        r"uses:\s*\./\.github/workflows/", text
    ):
        return []
    on_section = workflow_on_section(text)
    return [
        f"{relative}: workflow using {LOAD_CONFIG_ACTION_USES} or a local reusable workflow must not trigger on {trigger}"
        for trigger in FORBIDDEN_LOAD_CONFIG_TRIGGERS
        if re.search(rf"\b{re.escape(trigger)}\b", on_section)
    ]


def _validate_no_inline_build_config(relative: str, text: str) -> list[str]:
    """Reject inline build-config.env >> GITHUB_ENV and unsafe triggers on action callers."""
    errors: list[str] = []
    for name, block in workflow_job_blocks(text).items():
        executed = job_executed_run_commands(block)
        if "build-config.env" in executed and LOAD_STEP_APPEND.search(executed):
            errors.append(
                f'{relative}: job {name} must not inline build-config.env >> "$GITHUB_ENV"; '
                f"use {LOAD_CONFIG_ACTION_USES}"
            )
    if not errors and INLINE_BUILD_CONFIG_APPEND.search(text):
        errors.append(
            f'{relative}: must not inline build-config.env >> "$GITHUB_ENV"; '
            f"use {LOAD_CONFIG_ACTION_USES}"
        )
    errors.extend(_validate_load_config_triggers(relative, text))
    return errors


def _step_uses(step: str) -> str | None:
    """Return the step's own uses: target, or None if not a uses step."""
    lines = step.splitlines()
    step_indent: int | None = None
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if step_indent is None:
            step_indent = indent
        if indent == step_indent:
            if stripped.startswith("uses:"):
                target = stripped[len("uses:") :].strip()
                return target.split("#", 1)[0].strip()
            if stripped.startswith("run:"):
                return None
    return None


def _step_name(step: str) -> str | None:
    """Return the step's own name: value, or None if it has none.

    Only a key at the step's own indent counts (dash column + 2); a comment,
    or a run: block line naming a step, does not.
    """
    lines = step.splitlines()
    if not lines:
        return None
    key_indent = len(lines[0]) - len(lines[0].lstrip(" ")) + 2
    keys = [lines[0].lstrip(" ")[2:]] + [line[key_indent:] for line in lines[1:] if len(line) - len(line.lstrip(" ")) == key_indent]
    for key in keys:
        if key.startswith("name:"):
            return key[len("name:") :].split(" #", 1)[0].strip().strip("'\"")
    return None


TESTER_PUBLISH_ACTIONS_DIR = ".actions"
ACTIONS_CHECKOUT_SPARSE = re.compile(
    r"^[ ]+sparse-checkout:[ ]*\.github/actions[ ]*(?:#.*)?$", re.MULTILINE
)
ACTIONS_CHECKOUT_REF = re.compile(
    r"^[ ]+ref:[ ]*\$\{\{ github\.sha \}\}[ ]*(?:#.*)?$", re.MULTILINE
)
ACTIONS_CHECKOUT_PERSIST = re.compile(
    r"^[ ]+persist-credentials:[ ]*false[ ]*(?:#.*)?$", re.MULTILINE
)
ACTIONS_CHECKOUT_WITH = re.compile(
    r"^([ ]+)with:[ ]*(?:#.*)?$", re.MULTILINE
)


def _extract_actions_checkout(block: str) -> tuple[str, list[str], int] | None:
    """Find the sparse actions checkout step in publish job, returning (path, errors, start)."""
    matches = list(
        re.finditer(
            r"uses: actions/checkout@[^\n]*\n(?P<with>(?:[ ]+(?!- )\S[^\n]*\n)*)", block
        )
    )
    for match in matches:
        step_tail = match.group("with")
        with_match = ACTIONS_CHECKOUT_WITH.search(step_tail)
        if with_match:
            with_indent = len(with_match.group(1))
            remainder = step_tail[with_match.end() :].lstrip("\r\n")
            lines: list[str] = []
            for line in remainder.splitlines(keepends=True):
                indent = len(line) - len(line.lstrip(" "))
                if indent <= with_indent:
                    break
                lines.append(line)
            with_block = "".join(lines)
        else:
            with_block = ""
        if ACTIONS_CHECKOUT_SPARSE.search(with_block):
            errs: list[str] = []
            if not ACTIONS_CHECKOUT_REF.search(with_block):
                errs.append("actions checkout must set ref: ${{ github.sha }}")
            if not ACTIONS_CHECKOUT_PERSIST.search(with_block):
                errs.append("actions checkout must set persist-credentials: false")
            path_match = re.search(r"^\s+path:\s*([^\s#]+)", with_block, re.MULTILINE)
            if not path_match:
                errs.append("actions checkout must set path")
                path = TESTER_PUBLISH_ACTIONS_DIR
            else:
                path = path_match.group(1).strip()
            if path != TESTER_PUBLISH_ACTIONS_DIR:
                errs.append(f"actions checkout must set path: {TESTER_PUBLISH_ACTIONS_DIR}")
            return path, errs, match.start()
    return None


def _target_checkout_offsets(block: str, actions_start: int) -> list[int]:
    """Find every uses: actions/checkout@ offset in block other than actions_start."""
    return [
        match.start()
        for match in re.finditer(r"uses: actions/checkout@", block)
        if match.start() != actions_start
    ]


def _validate_load_step(relative: str, name: str, block: str) -> list[str]:
    """A job loads build-config.env after checkout via the local composite action."""
    errors: list[str] = []
    checkout = block.find("uses: actions/checkout@")
    load = block.find("name: Load build configuration")
    if checkout < 0 or load < checkout:
        errors.append(f"{relative}: job {name} must load build-config.env after checkout")
    if load < 0:
        return errors
    step = _step_text(block, load)
    if "build-config.env" in step or LOAD_STEP_APPEND.search(step):
        errors.append(
            f'{relative}: job {name} must not inline build-config.env >> "$GITHUB_ENV"; '
            f"use {LOAD_CONFIG_ACTION_USES}"
        )

    is_tester_publish_publish = (
        Path(relative).name == "tester-publish.yml" and name == "publish"
    )
    if is_tester_publish_publish:
        actions_checkout = _extract_actions_checkout(block)
        if not actions_checkout:
            errors.append(
                f"{relative}: job {name} must check out workflow actions (.github/actions) "
                "at github.sha into a separate path"
            )
            expected_action = f"./{TESTER_PUBLISH_ACTIONS_DIR}/.github/actions/load-build-config"
        else:
            actions_path, errs, actions_start = actions_checkout
            errors.extend(f"{relative}: job {name} {err}" for err in errs)
            if any(
                offset > actions_start
                for offset in _target_checkout_offsets(block, actions_start)
            ):
                errors.append(
                    f"{relative}: job {name} target checkout must precede the actions checkout"
                )
            if actions_start > load:
                errors.append(
                    f"{relative}: job {name} actions checkout must precede Load build configuration"
                )
            expected_action = f"./{actions_path}/.github/actions/load-build-config"
    else:
        expected_action = "./.github/actions/load-build-config"

    step_uses = _step_uses(step)
    if step_uses != expected_action:
        errors.append(
            f"{relative}: job {name} build-config step is missing uses: {expected_action}"
        )
    return errors


def _validate_workflow_structure_and_jobs(
    relative: str, text: str, jobs: dict[str, str]
) -> list[str]:
    """Validate workflow tokens, job runner pins, load steps, and receipts.

    Checks workflow text for forbidden tokens and copied FFmpeg release
    tags, requires each job to run on exactly its pinned runner and to load
    build-config.env (reusable-workflow calls and the release publish job
    are skipped), and requires non-release workflows to record the
    environment receipt tokens. Returns the list of error strings.
    """
    errors: list[str] = []
    forbidden = (
        "ubuntu-latest",
        "windows-latest",
        "packages.lunarg.com",
        "vulkan-sdk",
        "/home/kilian/",
    )
    for token in forbidden:
        if token in text:
            errors.append(f"{relative}: forbidden workflow token {token}")
    if RELEASE_TAG.search(text):
        errors.append(f"{relative}: contains a copied FFmpeg release tag")
    errors.extend(_validate_no_inline_build_config(relative, text))

    is_ci = Path(relative).name == "ci.yml"
    is_release = Path(relative).name == "release.yml"
    for name, block in jobs.items():
        if is_job_call(block):
            continue  # a reusable-workflow call has no runner or steps of its own
        runner = CI_JOB_RUNNERS.get(name, "ubuntu-26.04") if is_ci else "ubuntu-26.04"
        runners = re.findall(r"^\s+runs-on:\s*([^\s#]+)", block, re.MULTILINE)
        if runners != [runner]:
            errors.append(f"{relative}: job {name} must run exactly on {runner}")
        if is_release and name == PUBLISH_JOB:
            continue  # publishes the release build's files; no checkout, no build
        errors.extend(_validate_load_step(relative, name, block))
    for token in (
        "ImageOS",
        "ImageVersion",
        "/etc/os-release",
        "glslc --version",
        "glslangValidator --version",
    ):
        if token not in text and not is_release:
            errors.append(f"{relative}: environment receipt is missing {token}")
    return errors


def _validate_workflow_native_packages(
    relative: str, jobs: dict[str, str]
) -> list[str]:
    errors: list[str] = []
    build_jobs = {
        "ci.yml": ("core", "ffmpeg-stack", LAVAPIPE_JOB, "sanitizers"),
        "release-build.yml": (RELEASE_BUILD_JOB,),
    }.get(Path(relative).name, ())
    for name in build_jobs:
        block = jobs.get(name)
        if block is None:
            errors.append(f"{relative}: missing build/test job {name}")
            continue
        install_start = block.find("sudo apt-get install")
        install_end = block.find("\n      - name:", install_start)
        install = (
            block[install_start:]
            if install_end < 0
            else block[install_start:install_end]
        )
        for package in ("glslc", "glslang-tools"):
            if not re.search(
                rf"(?<![A-Za-z0-9_-]){re.escape(package)}(?![A-Za-z0-9_-])",
                install,
            ):
                errors.append(
                    f"{relative}: job {name} must install native package {package}"
                )
    return errors


def _validate_ci_ffmpeg_job(relative: str, ffmpeg: str) -> list[str]:
    """Validate tokens required in the ffmpeg-stack workflow job."""
    errors: list[str] = []
    for token in (
        "libvulkan-dev",
        "libvpl-dev",
        "libaom-dev",
        "libsvtav1enc-dev",
        "libffmpeg-nvenc-dev",
        "refs/tags/${FFMPEG_TAG}^{commit}",
        '"$FFMPEG_COMMIT"',
        "ffmpeg-patches/generate.sh",
        "ffmpeg-patches/test/build-and-run.sh",
        *SERIES_WORKFLOW_TOKENS,
        "scripts/fetch-ffmpeg-series.sh --self-test",
    ):
        if token not in ffmpeg:
            errors.append(f"{relative}: FFmpeg job is missing {token}")
    return errors


def _validate_docs_pr_render_step(relative: str, docs: str) -> list[str]:
    """ADR-0251: docs job must check changelog render debt on pull requests."""
    errors: list[str] = []
    matching = [
        step for _, step in _job_steps(docs) if _step_name(step) == DOCS_PR_RENDER_STEP
    ]
    if len(matching) != 1:
        return [
            f"{relative}: docs job needs exactly one step named {DOCS_PR_RENDER_STEP!r}"
        ]
    step = matching[0]
    commands = _step_commands(step)
    if commands != [DOCS_PR_RENDER_COMMAND]:
        errors.append(
            f"{relative}: docs job step {DOCS_PR_RENDER_STEP!r} must run "
            f"{DOCS_PR_RENDER_COMMAND!r} as the only command of its run: key"
        )
    keys = [key.split(" #", 1)[0].strip() for key in _step_keys(step)]
    if DOCS_PR_RENDER_IF not in keys:
        errors.append(
            f"{relative}: docs job step {DOCS_PR_RENDER_STEP!r} must set "
            f"{DOCS_PR_RENDER_IF!r}"
        )
    step_keys = [raw_key.split(":", 1)[0].strip() for raw_key in _step_keys(step)]
    for k in step_keys:
        if k not in DOCS_PR_RENDER_ALLOWED_STEP_KEYS:
            msg = f"{relative}: docs job step {DOCS_PR_RENDER_STEP!r} must not set {k}"
            if msg not in errors:
                errors.append(msg)
    for repeated in _repeated_keys(step_keys):
        errors.append(
            f"{relative}: docs job step {DOCS_PR_RENDER_STEP!r} sets {repeated} more than once"
        )
    errors.extend(
        _dev_image_step_conditions(
            relative, "docs", DOCS_PR_RENDER_STEP, step, allowed_if=DOCS_PR_RENDER_IF
        )
    )
    return errors


def _mapping_keys(text: str, indent: int) -> list[str]:
    """Every non-comment line at exactly indent columns, cut at its first colon.

    Quoted keys and `<<:` merge keys come back as written, so an allow-list
    over the result refuses them instead of missing them.
    """
    keys: list[str] = []
    for line in text.splitlines():
        body = line[indent:]
        if line[:indent].strip(" ") or not body or body[0] in " #":
            continue
        keys.append(body.split(":", 1)[0].strip())
    return keys


def _repeated_keys(keys: Iterable[str]) -> list[str]:
    """Keys in an iterable appearing more than once, in order of first repeat."""
    seen: set[str] = set()
    repeated: list[str] = []
    for key in keys:
        if key in seen:
            if key not in repeated:
                repeated.append(key)
        else:
            seen.add(key)
    return repeated


def _validate_docs_job_keys(relative: str, docs: str) -> list[str]:
    """ADR-0251: the docs job sets only its allow-listed keys (no execution overrides)."""
    keys = _mapping_keys("\n".join(docs.splitlines()[1:]), 4)
    errors = [
        f"{relative}: docs job must not set {key}"
        for key in keys
        if key not in DOCS_JOB_ALLOWED_KEYS
    ]
    for repeated in _repeated_keys(keys):
        errors.append(f"{relative}: docs job sets {repeated} more than once")
    return errors


def _validate_ci_top_keys(relative: str, text: str) -> list[str]:
    """ADR-0251: ci.yml sets only its allow-listed top-level keys."""
    keys = _mapping_keys(text, 0)
    errors = [
        f"{relative}: ci.yml must not set top-level {key}"
        for key in keys
        if key not in CI_WORKFLOW_ALLOWED_TOP_KEYS
    ]
    for repeated in _repeated_keys(keys):
        errors.append(f"{relative}: ci.yml sets top-level {repeated} more than once")
    return errors


def _validate_ci_docs_job(relative: str, docs: str) -> list[str]:
    """Validate actionlint and go toolchain pins in the docs workflow job."""
    errors: list[str] = []
    errors.extend(_validate_docs_job_keys(relative, docs))
    for token in (
        ACTIONLINT_GO_STEP,
        "go-version: ${{ env.GO_VERSION }}",
    ):
        if token not in docs:
            errors.append(f"{relative}: docs job is missing {token}")
    load_pos, _ = _first_step_using(docs, lambda t: t == LOAD_CONFIG_ACTION_TARGET)
    setup_pos, _ = _first_step_using(docs, lambda t: t.startswith("actions/setup-go@"))
    if load_pos < 0 or (setup_pos >= 0 and load_pos > setup_pos):
        errors.append(
            f"{relative}: docs job must run {LOAD_CONFIG_ACTION_USES} before setup-go"
        )
    if docs.count("actions/setup-go@") != 1 or SETUP_GO_PIN.search(docs) is None:
        errors.append(
            f"{relative}: docs job must pin actions/setup-go once by full commit "
            "digest with its `# vX.Y.Z` release comment"
        )
    if docs.count("actionlint/cmd/actionlint@") != 1 or ACTIONLINT_RUN.search(docs) is None:
        errors.append(
            f"{relative}: docs job must run actionlint once as "
            "`go run github.com/rhysd/actionlint/cmd/actionlint@vX.Y.Z` "
            "(exact release tag)"
        )
    go_versions = [
        match.group(1).strip()
        for match in re.finditer(r"^[ ]*go-version:\s*(.*?)\s*$", docs, re.MULTILINE)
    ]
    if go_versions != ["${{ env.GO_VERSION }}"]:
        errors.append(
            f"{relative}: docs job must set exactly one go-version, "
            f"'${{{{ env.GO_VERSION }}}}' (found {go_versions})"
        )
    errors.extend(_validate_docs_pr_render_step(relative, docs))
    return errors


def _validate_workflow_specialized_jobs(
    relative: str, text: str, jobs: dict[str, str], meson_text: str | None = None
) -> list[str]:
    """Validate specialized workflow jobs in ci.yml and release workflows; returns errors."""
    errors: list[str] = []
    rel_name = Path(relative).name
    if rel_name == "ci.yml":
        if not re.search(r"^  workflow_call:", text, re.MULTILINE):
            errors.append(f"{relative}: ci.yml must declare workflow_call for release")
        errors.extend(_validate_ci_top_keys(relative, text))
        errors.extend(_validate_ci_ffmpeg_job(relative, jobs.get("ffmpeg-stack", "")))
        errors.extend(_validate_ci_docs_job(relative, jobs.get("docs", "")))
        errors.extend(validate_windows_job(relative, jobs.get(WINDOWS_JOB)))
        errors.extend(validate_windows_msvc_job(relative, jobs.get(WINDOWS_MSVC_JOB)))
        errors.extend(validate_lavapipe_job(relative, jobs.get(LAVAPIPE_JOB)))
        errors.extend(validate_soak_defaults(relative, text))
        errors.extend(
            validate_ci_check_test_skips(relative, jobs, meson_text=meson_text)
        )
    elif rel_name == "release.yml":
        if "workflow_dispatch:" not in text:
            errors.append(f"{relative}: release gate needs workflow_dispatch")
        errors.extend(_validate_release_gate(relative, text, jobs))
    elif rel_name == "release-build.yml":
        errors.extend(_validate_release_build(relative, text, jobs))
    return errors


def validate_workflow_text(
    relative: str, text: str, meson_text: str | None = None
) -> list[str]:
    """Validate the pinned runner, toolchain, and shared FFmpeg workflow contract."""
    jobs = workflow_job_blocks(text)
    if not jobs:
        return [f"{relative}: no jobs found"]
    return (
        _validate_job_names(relative, text)
        + _validate_workflow_structure_and_jobs(relative, text, jobs)
        + _validate_workflow_native_packages(relative, jobs)
        + _validate_workflow_specialized_jobs(relative, text, jobs, meson_text=meson_text)
    )


def validate_workflows() -> list[str]:
    """Validate all hosted workflow consumers of the build contract."""
    errors: list[str] = []
    action_rel = LOAD_CONFIG_ACTION.relative_to(ROOT).as_posix()
    if not LOAD_CONFIG_ACTION.is_file():
        errors.append(f"{action_rel}: missing")
    else:
        errors.extend(
            validate_load_config_action_text(
                action_rel, LOAD_CONFIG_ACTION.read_text(encoding="utf-8")
            )
        )
    for path in WORKFLOWS:
        relative = path.relative_to(ROOT).as_posix()
        if not path.is_file():
            errors.append(f"{relative}: missing")
            continue
        errors.extend(
            validate_workflow_text(relative, path.read_text(encoding="utf-8"))
        )
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        if path in WORKFLOWS:
            continue
        relative = path.relative_to(ROOT).as_posix()
        errors.extend(
            _validate_no_inline_build_config(relative, path.read_text(encoding="utf-8"))
        )
    return errors


LOAD_CONFIG_ACTION_TARGET = "./.github/actions/load-build-config"


def _step_key_span(step: str, key: str) -> tuple[int, int] | None:
    """Line index and value column of the step's own top-level key, or None.

    Keys nested under with: or env: sit deeper than the step's own keys and
    do not count.
    """
    lines = step.splitlines()
    if not lines:
        return None
    prefix = f"{key}:"
    head = lines[0].lstrip()
    if head.startswith(f"- {prefix}"):
        return 0, len(lines[0]) - len(head) + len(prefix) + 2
    step_indent: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if step_indent is None:
            step_indent = indent
        if indent == step_indent and stripped.startswith(prefix):
            return index, len(line) - len(line.lstrip()) + len(prefix)
    return None


def _step_key(step: str, key: str) -> str | None:
    """Value of the step's own top-level key (e.g. if:), or None when absent.

    A trailing " #" comment is dropped.
    """
    span = _step_key_span(step, key)
    if span is None:
        return None
    index, start = span
    return step.splitlines()[index][start:].split(" #", 1)[0].strip()


JOB_STEPS_LINE = re.compile(r"^    steps:", re.MULTILINE)
JOB_STEP_START = re.compile(r"^      - ", re.MULTILINE)


def _job_steps(job_text: str) -> list[tuple[int, str]]:
    """Offset and text of each list item under the job's steps: key, in order.

    A step runs up to the next list item at the step dash indent, so a
    comment or a run: line naming another step stays inside its own step.
    """
    steps_match = JOB_STEPS_LINE.search(job_text)
    if not steps_match:
        return []
    matches = list(JOB_STEP_START.finditer(job_text, steps_match.end()))
    ends = [match.start() for match in matches[1:]] + [len(job_text)]
    return [(match.start(), job_text[match.start() : end]) for match, end in zip(matches, ends)]


def _first_step_using(
    job_text: str, accept: Callable[[str], bool]
) -> tuple[int, str]:
    """Offset and text of the first step whose own uses: target passes accept.

    Returns (-1, "") when no step matches.

    Only the step's uses: key counts; the same text inside a run: command or
    a comment does not.
    """
    for start, step in _job_steps(job_text):
        head = step.splitlines()[0].strip() if step else ""
        if head.startswith("- uses:"):
            target: str | None = head[len("- uses:") :].split("#", 1)[0].strip()
        else:
            target = _step_uses(step)
        if target is not None and accept(target.strip("'\"")):
            return start, step
    return -1, ""


def _load_step_condition_errors(
    relative: str, job_name: str, load_step: str, setup_step: str
) -> list[str]:
    """A load step that can be skipped while setup-go runs leaves GO_VERSION unset.

    setup-go then falls back to the runner's preinstalled Go. The load step may
    carry no if: or the same if: text as the setup-go step; a block-scalar
    condition cannot be compared and is refused.
    """
    load_if = _step_key(load_step, "if") if load_step else None
    if load_if is None:
        return []
    if load_if[:1] in ("|", ">") or load_if != _step_key(setup_step, "if"):
        return [
            f"{relative}: job {job_name!r} load step condition {load_if!r} can skip "
            "it while setup-go runs; drop it or use the setup-go step's condition"
        ]
    return []


def validate_workflow_go_pins(relative: str, text: str) -> list[str]:
    """Ensure setup-go steps and workflows only use ${{ env.GO_VERSION }}."""
    errors: list[str] = []
    for match in re.finditer(r"^[ ]*go-version:\s*(.*?)\s*$", text, re.MULTILINE):
        raw_val = match.group(1).strip()
        unquoted = raw_val.strip("'\"")
        if unquoted != "${{ env.GO_VERSION }}":
            errors.append(
                f"{relative}: literal go-version {raw_val!r} forbidden; "
                "must use '${{ env.GO_VERSION }}'"
            )
    jobs = workflow_job_blocks(text)
    for job_name, job_text in jobs.items():
        setup_pos, setup_step = _first_step_using(
            job_text, lambda target: target.startswith("actions/setup-go@")
        )
        if setup_pos >= 0:
            load_pos, load_step = _first_step_using(
                job_text, lambda target: target == LOAD_CONFIG_ACTION_TARGET
            )
            errors.extend(
                _load_step_condition_errors(relative, job_name, load_step, setup_step)
            )
            if load_pos < 0 or load_pos > setup_pos:
                errors.append(
                    f"{relative}: job {job_name!r} using setup-go must run "
                    f"{LOAD_CONFIG_ACTION_USES!r} before setup-go"
                )
            if load_pos > setup_pos:
                errors.append(
                    f"{relative}: job {job_name!r} must load GO_VERSION before setup-go"
                )
            if "go-version: ${{ env.GO_VERSION }}" not in job_text:
                errors.append(
                    f"{relative}: job {job_name!r} setup-go step must use "
                    "'go-version: ${{ env.GO_VERSION }}'"
                )
    return errors


def workflow_paths(workflow_dir: Path) -> list[Path]:
    """Return all .yml and .yaml workflow files in workflow_dir, sorted."""
    if not workflow_dir.is_dir():
        return []
    files: list[Path] = []
    for pattern in ("*.yml", "*.yaml"):
        files.extend(workflow_dir.glob(pattern))
    return sorted(files)


def read_scanned_text(path: Path, rel: str) -> tuple[str, str | None]:
    """Read one scanned file; an unreadable file becomes a diagnostic, not a crash.

    Python sources go through tokenize.open so a PEP 263 encoding cookie is
    honoured; every other file is read as UTF-8.
    """
    try:
        if path.suffix == ".py":
            with tokenize.open(path) as handle:
                return handle.read(), None
        return path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeError, SyntaxError) as error:
        return "", f"{rel}: could not read: {error}"


def validate_all_workflow_go_pins(workflow_dir: Path | None = None) -> list[str]:
    """Validate Go toolchain pinning across all repository workflows."""
    errors: list[str] = []
    target_dir = workflow_dir if workflow_dir is not None else ROOT / ".github" / "workflows"
    for path in workflow_paths(target_dir):
        rel = (
            path.name
            if workflow_dir is not None
            else path.relative_to(ROOT).as_posix()
        )
        content, read_error = read_scanned_text(path, rel)
        if read_error is not None:
            errors.append(read_error)
            continue
        errors.extend(validate_workflow_go_pins(rel, content))
    return errors


def validate_script_content_go_pins(rel: str, content: str, suffix: str) -> list[str]:
    """Validate Go toolchain pinning within script content by file type."""
    errors: list[str] = []
    ext = suffix if suffix.startswith(".") else f".{suffix}"
    if ext == ".py":
        if re.search(r"^[ \t]*ACTIONLINT_GO_VERSION\s*=", content, re.MULTILINE):
            errors.append(f"{rel}: literal ACTIONLINT_GO_VERSION forbidden")
        if re.search(r"^[ \t]*GO_VERSION\s*=\s*['\"][0-9]", content, re.MULTILINE):
            errors.append(f"{rel}: literal GO_VERSION pin forbidden")
    elif ext in (".sh", ".bash"):
        if re.search(
            r"^[ \t]*(?:export[ \t]+)?GO_VERSION=['\"]?[0-9]",
            content,
            re.MULTILINE,
        ):
            errors.append(f"{rel}: literal GO_VERSION assignment forbidden")
    return errors


# Script suffixes validate_script_content_go_pins understands; discovery walks all of them.
GO_PIN_SCRIPT_SUFFIXES = (".py", ".sh", ".bash")
# Trees the script pin scan walks by default; an absent tree is skipped.
PIN_SCAN_TREES = ("scripts", "tools", "ffmpeg-patches")
# Pins a bump rewrites: Renovate moves the FFmpeg tag, commit and GO_VERSION; an
# ADR-0185 series bump moves the series tag, commit and sha256 together.
MOVING_PIN_KEYS = ("FFMPEG_TAG", "FFMPEG_COMMIT", *SERIES_KEYS[1:], *GO_KEYS)
# What may follow a pin value and still end it: anything but a value character,
# or a dot or dash that is not followed by one (sentence or flag punctuation).
LIVE_PIN_VALUE_END = r"(?![A-Za-z0-9_+]|[.-][A-Za-z0-9_+])"


def live_pin_pattern(key: str, value: str) -> re.Pattern[str]:
    """Match standalone KEY = ['"]?<value> with the whole key and whole value.

    Spaces or tabs around '=' and a leading quote are allowed; a longer key
    (MIN_<KEY>, CARGO_VERSION) or longer value (1.27.40, v1.2.3-rc.1) does not match.
    """
    return re.compile(
        rf"(?<![A-Za-z0-9_]){re.escape(key)}[ \t]*=[ \t]*['\"]?{re.escape(value)}{LIVE_PIN_VALUE_END}"
    )


def validate_script_content_live_pins(
    rel: str, content: str, values: dict[str, str]
) -> list[str]:
    """Refuse a script that spells a moving pin as KEY=<current value>.

    A self-test fixture holding that literal stops matching on the next bump
    and turns the bump PR red (PR #609); fixtures derive it from the config.
    """
    return [
        f"{rel}: literal {key}={values[key]} goes stale on the next bump; "
        f"derive it from {CONFIG_RELATIVE}"
        for key in MOVING_PIN_KEYS
        if values.get(key) and live_pin_pattern(key, values[key]).search(content)
    ]


def script_paths(tree: Path) -> list[Path]:
    """Every scanned script below tree, sorted, with bytecode caches skipped."""
    if not tree.is_dir():
        return []
    return sorted(
        path
        for path in tree.rglob("*")
        if path.suffix in GO_PIN_SCRIPT_SUFFIXES
        and path.is_file()
        and "__pycache__" not in path.parts
    )


# Upper bounds on workflow and composite-action YAML scanned for pins (HISS-02):
# files, bytes per file and uses: pins per file. Today's largest file, ci.yml,
# holds about 40 KiB and 17 pins.
MAX_ACTION_PIN_FILES = 1024
MAX_ACTION_PIN_FILE_BYTES = 1 << 20
MAX_ACTION_PINS_PER_FILE = 512
# YAML 1.2.2 section 6.9 node property: verbatim `!<uri>` (the URI may hold flow
# indicators), tag shorthand (`!(?!<)...`, so `!` never takes `<`) or `&` anchor.
# The three alternatives are disjoint: each token has one parse, so a run of
# properties without a pin fails in linear time.
ACTION_PIN_VERBATIM_TAG_PATTERN = r"!<[^>\s]+>"
ACTION_PIN_TAG_PATTERN = r"!(?!<)[^ \t\r\n,\[\]{}]*"
ACTION_PIN_ANCHOR_PATTERN = r"&[^ \t\r\n,\[\]{}]*"
ACTION_PIN_PROP_PATTERN = (
    rf"(?:{ACTION_PIN_VERBATIM_TAG_PATTERN}"
    rf"|{ACTION_PIN_TAG_PATTERN}"
    rf"|{ACTION_PIN_ANCHOR_PATTERN})"
)
ACTION_PIN_PROPS_PATTERN = rf"(?:{ACTION_PIN_PROP_PATTERN}[ \t]+)*"
ACTION_PIN_KEY_PATTERN = (
    rf"{ACTION_PIN_PROPS_PATTERN}(?:uses|'uses'|\"uses\")[ \t]*:[ \t]*"
)
ACTION_PIN_VALUE_PATTERN = (
    r"(?P<quote>['\"]?)"
    r"(?P<action>[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
    r"@(?P<digest>[0-9A-Fa-f]{40})(?P=quote)"
)
ACTION_PIN_PAIR_PATTERN = (
    f"{ACTION_PIN_KEY_PATTERN}{ACTION_PIN_PROPS_PATTERN}{ACTION_PIN_VALUE_PATTERN}"
)
LIVE_ACTION_PIN_RE = re.compile(
    rf"^[ \t]*(?:-[ \t]+)?{ACTION_PIN_PAIR_PATTERN}[ \t]*(?:#[^\n]*)?$",
    re.MULTILINE,
)
FLOW_STEP_OPEN_RE = re.compile(rf"^[ \t]*-[ \t]+{ACTION_PIN_PROPS_PATTERN}\{{")
FLOW_ACTION_PIN_MEMBER_RE = re.compile(
    rf"[ \t]*(?:\?[ \t]+)?{ACTION_PIN_PAIR_PATTERN}[ \t]*"
)
FLOW_NODE_PROPERTY_RE = re.compile(ACTION_PIN_PROP_PATTERN)
_FLOW_DEPTH_DELTA = {"{": 1, "[": 1, "}": -1, "]": -1}


def _opens_flow_quote(prev: str, gap: bool, quoted_end: bool) -> bool:
    """Return True when a quote opens a flow scalar (YAML 1.2.2 section 7.3)."""
    return prev in ("{", "[", ",") or (prev == ":" and (gap or quoted_end))


def _skip_flow_node_prefix(line: str, index: int) -> int:
    """Skip a flow property or `?` indicator (YAML 1.2.2 sections 6.9 and 7.4)."""
    prop = FLOW_NODE_PROPERTY_RE.match(line, index)
    if prop is not None:
        return prop.end()
    ch = line[index]
    if ch == "?" and (index + 1 == len(line) or line[index + 1] in (" ", "\t")):
        return index + 1
    return index


def _skip_quoted_flow(line: str, start: int) -> int:
    """Return the index past a quoted flow scalar, or len(line) + 1 if unclosed."""
    quote = line[start]
    index = start + 1
    while index < len(line):
        ch = line[index]
        if quote == '"' and ch == "\\":
            index += 2
        elif quote == "'" and line[index : index + 2] == "''":
            index += 2
        elif ch == quote:
            return index + 1
        else:
            index += 1
    return len(line) + 1


def _flow_mapping_members(line: str, body_start: int) -> tuple[str, ...]:
    """Split top-level members from `{`+1 to the matching `}` on the same line."""
    depth = 1
    member_start = body_start
    index = body_start
    prev = "{"
    gap = False
    quoted_end = False
    members: list[str] = []
    while index < len(line):
        ch = line[index]
        if ch in (" ", "\t"):
            gap = True
            index += 1
            continue
        at_start = _opens_flow_quote(prev, gap, quoted_end)
        if ch in ("'", '"') and at_start:
            index = _skip_quoted_flow(line, index)
            prev = ch
            gap = False
            quoted_end = True
            continue
        if at_start and (end := _skip_flow_node_prefix(line, index)) > index:
            index = end
            gap = False
            continue
        if ch == "#" and gap:
            return ()
        depth += _FLOW_DEPTH_DELTA.get(ch, 0)
        if depth == 0:
            return (*members, line[member_start:index])
        if ch == "," and depth == 1:
            members.append(line[member_start:index])
            member_start = index + 1
        quoted_end = quoted_end and ch == ":"
        prev = ch
        gap = False
        index += 1
    return ()


def _flow_step_action_pins(content: str) -> Iterator[re.Match[str]]:
    """Yield top-level `uses:` pin matches from single-line flow step items."""
    for line in content.splitlines():
        open_match = FLOW_STEP_OPEN_RE.search(line)
        if open_match is None:
            continue
        for member in _flow_mapping_members(line, open_match.end()):
            pin_match = FLOW_ACTION_PIN_MEMBER_RE.fullmatch(member)
            if pin_match is not None:
                yield pin_match


def action_pin_paths(github_dir: Path) -> list[Path]:
    """Sorted workflow files plus composite-action manifests at any depth below actions/."""
    paths = workflow_paths(github_dir / "workflows")
    actions_dir = github_dir / "actions"
    if actions_dir.is_dir():
        for name in ("action.yml", "action.yaml"):
            found = itertools.islice(actions_dir.rglob(name), MAX_ACTION_PIN_FILES + 1)
            paths.extend(path for path in found if path.is_file())
    return sorted(paths)


def _scan_action_pin_file(
    path: Path,
    rel: str,
    pins: dict[str, tuple[str, str]],
) -> str | None:
    """Add path's uses: pins to pins, keyed by lower-case digest; return a diagnostic or None."""
    try:
        size = path.stat().st_size
    except OSError as error:
        return f"{rel}: could not read: {error}"
    if size > MAX_ACTION_PIN_FILE_BYTES:
        return (
            f"{rel}: {size} bytes exceed the pin scan cap {MAX_ACTION_PIN_FILE_BYTES}"
        )
    content, read_error = read_scanned_text(path, rel)
    if read_error is not None:
        return read_error
    matches = itertools.chain(
        LIVE_ACTION_PIN_RE.finditer(content),
        _flow_step_action_pins(content),
    )
    for count, match in enumerate(matches, start=1):
        if count > MAX_ACTION_PINS_PER_FILE:
            return f"{rel}: more than {MAX_ACTION_PINS_PER_FILE} uses: pins exceed the pin scan cap"
        pins.setdefault(match.group("digest").lower(), (match.group("action"), rel))
    return None


def read_live_action_pins(
    github_dir: Path | None = None,
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Read 40-hex uses: pins from workflows and composite actions under .github.

    Returns ({digest: (action, workflow_rel)}, read_errors).
    """
    target = github_dir if github_dir is not None else ROOT / ".github"
    base = ROOT if github_dir is None else target.parent
    paths = action_pin_paths(target)
    if len(paths) > MAX_ACTION_PIN_FILES:
        msg = (
            f"{target}: {len(paths)} workflow/action files "
            f"exceed cap {MAX_ACTION_PIN_FILES}"
        )
        return {}, [msg]
    pins: dict[str, tuple[str, str]] = {}
    errors: list[str] = []
    for path in paths[:MAX_ACTION_PIN_FILES]:
        scan_error = _scan_action_pin_file(
            path, path.relative_to(base).as_posix(), pins
        )
        if scan_error is not None:
            errors.append(scan_error)
    return pins, errors


def live_action_digest_pattern(digest: str) -> re.Pattern[str]:
    """Match a standalone 40-hex action digest in any letter case, rejecting 41+ hex runs."""
    return re.compile(
        rf"(?<![A-Za-z0-9_]){re.escape(digest)}(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def validate_script_content_action_pins(
    rel: str,
    content: str,
    action_pins: dict[str, tuple[str, str]],
) -> list[str]:
    """Refuse a script that spells, in any letter case, a 40-hex digest pinned by a uses: line."""
    lowered = content.lower()
    return [
        f"{rel}: literal action pin {action}@{digest[:12]} goes stale on the "
        f"next Renovate bump; derive it from {workflow_rel}"
        for digest, (action, workflow_rel) in action_pins.items()
        if digest.lower() in lowered
        and live_action_digest_pattern(digest).search(content)
    ]


def validate_script_pin_literals(
    scripts_dir: Path | None = None,
    values: dict[str, str] | None = None,
    github_dir: Path | None = None,
) -> list[str]:
    """Refuse literal Go assignments, moving-pin literals and live action digests.

    Without scripts_dir the scan walks PIN_SCAN_TREES; values defaults to the
    parsed build-config.env and github_dir to ROOT / '.github'.
    """
    errors: list[str] = []
    trees = (
        [ROOT / name for name in PIN_SCAN_TREES]
        if scripts_dir is None
        else [scripts_dir]
    )
    base = ROOT if scripts_dir is None else scripts_dir.parent
    if values is None:
        values, _ = parse_assignments(CONFIG.read_text(encoding="utf-8"))
    pins, pin_errors = read_live_action_pins(github_dir)
    errors.extend(pin_errors)
    for tree in trees:
        for path in script_paths(tree):
            rel = path.relative_to(base).as_posix()
            content, read_error = read_scanned_text(path, rel)
            if read_error is not None:
                errors.append(read_error)
                continue
            errors.extend(validate_script_content_go_pins(rel, content, path.suffix))
            errors.extend(validate_script_content_live_pins(rel, content, values))
            errors.extend(validate_script_content_action_pins(rel, content, pins))
    return errors


def replace_in_job(source: str, job: str, old: str, new: str) -> str:
    """Mutate the first `old` inside one workflow job block only."""
    block = workflow_job_blocks(source).get(job, "")
    if old not in block:
        return source
    return source.replace(block, block.replace(old, new, 1), 1)


def windows_workflow_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of the ADR-0149 Windows job that the validator must reject."""
    windows = workflow_job_blocks(source).get(WINDOWS_JOB, "")

    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, WINDOWS_JOB, old, new)

    return {
        "floating Windows runner": (
            mutate(WINDOWS_RUNNER, "windows-latest"),
            "forbidden workflow token windows-latest",
        ),
        "Windows job on another image": (
            mutate(WINDOWS_RUNNER, "windows-2022"),
            f"job {WINDOWS_JOB} must run exactly on {WINDOWS_RUNNER}",
        ),
        "missing Windows job": (
            source.replace(windows, "", 1) if windows else source,
            f"missing Windows job {WINDOWS_JOB}",
        ),
        "unpinned setup-msys2": (
            re.sub(r"setup-msys2@[0-9a-f]{40}", "setup-msys2@v2", source, count=1),
            "must pin msys2/setup-msys2 once",
        ),
        "abbreviated setup-msys2 digest": (
            re.sub(r"(setup-msys2@[0-9a-f]{12})[0-9a-f]{28}", r"\1", source, count=1),
            "must pin msys2/setup-msys2 once",
        ),
        "setup-msys2 without release comment": (
            re.sub(r"(setup-msys2@[0-9a-f]{40}) # v\S+", r"\1", source, count=1),
            "must pin msys2/setup-msys2 once",
        ),
        "non-UCRT64 environment": (
            mutate("msystem: UCRT64", "msystem: MINGW64"),
            "must set msystem: UCRT64",
        ),
        "missing MSYS2 package": (
            mutate("mingw-w64-ucrt-x86_64-glslang", "mingw-w64-x86_64-glslang"),
            "must install MSYS2 package mingw-w64-ucrt-x86_64-glslang",
        ),
        "extra MSYS2 package": (
            mutate("mingw-w64-ucrt-x86_64-gcc", "mingw-w64-ucrt-x86_64-gcc git"),
            "installs unexpected MSYS2 package git",
        ),
        "CRLF checkout": (
            mutate("core.autocrlf false", "core.autocrlf true"),
            "must disable core.autocrlf before checkout",
        ),
        "Windows fast suite dropped": (
            mutate("--suite=fast", "--suite=slow"),
            "is missing meson test -C build --suite=fast --print-errorlogs",
        ),
        "Windows build without warnings as errors": (
            mutate("meson setup --werror build", "meson setup build"),
            f"is missing {WINDOWS_COMMANDS[0]}",
        ),
    }


def _windows_msvc_command_cases(
    source: str, msvc: str
) -> dict[str, tuple[str, str]]:
    """Command-level mutations of the ADR-0242 MSVC Windows job."""
    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, WINDOWS_MSVC_JOB, old, new)

    compile_line = next(
        (line.strip() for line in msvc.splitlines() if "meson compile -C build" in line),
        "meson compile -C build",
    )
    env_run = "echo done\n        env:\n          run: meson compile -C build"
    return {
        "MSVC build without warnings as errors": (
            mutate("meson setup --vsenv --werror build", "meson setup --vsenv build"),
            "is missing meson setup --vsenv --werror build",
        ),
        "MSVC compiler not asserted": (
            mutate("C compiler for the host machine: ${CC}", "C compiler for the host machine"),
            "is missing grep -E",
        ),
        "MSVC fast suite dropped": (
            mutate("--suite=fast", "--suite=slow"),
            "is missing meson test -C build --suite=fast --print-errorlogs",
        ),
        "MSVC tools without hashes": (
            mutate("--require-hashes ", ""),
            "is missing python -m pip install --require-hashes",
        ),
        "MSVC command present only in comment": (
            mutate("meson compile -C build", "# meson compile -C build"),
            "is missing meson compile -C build",
        ),
        "MSVC command disguised with echo": (
            mutate(compile_line, "echo meson compile -C build"),
            "is missing meson compile -C build",
        ),
        "MSVC command in trailing comment": (
            mutate(compile_line, "true # meson compile -C build"),
            "is missing meson compile -C build",
        ),
        "MSVC command prefix of longer command": (
            mutate(compile_line, "meson compile -C build2"),
            "is missing meson compile -C build",
        ),
        "MSVC command nested under env": (
            mutate(compile_line, env_run),
            "is missing meson compile -C build",
        ),
        "MSVC planted-wrap require dropped": (
            mutate("--require pelorus:sei-fit-planted-wrap", ""),
            "is missing --require pelorus:sei-fit-planted-wrap",
        ),
    }


def windows_msvc_workflow_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of the ADR-0242 MSVC Windows job that the validator must reject."""
    msvc = workflow_job_blocks(source).get(WINDOWS_MSVC_JOB, "")

    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, WINDOWS_MSVC_JOB, old, new)

    unpinned = re.sub(r"setup-python@[0-9a-f]{40}", "setup-python@v7", msvc, count=1)
    cases = {
        "missing MSVC Windows job": (
            source.replace(msvc, "", 1) if msvc else source,
            f"missing MSVC Windows job {WINDOWS_MSVC_JOB}",
        ),
        "MSVC job on another image": (
            mutate(WINDOWS_RUNNER, "windows-2022"),
            f"job {WINDOWS_MSVC_JOB} must run exactly on {WINDOWS_RUNNER}",
        ),
        "clang-cl dropped from the matrix": (
            mutate("          - cc: clang-cl\n", ""),
            "is missing include:",
        ),
        "MSVC setup-python by tag": (
            source.replace(msvc, unpinned, 1) if msvc else source,
            "must pin actions/setup-python@v7 by full commit digest",
        ),
    }
    cases.update(_windows_msvc_command_cases(source, msvc))
    return cases


def windows_pin_bump_regression(source: str, relative: str) -> list[str]:
    """A Renovate-style setup-msys2 bump edits ci.yml alone and must stay valid."""
    bumped = re.sub(
        r"setup-msys2@[0-9a-f]{40} # v\S+",
        "setup-msys2@" + "0123456789abcdef" * 2 + "01234567 # v99.0.0",
        source,
        count=1,
    )
    if bumped == source:
        return ["workflow regression: setup-msys2 bump mutation changed nothing"]
    errors = validate_workflow_text(relative, bumped)
    if validate_workflow_text(relative, source) != errors:
        return [f"workflow regression: setup-msys2 bump was rejected: {errors}"]
    return []


def _rejected(relative: str, original: str, cases: dict[str, tuple[str, str]]) -> list[str]:
    """Each mutation must change the file and be rejected with its expected error."""
    failures: list[str] = []
    for name, (mutated, expected) in cases.items():
        if mutated == original:
            failures.append(f"workflow regression: {name} mutation changed nothing")
        elif not any(expected in e for e in validate_workflow_text(relative, mutated)):
            failures.append(f"workflow regression: {name} was accepted")
    if validate_workflow_text(relative, original):
        failures.append(f"workflow regression: current {relative} is rejected")
    return failures


TAG_IDENTITY_UNCHECKED = "must check the pushed tag on the forge"
TAG_IDENTITY_STEP_IF = "        if: startsWith(github.ref, 'refs/tags/')\n"


def _tag_identity_masking_cases(release: str) -> dict[str, tuple[str, str]]:
    """ADR-0266: mutations that run the tag check but hide its result."""
    unchecked = TAG_IDENTITY_UNCHECKED
    step_if = TAG_IDENTITY_STEP_IF
    command = "          python3 -I scripts/release/check-tag-identity.py"
    command_end = '--sha "$GITHUB_SHA" --repo "$GITHUB_REPOSITORY"'
    return {
        "tag identity result ignored": (
            release.replace(step_if, "        continue-on-error: true\n" + step_if, 1),
            unchecked,
        ),
        "tag identity under another shell": (
            release.replace(step_if, "        shell: bash {0} || true\n" + step_if, 1),
            unchecked,
        ),
        "tag identity error masked in the command": (
            release.replace(command_end, command_end + " || true", 1),
            unchecked,
        ),
        "tag identity error switched off before the command": (
            release.replace(command, "          set +e\n" + command, 1),
            unchecked,
        ),
        "tag identity followed by a command that passes": (
            release.replace(command_end, command_end + "\n          true", 1),
            unchecked,
        ),
        "tag identity after a step that changes the shell": (
            release.replace(
                "      - name: Tag is verified",
                '      - run: echo BASH_ENV=x >> "$GITHUB_ENV"\n'
                "      - name: Tag is verified",
                1,
            ),
            unchecked,
        ),
        "release with a default shell": (
            release.replace(
                "\njobs:\n",
                "\ndefaults:\n  run:\n    shell: bash {0} || true\n\njobs:\n",
                1,
            ),
            "must not set top-level defaults",
        ),
    }


def _tag_identity_cases(release: str) -> dict[str, tuple[str, str]]:
    """ADR-0266: mutations of the first release job the validator must reject."""
    unchecked = TAG_IDENTITY_UNCHECKED
    step_if = TAG_IDENTITY_STEP_IF
    return {
        "release without the tag identity job": (
            release.replace(f"  {TAG_IDENTITY_JOB}:\n", "  other:\n", 1),
            unchecked,
        ),
        "tag identity not read from the forge": (
            release.replace(
                "check-tag-identity.py forge", "check-tag-identity.py object", 1
            ),
            unchecked,
        ),
        "tag identity skipped on a tag": (
            release.replace(step_if, "        if: false\n", 1),
            unchecked,
        ),
        "tag identity skipped in a manual run on a tag": (
            release.replace(
                step_if,
                "        if: github.event_name == 'push' "
                "&& startsWith(github.ref, 'refs/tags/')\n",
                1,
            ),
            unchecked,
        ),
        "ci does not wait for the tag identity": (
            release.replace(f"    {TAG_IDENTITY_NEEDS}\n", "", 1),
            f"the ci call must need {TAG_IDENTITY_JOB}",
        ),
        "ci runs after a refused tag": (
            release.replace(
                f"    {TAG_IDENTITY_NEEDS}\n",
                f"    {TAG_IDENTITY_NEEDS}\n    if: always()\n",
                1,
            ),
            "missing job that calls ./.github/workflows/ci.yml",
        ),
        "build runs after a refused tag": (
            release.replace("    needs: ci\n", "    needs: ci\n    if: always()\n", 1),
            f"job {RELEASE_BUILD_JOB} must not run after a refused tag",
        ),
    }


def _publish_job_cases(release: str) -> dict[str, tuple[str, str]]:
    """A14/A15: mutations of the publish job the validator must reject."""
    head, publish = release.split(f"  {PUBLISH_JOB}:\n", 1)
    return {
        "publish on every run": (
            release.replace(f"    {TAG_GUARD}\n", "", 1),
            "publish job must run only on a v* tag push",
        ),
        "publish before the release build": (
            release.replace("    needs: build\n", "    needs: ci\n", 1),
            "publish job must need the release build",
        ),
        "publish without the SHA256SUMS signature": (
            release.replace("            SHA256SUMS.sigstore.json \\\n", "", 1),
            "publish job is missing SHA256SUMS.sigstore.json",
        ),
        "publish rebuilds from a checkout": (
            head
            + f"  {PUBLISH_JOB}:\n"
            + publish.replace(
                "    steps:\n",
                "    steps:\n      - uses: actions/checkout@" + "0" * 40 + "\n",
                1,
            ),
            "publish job must publish the attested files only",
        ),
    }


def release_gate_regressions(source: str, relative: str) -> list[str]:
    """Prove the A14/A15 + ADR-0169 release gate and ci.yml workflow_call."""
    release_path = WORKFLOWS[1]
    release = release_path.read_text(encoding="utf-8")
    release_rel = release_path.relative_to(ROOT).as_posix()
    failures = _rejected(
        release_rel,
        release,
        _tag_identity_cases(release)
        | _tag_identity_masking_cases(release)
        | _publish_job_cases(release)
        | {
            "release build without needs: ci": (
                release.replace("    needs: ci\n", "", 1),
                "release build job must list the ci call",
            ),
            "release build needs lists only another job": (
                release.replace("    needs: ci\n", "    needs: [other]\n", 1),
                "release build job must list the ci call",
            ),
            "release without ci call job": (
                release.replace(CI_CALL_USES, "uses: ./.github/workflows/other.yml", 1),
                "missing job that calls ./.github/workflows/ci.yml",
            ),
            "release build may write contents": (
                release.replace(
                    "      id-token: write\n", "      contents: write\n", 1
                ),
                "only the publish job may hold contents: write",
            ),
        },
    )
    # Boundary: needs as flow and block lists with other entries stay accepted.
    for label, needs in (
        ("flow", "    needs: [other, ci]\n"),
        ("block", "    needs:\n      - other\n      - ci\n"),
    ):
        boundary = release.replace("    needs: ci\n", needs, 1)
        if boundary == release or validate_workflow_text(release_rel, boundary):
            failures.append(f"workflow regression: needs {label} list was rejected")
    no_call = source.replace("  workflow_call:\n", "", 1)
    if no_call == source or not any(
        "must declare workflow_call" in e
        for e in validate_workflow_text(relative, no_call)
    ):
        failures.append(
            "workflow regression: ci.yml without workflow_call was accepted"
        )
    return failures + release_build_regressions()


def _patch_notice_cases(text: str) -> dict[str, tuple[str, str]]:
    """#236: mutations of the patch archive NOTICE step the validator must reject."""
    return {
        "no patch archive notice step": (
            text.replace("name: Notice for the patch archive", "name: Other", 1),
            "release build is missing the patch archive notice step",
        ),
        "patch notice not generated": (
            text.replace("bash scripts/release/write-patch-notice.sh", "true", 1),
            "patch archive notice step is missing bash scripts/release/write-patch-notice.sh",
        ),
        "patch notice without the commit": (
            text.replace('"$GITHUB_REF_NAME" "$GITHUB_SHA"', '"$GITHUB_REF_NAME" HEAD', 1),
            'patch archive notice step is missing "$GITHUB_REF_NAME" "$GITHUB_SHA"',
        ),
        "patch notice left out of the archive": (
            text.replace(' \\\n            -C "$RUNNER_TEMP/patch-notice" NOTICE', "", 1),
            "the patch archive must ship NOTICE and both licence texts",
        ),
        "licence text left out of the archive": (
            text.replace("LICENSES/EUPL-1.2.txt ", "", 1),
            "the patch archive must ship NOTICE and both licence texts",
        ),
    }


def release_build_regressions() -> list[str]:
    """Prove the ADR-0169 reusable release build contract is enforced."""
    path = WORKFLOWS[2]
    text = path.read_text(encoding="utf-8")
    attest = "      - name: Attest build provenance (SLSA v1.0)\n"
    download = (
        "      - uses: actions/download-artifact@" + "0" * 40 + "\n"
        "        with:\n          name: x\n"
    )
    return _rejected(path.relative_to(ROOT).as_posix(), text, {
        "release build also runs on push": (
            text.replace("  workflow_call:\n", "  push:\n  workflow_call:\n", 1),
            "must be triggered by workflow_call only",
        ),
        "artefact downloaded before the attestation": (
            text.replace(attest, download + attest, 1),
            "release build must not use actions/download-artifact",
        ),
        "attestation without a build step": (
            text.replace("run: make build BUILD_DIR=build", "run: ninja -C build", 1),
            "release build is missing run: make build BUILD_DIR=build",
        ),
        "signature before the attestation": (
            text.replace(attest, "      - run: cosign sign-blob --yes --bundle "
                         "SHA256SUMS.sigstore.json SHA256SUMS\n" + attest, 1),
            "release build steps are out of order",
        ),
        "SBOM uploaded to the release by the action": (
            text.replace("upload-release-assets: false", "upload-release-assets: true", 1),
            "release build is missing upload-release-assets: false",
        ),
        "signature verified without the signer identity": (
            text.replace("--certificate-identity-regexp", "--certificate-identity-ignored", 1),
            "release build is missing --certificate-identity-regexp",
        ),
        "release build without tag==version step": (
            text.replace("name: Tag matches the project version", "name: Other", 1),
            "release build is missing the tag==version step",
        ),
        "release notes read the Unreleased block": (
            text.replace(
                'bash scripts/release/extract-release-notes.sh "$project_version" CHANGELOG.md',
                "awk '/<!-- BEGIN UNRELEASED/{f=1;next} /<!-- END UNRELEASED/{f=0} f' CHANGELOG.md",
                1,
            ),
            "release notes step is missing scripts/release/extract-release-notes.sh",
        ),
        "release notes without the version section read": (
            text.replace('"$project_version" CHANGELOG.md', "CHANGELOG.md", 1),
            'release notes step is missing "$project_version"',
        ),
        **_patch_notice_cases(text),
        "tag step without error annotation": (
            text.replace("::error::", "", 1),
            "tag==version step is missing ::error::",
        ),
    })


# --- ADR-0176: tester-publish.yml, its Containerfile and the candidate legs ---

TESTER_PUBLISH = ROOT / ".github" / "workflows" / "tester-publish.yml"
TESTER_CONTAINERFILE = ROOT / "tools" / "tester" / "Containerfile"
TESTER_BUILD_SCRIPT = ROOT / "tools" / "tester" / "build-ffmpeg.sh"
# ADR-0180: one image per kit; every job runs once per kit.
TESTER_KITS = ("generic", "nvidia", "intel")
TESTER_KIT_MATRIX = "        kit: [generic, nvidia, intel]\n"
# No apt-installed package and no source component may bring a vendor driver
# or a non-free archive component into any kit, with one exception that names
# one package and the stages that handle it (ADR-0180 decision 4a): Debian's
# intel-media-va-driver-non-free is Expat and sits in non-free only because its
# GPU kernels come without source. The licence record gate admits that package
# alone from outside main; here the Containerfile may name it, and enable the
# non-free area, only where the Intel kit installs it and fetches its source.
TESTER_APT_FORBIDDEN = re.compile(r"nvidia|cuda|non-?free|contrib", re.IGNORECASE)
TESTER_NONFREE_PACKAGE = "intel-media-va-driver-non-free"
TESTER_NONFREE_AREA_SED = "s/^Components: main$/Components: main non-free/"
TESTER_NONFREE_PACKAGE_STAGE = "assembled-intel"
TESTER_NONFREE_AREA_STAGES = ("assembled-intel", "debian-sources-intel")
# What each vendor kit's stages must carry (ADR-0180).
TESTER_KIT_TOKENS = {
    "build-nvidia": ("ARG NV_CODEC_HEADERS_COMMIT=", "--enable-ffnvcodec --enable-nvenc", "--enable-libdav1d"),
    # The host's Vulkan ICD (libGLX_nvidia.so.0) links libXext.so.6 and opens
    # the GLVND libEGL.so.1 (research 0229).
    "assembled-nvidia": ("libegl1", "libxext6"),
    "final-nvidia": ("NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics",),
    # libdrm: QSV picks the Intel render node by vendor id (research 0229).
    "build-intel": ("--enable-libvpl --enable-vaapi --enable-libdrm", "--enable-libdav1d"),
    "assembled-intel": (TESTER_NONFREE_PACKAGE, TESTER_NONFREE_AREA_SED, "libvpl2", "libmfx-gen1.2", "mesa-vulkan-drivers"),
    "debian-sources-intel": (TESTER_NONFREE_AREA_SED,),
}
CANDIDATE_LEGS = ROOT / "scripts" / "release" / "candidate-legs.json"
LICENCE_FLAGS_ARG = 'ARG FFMPEG_LICENCE_FLAGS="--enable-gpl --enable-version3"'
# ADR-0173 decision 5: a tester image never ships these, in any file we author.
BANNED_FFMPEG_FLAGS = (
    "--enable-nonfree",
    "--enable-cuda-nvcc",
    "--enable-cuda-sdk",
    "--enable-libfdk-aac",
    "--enable-libfdk_aac",
    "--enable-decklink",
    "--enable-libmpeghdec",
)
ACTION_USES = re.compile(r"^\s*(?:- )?uses: (\S+)(.*)$", re.MULTILINE)
PINNED_USE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
TESTER_PUBLISH_ORDER = (
    "name: Name the image tags of this kit",
    "name: Licence gate refuses a planted flag",
    "name: Licence record is valid and its gate refuses planted defects",
    # ADR-0185: cosign is installed before the image build, which needs the
    # verified shared FFmpeg fix series in its context.
    "uses: sigstore/cosign-installer@",
    "name: Fetch and verify the shared FFmpeg fix series",
    "name: Build the tester image",
    "name: Licence gate on the built image",
    "name: Licence record gate on the built image",
    "name: Run the documented command without a GPU",
    "name: Build the -source companion",
    "name: Log in to ghcr.io",
    "name: Push both images",
    "uses: anchore/sbom-action@",
    "uses: actions/attest-build-provenance@",
    "uses: actions/attest@",
    "cosign sign --yes",
    "cosign verify",
    "gh attestation verify",
    "name: The package is public",
)
TESTER_PUBLISH_TOKENS = (
    "environment: tester-publish",
    "id-token: write",
    "attestations: write",
    "packages: write",
    "push-to-registry: true",
    "format: spdx-json",
    "upload-artifact: false",
    "upload-release-assets: false",
    "sbom-path:",
    'signer="${GITHUB_REPOSITORY}/.github/workflows/tester-publish.yml"',
    '--signer-workflow "$signer"',
    '-R "$GITHUB_REPOSITORY"',
    '--certificate-identity-regexp "$identity"',
    'identity="^${GITHUB_SERVER_URL//./\\\\.}/${GITHUB_REPOSITORY//./\\\\.}/\\.github/workflows/tester-publish\\.yml@"',
    "--certificate-oidc-issuer https://token.actions.githubusercontent.com",
    '--target "final-${KIT}"',
    '--target "source-${KIT}"',
    '--tag "${IMAGE}:${TAG}-source"',
    "bash tools/tester/check-ffmpeg-licence.sh",
    "bash tools/tester/check-ffmpeg-licence-self-test.sh",
    "python3 -I -B tools/tester/licensing.py record",
    "python3 -I -B tools/tester/licensing.py self-test",
    '/opt/pelorus/tester/licensing.py check --kit "${KIT}" --root /',
    'pelorus_tester_report.py validate "${RUNNER_TEMP}/report/report.json" --kit "${KIT}"',
    # ADR-0180 tags: the generic kit keeps tester-<date>-<sha8>.
    'tag="tester-${STAMP}"',
    'tag="tester-${KIT}-${STAMP}"',
    "      fail-fast: false\n",
    TESTER_KIT_MATRIX,
    "      KIT: ${{ matrix.kit }}\n",
)
# The pull-request and nightly build job builds every kit and checks the
# report each one writes without a device (ADR-0180).
TESTER_BUILD_TOKENS = (
    TESTER_KIT_MATRIX,
    "      fail-fast: false\n",
    "      KIT: ${{ matrix.kit }}\n",
    '--target "final-${KIT}"',
    'pelorus_tester_report.py validate "${RUNNER_TEMP}/report/report.json" --kit "${KIT}"',
    *SERIES_WORKFLOW_TOKENS,
)
# Issue #170, ADR-0208: native arm64 generic tester image build on PR and nightly.
TESTER_ARM64_TOKENS = (
    "      KIT: generic\n",
    '--target "final-${KIT}"',
    "docker image inspect --format '{{.Os}}/{{.Architecture}}'",
    'test "$platform" = "linux/arm64"',
    'pelorus_tester_report.py validate "${RUNNER_TEMP}/report/report.json" --kit "${KIT}"',
    '"aarch64"',
    *SERIES_WORKFLOW_TOKENS,
)
# ADR-0185: the runner fetches and verifies the shared series into the build
# context; the Containerfile checks the sha256 pin again and applies it first.
TESTER_SERIES_FETCH = "run: scripts/fetch-ffmpeg-series.sh .ffmpeg-series\n"
# ADR-0178 (#235): hosted-minute bounds. A job's timeout is a number no larger
# than its cap, so a stuck build fails instead of running for six hours.
TESTER_TIMEOUT_CAPS = {"build": 90, "build-arm64": 90, "validate": 10, "publish": 150}
TESTER_TIMEOUT_DEFAULT_CAP = 150
TESTER_TRIGGERS = ["pull_request", "schedule", "workflow_dispatch"]
TESTER_BUILD_IF = (
    "    if: github.event_name == 'pull_request' || github.event_name == 'schedule'\n"
)
# A pull request that changes only these must not start the image build; a
# change to any of the next set must.
TESTER_PATHS_QUIET = (
    "docs/development/tester-image.md",
    "docs/adr/0178-tester-artifact-licence-record.md",
    "docs/research/0236-tester-artifact-licence-audit.md",
    "CHANGELOG.md",
    "changelog.d/added/x.md",
    "README.md",
    "scripts/check-build-config.py",
    ".claude/skills/build/SKILL.md",
)
TESTER_PATHS_LOUD = (
    "tools/tester/Containerfile",
    "tools/tester/licensing.json",
    "tools/tester/licensing.py",
    "ffmpeg-patches/0001-x.patch",
    "libpelorus/src/pelorus.c",
    "build-config.env",
    "scripts/fetch-ffmpeg-series.sh",
    "scripts/plant-header.py",
    "scripts/cli_args.py",
    "LICENSES/EUPL-1.2.txt",
    ".github/workflows/tester-publish.yml",
)


def _path_glob(pattern: str) -> re.Pattern[str]:
    """GitHub path filter glob: `**` crosses directories, `*` and `?` do not."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def tester_pull_request_paths(text: str) -> list[str]:
    """The `paths:` list of the pull_request trigger, empty when there is none."""
    match = re.search(
        r"^  pull_request:\n(?:    (?!paths:).*\n)*    paths:\n((?:      - .*\n)+)", text, re.MULTILINE
    )
    if match is None:
        return []
    return [p.strip().strip("'\"") for p in re.findall(r"^      - (.*)$", match.group(1), re.MULTILINE)]


def _tester_paths(relative: str, text: str) -> list[str]:
    """A docs-only pull request must not start the image build; an image input must."""
    paths = tester_pull_request_paths(text)
    if not paths:
        return [f"{relative}: pull_request needs a paths filter (hosted-minute cost, #235)"]
    globs = [_path_glob(p) for p in paths]
    errors = [
        f"{relative}: pull_request paths match a docs-only change ({sample}); the image build would start"
        for sample in TESTER_PATHS_QUIET
        if any(g.match(sample) for g in globs)
    ]
    errors.extend(
        f"{relative}: pull_request paths miss an image input ({sample})"
        for sample in TESTER_PATHS_LOUD
        if not any(g.match(sample) for g in globs)
    )
    return errors


def _tester_timeouts(relative: str, jobs: dict[str, str]) -> list[str]:
    errors: list[str] = []
    for name, block in jobs.items():
        match = re.search(r"^    timeout-minutes:[ ]*(\S+)[ ]*$", block, re.MULTILINE)
        cap = TESTER_TIMEOUT_CAPS.get(name, TESTER_TIMEOUT_DEFAULT_CAP)
        if match is None or not match.group(1).isdigit():
            errors.append(f"{relative}: job {name} needs a numeric timeout-minutes")
        elif not 0 < int(match.group(1)) <= cap:
            errors.append(f"{relative}: job {name} timeout-minutes {match.group(1)} exceeds its cap {cap}")
    return errors


def _tester_nightly(relative: str, text: str, jobs: dict[str, str]) -> list[str]:
    """The nightly schedule builds and never publishes (#235): only `build` and `build-arm64` can run on it."""
    errors: list[str] = []
    if len(re.findall(r"^    - cron:", text, re.MULTILINE)) != 1:
        errors.append(f"{relative}: schedule needs exactly one cron entry")
    for name, block in jobs.items():
        mentions = "schedule" in block or "always()" in block
        if name not in ("build", "build-arm64") and mentions:
            errors.append(f"{relative}: job {name} must not run on schedule or use always()")
    for name in ("validate", "publish"):
        if "github.event_name != 'workflow_dispatch'" in jobs.get(name, ""):
            errors.append(f"{relative}: job {name} must not negate workflow_dispatch")
    return errors


def _tester_pins(relative: str, text: str) -> list[str]:
    """Every action is pinned by full digest with its `# vX.Y.Z` release comment."""
    errors: list[str] = []
    for match in ACTION_USES.finditer(text):
        target, rest = match.group(1), match.group(2)
        if target.startswith("./"):
            continue
        if PINNED_USE.fullmatch(target) is None or not re.fullmatch(
            r"\s+# v\d+\.\d+\.\d+\s*", rest
        ):
            errors.append(
                f"{relative}: action {target} must be pinned by full commit digest "
                "with a `# vX.Y.Z` release comment"
            )
    return errors


def _tester_job_hygiene(relative: str, jobs: dict[str, str]) -> list[str]:
    """Runner, timeout, checkout credentials and publish-only privileges per job."""
    errors: list[str] = []
    for name, block in jobs.items():
        expected_runner = ARM64_RUNNER if name == "build-arm64" else "ubuntu-26.04"
        if re.findall(r"^\s+runs-on:\s*([^\s#]+)", block, re.MULTILINE) != [expected_runner]:
            errors.append(f"{relative}: job {name} must run exactly on {expected_runner}")
        if "timeout-minutes:" not in block:
            errors.append(f"{relative}: job {name} needs timeout-minutes")
        for checkout in re.finditer(
            r"uses: actions/checkout@[^\n]*\n(?P<with>(?:        .*\n)*)", block
        ):
            if "persist-credentials: false" not in checkout.group("with"):
                errors.append(
                    f"{relative}: job {name} checkout must set persist-credentials: false"
                )
        if name == "publish":
            continue
        for token in ("docker push", "docker login", "secrets.", "packages: write", "id-token: write"):
            if token in block:
                errors.append(f"{relative}: job {name} must not use {token}; only publish publishes")
    return errors


def _tester_arm64_job(relative: str, arm64: str) -> list[str]:
    """ADR-0208: the arm64 generic build keeps both receipts, platform first."""
    errors = [
        f"{relative}: build-arm64 job is missing {t.strip()}" for t in TESTER_ARM64_TOKENS if t not in arm64
    ]
    inspect = arm64.find("docker image inspect --format '{{.Os}}/{{.Architecture}}'")
    report = arm64.find('pelorus_tester_report.py validate "${RUNNER_TEMP}/report/report.json" --kit "${KIT}"')
    if inspect < 0 or report < 0 or inspect > report:
        errors.append(
            f"{relative}: build-arm64 job must check the image platform before it runs the report"
        )
    return errors


def _tester_jobs(relative: str, jobs: dict[str, str]) -> list[str]:
    errors = [
        f"{relative}: missing job {n}"
        for n in ("build", "build-arm64", "validate", "publish")
        if n not in jobs
    ]
    if errors:
        return errors
    build, arm64, validate, publish = (
        jobs["build"],
        jobs["build-arm64"],
        jobs["validate"],
        jobs["publish"],
    )
    errors.extend(_tester_job_hygiene(relative, jobs))
    errors.extend(_tester_timeouts(relative, jobs))
    for job_name, block in (("build", build), ("build-arm64", arm64)):
        if TESTER_BUILD_IF not in block:
            errors.append(
                f"{relative}: {job_name} job must run only on pull_request or schedule"
            )
    errors.extend(f"{relative}: build job is missing {t.strip()}" for t in TESTER_BUILD_TOKENS if t not in build)
    errors.extend(_tester_arm64_job(relative, arm64))
    for job_name, block, image_build in (
        ("build", build, "name: Build (the Containerfile runs the licence gates)"),
        ("build-arm64", arm64, "name: Build (the Containerfile runs the licence gates)"),
        ("publish", publish, "name: Build the tester image"),
    ):
        fetch = block.find(TESTER_SERIES_FETCH)
        if fetch < 0 or fetch > block.find(image_build):
            errors.append(
                f"{relative}: {job_name} job must fetch and verify the shared FFmpeg fix "
                "series into .ffmpeg-series before the image build"
            )
    for job_name, block in (("build", build), ("build-arm64", arm64)):
        draft = block.find("name: Stop on a draft pull request")
        first_checkout = block.find("uses: actions/checkout@")
        if draft < 0 or first_checkout < 0 or draft > first_checkout:
            errors.append(
                f"{relative}: {job_name} job must stop on a draft pull request before it checks out (HISS-18)"
            )
    for job_name, block in (("validate", validate), ("publish", publish)):
        if "    if: github.event_name == 'workflow_dispatch'\n" not in block:
            errors.append(f"{relative}: {job_name} job must run only on workflow_dispatch")
    if "validate" not in job_needs(publish):
        errors.append(f"{relative}: publish job must need validate")
    # The ref rules live in check-publish-ref.sh (ADR-0199); validate must run
    # its planted-ref self-test before the check, and pass the runner commit.
    self_test = "bash scripts/release/check-publish-ref.sh --self-test"
    ref_check = 'bash scripts/release/check-publish-ref.sh "$INPUT_REF" "$GITHUB_SHA"'
    for token in ("fetch-depth: 0", self_test, ref_check):
        if token not in validate:
            errors.append(f"{relative}: validate job is missing {token}")
    if self_test in validate and ref_check in validate and validate.index(self_test) > validate.index(ref_check):
        errors.append(f"{relative}: validate job must run the ref check self-test before the ref check")
    return errors


def _tester_publish_steps(relative: str, publish: str) -> list[str]:
    errors = [
        f"{relative}: publish job is missing {t}" for t in TESTER_PUBLISH_TOKENS if t not in publish
    ]
    positions = [publish.find(token) for token in TESTER_PUBLISH_ORDER]
    errors.extend(
        f"{relative}: publish job is missing {token}"
        for token, position in zip(TESTER_PUBLISH_ORDER, positions)
        if position < 0
    )
    found = [position for position in positions if position >= 0]
    if found != sorted(found):
        errors.append(
            f"{relative}: publish steps are out of order (expected: "
            + " -> ".join(TESTER_PUBLISH_ORDER)
            + ")"
        )
    if publish.count("push-to-registry: true") < 3:
        errors.append(
            f"{relative}: publish job must attest the image, its SBOM and the -source image to the registry"
        )
    if publish.count("cosign sign --yes") != 2:
        errors.append(f"{relative}: publish job must sign both the image and the -source image")
    return errors


def validate_tester_publish_text(relative: str, text: str) -> list[str]:
    """Shape of the dispatch-only tester publish workflow (ADR-0173/0176)."""
    errors: list[str] = []
    jobs = workflow_job_blocks(text)
    if not jobs:
        return [f"{relative}: no jobs found"]
    if workflow_triggers(text) != TESTER_TRIGGERS:
        errors.append(f"{relative}: triggers must be exactly pull_request, schedule and workflow_dispatch")
    errors.extend(_tester_paths(relative, text))
    errors.extend(_tester_nightly(relative, text, jobs))
    if not re.search(r"^permissions:\n  contents: read\n", text, re.MULTILINE):
        errors.append(f"{relative}: top-level permissions must be contents: read only")
    for token in ("ubuntu-latest", "windows-latest", "/home/kilian/", *BANNED_FFMPEG_FLAGS):
        if token in text:
            errors.append(f"{relative}: forbidden workflow token {token}")
    errors.extend(_tester_pins(relative, text))
    errors.extend(_validate_no_inline_build_config(relative, text))
    for job_name in ("build", "build-arm64", "publish"):
        if job_name in jobs:
            errors.extend(_validate_load_step(relative, job_name, jobs[job_name]))
    # check-candidate-legs.py matches a master dispatch by this run name (ADR-0199).
    if "run-name: tester-publish ${{ github.event_name }} ${{ inputs.ref || github.sha }}\n" not in text:
        errors.append(f"{relative}: run-name must be tester-publish <event> <inputs.ref or github.sha>")
    errors.extend(_tester_jobs(relative, jobs))
    errors.extend(_tester_publish_steps(relative, jobs.get("publish", "")))
    return errors


def tester_stage(text: str, name: str) -> str:
    """The instructions of Containerfile stage `name`, up to the next FROM."""
    match = re.search(rf"^FROM \S+ AS {re.escape(name)}\n(.*?)(?=^FROM |\Z)", text, re.MULTILINE | re.DOTALL)
    return match.group(0) if match else ""


def _tester_licence_stage(relative: str, text: str, kit: str) -> list[str]:
    """ADR-0178: each kit's licence record gate is a stage its final stage depends on."""
    stage = tester_stage(text, f"licence-{kit}")
    errors: list[str] = []
    arg = f"{kit} "
    steps = ("licensing.py self-test", f"licensing.py notices --kit {arg}", f"licensing.py check --kit {arg}")
    positions = [stage.find(t) for t in steps]
    if min(positions) < 0 or positions != sorted(positions):
        errors.append(
            f"{relative}: stage licence-{kit} must run licensing.py self-test, notices --kit {kit} "
            f"and check --kit {kit} in that order"
        )
    if f"FROM assembled-{kit} AS licence-{kit}" not in text or f"FROM assembled-{kit} AS final-{kit}" not in text:
        errors.append(f"{relative}: stages licence-{kit} and final-{kit} must both start from assembled-{kit}")
    if f"COPY --from=licence-{kit} " not in tester_stage(text, f"final-{kit}"):
        errors.append(f"{relative}: stage final-{kit} must copy from stage licence-{kit}, so the gate cannot be skipped")
    for arg in ("ARG FFMPEG_REMOTE", "ARG FFMPEG_COMMIT", "ARG PELORUS_COMMIT"):
        if arg not in stage:
            errors.append(f"{relative}: stage licence-{kit} needs {arg}")
    return errors


def _tester_kit_stages(relative: str, text: str) -> list[str]:
    """ADR-0180: every kit has its build, gate, image and -source stages."""
    errors: list[str] = []
    for kit in TESTER_KITS:
        missing = [
            f"{relative}: missing stage AS {stage}-{kit}"
            for stage in ("build", "assembled", "licence", "final", "debian-sources", "source")
            if not tester_stage(text, f"{stage}-{kit}")
        ]
        if missing:
            errors.extend(missing)
            continue
        errors.extend(_tester_licence_stage(relative, text, kit))
        if "/opt/gate/build-ffmpeg.sh" not in tester_stage(text, f"build-{kit}"):
            errors.append(f"{relative}: stage build-{kit} must build FFmpeg with /opt/gate/build-ffmpeg.sh")
        if f"PELORUS_TESTER_KIT={kit} " not in tester_stage(text, f"final-{kit}"):
            errors.append(f"{relative}: stage final-{kit} must set PELORUS_TESTER_KIT={kit}")
        source = tester_stage(text, f"source-{kit}")
        for token in (f"COPY --from=build-{kit} /opt/source /source/ffmpeg",
                      f"COPY --from=debian-sources-{kit} /debian-source /source/debian"):
            if token not in source:
                errors.append(f"{relative}: stage source-{kit} is missing {token}")
    for stage, tokens in TESTER_KIT_TOKENS.items():
        errors.extend(
            f"{relative}: stage {stage} is missing {token}" for token in tokens if token not in tester_stage(text, stage)
        )
    return errors


def tester_apt_packages(text: str) -> list[str]:
    """Package names of every `apt-get install` in a Containerfile."""
    joined = re.sub(r"\\\n", " ", text)
    packages: list[str] = []
    for segment in re.split(r"&&|;|\n", joined):
        if "apt-get install" not in segment:
            continue
        words = segment.split("apt-get install", 1)[1].split()
        packages.extend(w for w in words if not w.startswith("-") and "=" not in w)
    return packages


def _tester_without_nonfree_exception(text: str) -> str:
    """The Containerfile without the one package and the one source-area edit the Intel kit may name."""
    stage = tester_stage(text, TESTER_NONFREE_PACKAGE_STAGE)
    text = text.replace(stage, stage.replace(TESTER_NONFREE_PACKAGE, ""), 1) if stage else text
    for name in TESTER_NONFREE_AREA_STAGES:
        stage = tester_stage(text, name)
        text = text.replace(stage, stage.replace(TESTER_NONFREE_AREA_SED, ""), 1) if stage else text
    return text


def _tester_vendor_files(relative: str, text: str) -> list[str]:
    """No kit installs a vendor driver or enables a non-free archive component."""
    text = _tester_without_nonfree_exception(text)
    errors = [
        f"{relative}: forbidden package {name} (vendor driver or non-free, ADR-0180)"
        for name in tester_apt_packages(text)
        if TESTER_APT_FORBIDDEN.search(name)
    ]
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if "Components:" in line or "debian.sources" in line:
            if TESTER_APT_FORBIDDEN.search(line):
                errors.append(f"{relative}: a non-free or contrib archive component is enabled: {line.strip()}")
    return errors


def _tester_series_first(relative: str, build: str) -> list[str]:
    """ADR-0185: the image build re-checks the series pin and applies the series first."""
    errors: list[str] = []
    for token in (
        "COPY .ffmpeg-series/*.tar.gz /src/ffmpeg-series-release/",
        "COPY scripts/fetch-ffmpeg-series.sh /src/pelorus/scripts/",
        "/src/pelorus/scripts/fetch-ffmpeg-series.sh --unpack",
    ):
        if token not in build:
            errors.append(f"{relative}: stage build is missing {token}")
    series = build.find("/src/ffmpeg-series/series/series.txt")
    pelorus = build.find("/src/pelorus/ffmpeg-patches/series.txt")
    if series < 0 or pelorus < 0 or series > pelorus:
        errors.append(
            f"{relative}: stage build must apply the shared FFmpeg fix series before "
            "ffmpeg-patches/series.txt"
        )
    return errors


def validate_tester_containerfile_text(relative: str, text: str) -> list[str]:
    """The Containerfile builds GPL-3.0-or-later FFmpeg per kit behind the licence gates."""
    errors: list[str] = []
    if LICENCE_FLAGS_ARG not in text:
        errors.append(f"{relative}: licence flags must default to --enable-gpl --enable-version3")
    for flag in BANNED_FFMPEG_FLAGS:
        if flag in text:
            errors.append(f"{relative}: forbidden FFmpeg flag {flag}")
    copy = "COPY tools/tester/build-ffmpeg.sh tools/tester/check-ffmpeg-licence.sh tools/tester/check-ffmpeg-licence-self-test.sh /opt/gate/"
    if copy not in tester_stage(text, "build"):
        errors.append(f"{relative}: stage build must copy build-ffmpeg.sh and the licence gate to /opt/gate/")
    errors.extend(_tester_series_first(relative, tester_stage(text, "build")))
    for stage in ("build", "base"):
        if not tester_stage(text, stage):
            errors.append(f"{relative}: missing stage AS {stage}")
    errors.extend(_tester_kit_stages(relative, text))
    errors.extend(_tester_vendor_files(relative, text))
    for token in ("libpelorus-commit.txt", "installed-sources.txt"):
        if token not in text:
            errors.append(f"{relative}: -source image is missing {token}")
    if not re.search(r"^FROM \$\{DEBIAN_IMAGE\} AS build$", text, re.MULTILINE) or not re.search(
        r"^ARG DEBIAN_IMAGE=\S+@sha256:[0-9a-f]{64}$", text, re.MULTILINE
    ):
        errors.append(f"{relative}: base image must be pinned by digest")
    return errors


def validate_tester_build_script_text(relative: str, text: str) -> list[str]:
    """build-ffmpeg.sh runs the licence gate after its self-test and never takes a licence flag."""
    errors: list[str] = []
    for flag in BANNED_FFMPEG_FLAGS:
        if flag in text:
            errors.append(f"{relative}: forbidden FFmpeg flag {flag}")
    selftest = text.find("\n/opt/gate/check-ffmpeg-licence-self-test.sh\n")
    gate = text.find("\n/opt/gate/check-ffmpeg-licence.sh /opt/ffmpeg/bin/ffmpeg\n")
    if selftest < 0 or gate < 0 or selftest > gate:
        errors.append(f"{relative}: the licence gate self-test must run, then the gate on /opt/ffmpeg/bin/ffmpeg")
    for token in (
        "set -euo pipefail",
        "is a licence decision, not a kit feature; refused",
        "${FFMPEG_LICENCE_FLAGS} ${FFMPEG_FEATURE_FLAGS} \"$@\"",
        "/opt/source/ffmpeg-configure-line.txt",
        "/opt/source/series.txt",
        "/src/ffmpeg-series-release/ffmpeg-patches-*.tar.gz /opt/source/",
    ):
        if token not in text:
            errors.append(f"{relative}: build-ffmpeg.sh is missing {token}")
    return errors


def validate_candidate_legs_text(
    legs_text: str, release_text: str, workflows: set[str]
) -> list[str]:
    """Every leg of candidate-legs.json names a job or workflow that exists."""
    try:
        doc = json.loads(legs_text)
    except json.JSONDecodeError as error:
        return [f"scripts/release/candidate-legs.json: {error}"]
    errors: list[str] = []
    jobs = workflow_job_blocks(release_text)
    build_needs = job_needs(jobs.get(RELEASE_BUILD_JOB, ""))
    for leg in doc.get("legs", []):
        leg_id = leg.get("id")
        if leg.get("kind") == "needs":
            job = leg.get("job")
            if job not in jobs:
                errors.append(f"candidate-legs.json: leg {leg_id} names job {job}, which release.yml lacks")
            elif job not in build_needs:
                errors.append(f"candidate-legs.json: release build does not need {job} (leg {leg_id})")
        if leg.get("kind") == "workflow_run" and leg.get("workflow") not in workflows:
            errors.append(
                f"candidate-legs.json: leg {leg_id} names workflow {leg.get('workflow')}, which does not exist"
            )
    return errors


def _validate_checked_files(
    pairs: Iterable[tuple[Path, Callable[[str, str], list[str]]]],
) -> list[str]:
    errors: list[str] = []
    for path, check in pairs:
        relative = path.relative_to(ROOT).as_posix()
        if not path.is_file():
            errors.append(f"{relative}: missing")
            continue
        errors.extend(check(relative, path.read_text(encoding="utf-8")))
    return errors


def validate_tester_publish() -> list[str]:
    errors = _validate_checked_files(
        (
            (TESTER_PUBLISH, validate_tester_publish_text),
            (TESTER_CONTAINERFILE, validate_tester_containerfile_text),
            (TESTER_BUILD_SCRIPT, validate_tester_build_script_text),
        )
    )
    if CANDIDATE_LEGS.is_file():
        names = {p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")}
        errors.extend(
            validate_candidate_legs_text(
                CANDIDATE_LEGS.read_text(encoding="utf-8"),
                WORKFLOWS[1].read_text(encoding="utf-8"),
                names,
            )
        )
    else:
        errors.append("scripts/release/candidate-legs.json: missing")
    return errors


# --- ADR-0252: changelog-render-pr.yml scheduled workflow ---

RENDER_PR_WORKFLOW = ROOT / ".github" / "workflows" / "changelog-render-pr.yml"
RENDER_PR_TOP_ALLOWED_KEYS = ("name", "on", "permissions", "concurrency", "jobs")
RENDER_PR_JOB_ALLOWED_KEYS = ("name", "if", "runs-on", "timeout-minutes", "steps")
RENDER_PR_GATED_IF = (
    "steps.decide.outputs.open == 'true' || steps.decide.outputs.current == 'true'"
)
RENDER_PR_DECIDE_CMD = 'python3 -I scripts/release/check-changelog-staleness.py --open-after-hours 6 >> "$GITHUB_OUTPUT"'
RENDER_PR_SETTINGS_CMD = "python3 -I scripts/release/open-render-pr.py --check-settings"
RENDER_PR_OPENER_CMD = (
    'python3 -I scripts/release/open-render-pr.py --due "$RENDER_DUE" '
    '--app-slug "$APP_SLUG" --branch chore/changelog-render-auto'
)
RENDER_PR_MINT_USES_RE = re.compile(
    r"^actions/create-github-app-token@[0-9a-f]{40} # v\d+\.\d+\.\d+$"
)


RENDER_PR_STEP_TEXT = {
    "checkout": """      - uses: actions/checkout@<pin>
        with:
          fetch-depth: 0
          persist-credentials: false
""",
    "decide": """      - name: Decide whether the render pull request is due
        id: decide
        run: python3 -I scripts/release/check-changelog-staleness.py --open-after-hours 6 >> "$GITHUB_OUTPUT"
""",
    "settings": """      - name: Release-bot settings are present
        if: steps.decide.outputs.open == 'true' || steps.decide.outputs.current == 'true'
        env:
          CLIENT_ID: ${{ vars.RELEASE_BOT_CLIENT_ID }}
          HAS_KEY: ${{ secrets.RELEASE_BOT_PRIVATE_KEY != '' }}
        run: python3 -I scripts/release/open-render-pr.py --check-settings
""",
    "mint": """      - name: Mint the release-bot installation token
        id: app-token
        if: steps.decide.outputs.open == 'true' || steps.decide.outputs.current == 'true'
        uses: actions/create-github-app-token@<pin>
        with:
          client-id: ${{ vars.RELEASE_BOT_CLIENT_ID }}
          private-key: ${{ secrets.RELEASE_BOT_PRIVATE_KEY }}
          permission-contents: write
          permission-pull-requests: write
""",
    "opener": """      - name: Render and open, or close, the render pull request
        if: steps.decide.outputs.open == 'true' || steps.decide.outputs.current == 'true'
        env:
          GH_TOKEN: ${{ steps.app-token.outputs.token }}
          APP_SLUG: ${{ steps.app-token.outputs.app-slug }}
          RENDER_DUE: ${{ steps.decide.outputs.open }}
        run: python3 -I scripts/release/open-render-pr.py --due "$RENDER_DUE" --app-slug "$APP_SLUG" --branch chore/changelog-render-auto
""",
}


def _validate_render_pr_top(relative: str, text: str) -> list[str]:
    """Validate top-level keys, permissions, and triggers of changelog-render-pr.yml."""
    errors: list[str] = []
    top_keys = _mapping_keys(text, 0)
    for key in top_keys:
        if key not in RENDER_PR_TOP_ALLOWED_KEYS:
            errors.append(f"{relative}: top-level must not set {key}")
    for repeated in _repeated_keys(top_keys):
        errors.append(f"{relative}: top-level sets {repeated} more than once")

    permissions = re.search(
        r"^permissions:\n(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL
    )
    permission_text = permissions.group(1) if permissions else ""
    if (
        _mapping_keys(permission_text, 2) != ["contents"]
        or permission_text.strip() != "contents: read"
    ):
        errors.append(
            f"{relative}: top-level permissions must be exactly contents: read"
        )

    on = re.search(r"^on:\n(.*?)(?=^\S|\Z)", text, re.MULTILINE | re.DOTALL)
    on_keys = _mapping_keys(on.group(1), 2) if on else []
    if len(on_keys) != 2 or set(on_keys) != {"schedule", "workflow_dispatch"}:
        errors.append(f"{relative}: on: must be exactly schedule and workflow_dispatch")

    if not re.search(r"^  workflow_dispatch:\s*$", text, re.MULTILINE):
        errors.append(f"{relative}: must include workflow_dispatch trigger")

    sched = re.search(
        r"^  schedule:\n((?:    - cron: '[^']+'\n?)+)", text, re.MULTILINE
    )
    if not sched:
        errors.append(f"{relative}: must define a schedule trigger")
    else:
        crons = re.findall(r"- cron: '([^']+)'", sched.group(1))
        if len(crons) != 1:
            errors.append(f"{relative}: schedule must have exactly one cron entry")
        elif not re.match(r"^\d{1,2} \* \* \* \*$", crons[0]):
            errors.append(
                f"{relative}: schedule cron must be hourly (got {crons[0]!r})"
            )
    return errors


def _validate_render_pr_job(relative: str, job_block: str) -> list[str]:
    """Validate render job structure and attributes."""
    errors: list[str] = []
    job_keys = _mapping_keys("\n".join(job_block.splitlines()[1:]), 4)
    for k in job_keys:
        if k not in RENDER_PR_JOB_ALLOWED_KEYS:
            errors.append(f"{relative}: render job must not set {k}")
    for repeated in _repeated_keys(job_keys):
        errors.append(f"{relative}: render job sets {repeated} more than once")

    if not re.search(
        r"^    if: vars\.RELEASE_BOT_CLIENT_ID != ''\s*$", job_block, re.MULTILINE
    ):
        errors.append(
            f"{relative}: render job must set if: vars.RELEASE_BOT_CLIENT_ID != ''"
        )
    return errors


def _validate_render_pr_step_overrides(
    relative: str, steps: list[tuple[int, str]]
) -> list[str]:
    """Ensure no step sets continue-on-error, shell, or working-directory."""
    errors: list[str] = []
    for _, step in steps:
        keys = [k.split(":", 1)[0].strip() for k in _step_keys(step)]
        for forbidden in ("continue-on-error", "shell", "working-directory"):
            if forbidden in keys:
                errors.append(f"{relative}: step must not set {forbidden}")
    return errors


def _validate_render_pr_decide_and_settings(
    relative: str, decide: str | None, settings: str | None
) -> list[str]:
    """Validate decide and settings steps."""
    errors: list[str] = []
    if decide is None:
        errors.append(f"{relative}: missing decide step")
    else:
        d_keys = [k.split(":", 1)[0].strip() for k in _step_keys(decide)]
        if set(d_keys) != {"name", "id", "run"}:
            errors.append(f"{relative}: decide step keys must be exactly name, id, run")
        if "id: decide" not in decide:
            errors.append(f"{relative}: decide step must set id: decide")
        if "|" in decide:
            errors.append(f"{relative}: decide step must not contain pipe")
        if _step_commands(decide) != [RENDER_PR_DECIDE_CMD]:
            errors.append(
                f"{relative}: decide step must run exact decide command {RENDER_PR_DECIDE_CMD!r}"
            )

    if settings is None:
        errors.append(f"{relative}: missing settings step")
    else:
        s_keys = [k.split(":", 1)[0].strip() for k in _step_keys(settings)]
        if set(s_keys) != {"name", "if", "env", "run"}:
            errors.append(
                f"{relative}: settings step keys must be exactly name, if, env, run"
            )
        if _step_commands(settings) != [RENDER_PR_SETTINGS_CMD]:
            errors.append(
                f"{relative}: settings step must run exact settings command {RENDER_PR_SETTINGS_CMD!r}"
            )
        env_keys = set(re.findall(r"^\s+([A-Z_]+):", settings, re.MULTILINE))
        if env_keys != {"CLIENT_ID", "HAS_KEY"}:
            errors.append(
                f"{relative}: settings step env keys must be exactly CLIENT_ID, HAS_KEY"
            )
    return errors


def _validate_render_pr_mint_and_opener(
    relative: str, mint: str | None, opener: str | None
) -> list[str]:
    """Validate mint and opener steps."""
    errors: list[str] = []
    if mint is None:
        errors.append(f"{relative}: missing mint step")
    else:
        m_keys = [k.split(":", 1)[0].strip() for k in _step_keys(mint)]
        if set(m_keys) != {"name", "id", "if", "uses", "with"}:
            errors.append(
                f"{relative}: mint step keys must be exactly name, id, if, uses, with"
            )
        uses_match = re.search(r"uses:\s*(\S+.*)$", mint, re.MULTILINE)
        uses_val = uses_match.group(1).strip() if uses_match else ""
        if not RENDER_PR_MINT_USES_RE.match(uses_val):
            errors.append(
                f"{relative}: mint step uses must pin create-github-app-token by 40-hex digest with version comment"
            )
        with_match = re.search(r"with:\n((?:\s+[\w-]+:[^\n]*\n?)+)", mint)
        with_text = with_match.group(1) if with_match else ""
        with_keys = set(re.findall(r"^\s+([\w-]+):", with_text, re.MULTILINE))
        if "app-id" in with_keys:
            errors.append(f"{relative}: mint step must not set app-id")
        if with_keys != {
            "client-id",
            "private-key",
            "permission-contents",
            "permission-pull-requests",
        }:
            errors.append(
                f"{relative}: mint step with keys must be exactly client-id, private-key, permission-contents, permission-pull-requests"
            )
        if (
            "permission-contents: write" not in mint
            or "permission-pull-requests: write" not in mint
        ):
            errors.append(f"{relative}: mint step permissions must both be write")

    if opener is None:
        errors.append(f"{relative}: missing opener step")
    else:
        o_keys = [k.split(":", 1)[0].strip() for k in _step_keys(opener)]
        if set(o_keys) != {"name", "if", "env", "run"}:
            errors.append(
                f"{relative}: opener step keys must be exactly name, if, env, run"
            )
        if _step_commands(opener) != [RENDER_PR_OPENER_CMD]:
            errors.append(
                f"{relative}: opener step must run exact opener command {RENDER_PR_OPENER_CMD!r}"
            )
        env_keys = set(re.findall(r"^\s+([A-Z_]+):", opener, re.MULTILINE))
        if env_keys != {"GH_TOKEN", "APP_SLUG", "RENDER_DUE"}:
            errors.append(
                f"{relative}: opener step env keys must be exactly GH_TOKEN, APP_SLUG, RENDER_DUE"
            )
    return errors


def _validate_render_pr_step_order_and_gated_if(
    relative: str,
    step_map: dict[str, tuple[int, str]],
) -> list[str]:
    """Validate execution order and gated step if: conditions."""
    errors: list[str] = []
    order = ["checkout", "decide", "settings", "mint", "opener"]
    if all(name in step_map for name in order):
        indices = [step_map[name][0] for name in order]
        if indices != sorted(indices):
            errors.append(
                f"{relative}: steps must be in order checkout < decide < settings < mint < opener"
            )

    for name in ("settings", "mint", "opener"):
        if name in step_map:
            step_text = step_map[name][1]
            if_match = re.search(r"^\s+if:\s*(.*)$", step_text, re.MULTILINE)
            step_if = if_match.group(1).strip() if if_match else ""
            if step_if != RENDER_PR_GATED_IF:
                errors.append(
                    f"{relative}: {name} step must carry the exact if: condition {RENDER_PR_GATED_IF!r}"
                )
    return errors


def _validate_render_pr_step_text(
    relative: str, step_map: dict[str, tuple[int, str]]
) -> list[str]:
    """Compare every step with its contract, allowing action pin updates."""
    errors: list[str] = []
    pin = r"@[0-9a-f]{40} # v\d+\.\d+\.\d+"
    for name, expected in RENDER_PR_STEP_TEXT.items():
        actual = step_map.get(name, (0, ""))[1]
        expected_lines = re.sub(pin, "@<pin>", expected).rstrip("\n").splitlines()
        actual_lines = re.sub(pin, "@<pin>", actual).rstrip("\n").splitlines()
        if expected_lines == actual_lines:
            continue
        for index in range(max(len(expected_lines), len(actual_lines))):
            want = expected_lines[index] if index < len(expected_lines) else "<missing>"
            got = actual_lines[index] if index < len(actual_lines) else "<missing>"
            if want != got:
                errors.append(
                    f"{relative}: {name} step must match the ADR-0252 contract; first difference: {want} != {got}"
                )
                break
    return errors


_RENDER_PR_STEP_KEYS = (
    ("decide", "Decide whether the render pull request is due", "id: decide"),
    (
        "settings",
        "Release-bot settings are present",
        "open-render-pr.py --check-settings",
    ),
    ("mint", "Mint the release-bot installation token", "id: app-token"),
    (
        "opener",
        "Render and open, or close, the render pull request",
        "open-render-pr.py --due",
    ),
)


def _render_pr_step_map(steps: list[tuple[int, str]]) -> dict[str, tuple[int, str]]:
    """Map each ADR-0252 step key to its (index, text), by step name or marker."""
    step_map: dict[str, tuple[int, str]] = {}
    for idx, (_, step) in enumerate(steps):
        if "uses: actions/checkout" in step:
            step_map["checkout"] = (idx, step)
            continue
        sname = _step_name(step)
        for key, name, marker in _RENDER_PR_STEP_KEYS:
            if sname == name or marker in step:
                step_map[key] = (idx, step)
                break
    return step_map


def validate_render_pr_workflow_text(relative: str, text: str) -> list[str]:
    """Shape of the scheduled changelog render pull request workflow (ADR-0252)."""
    if not text.strip():
        return [f"{relative}: missing"]

    errors = _validate_render_pr_top(relative, text)
    jobs = workflow_job_blocks(text)
    if set(jobs.keys()) != {"render"}:
        errors.append(f"{relative}: jobs must define exactly one job named 'render'")
        return errors

    job_block = jobs["render"]
    errors.extend(_validate_render_pr_job(relative, job_block))

    steps = _job_steps(job_block)
    if len(steps) != 5:
        errors.append(
            f"{relative}: render job must have exactly 5 steps (checkout, decide, settings, mint, opener)"
        )
    errors.extend(_validate_render_pr_step_overrides(relative, steps))

    step_map = _render_pr_step_map(steps)
    errors.extend(
        _validate_render_pr_decide_and_settings(
            relative,
            step_map.get("decide", (None, None))[1],
            step_map.get("settings", (None, None))[1],
        )
    )
    errors.extend(
        _validate_render_pr_mint_and_opener(
            relative,
            step_map.get("mint", (None, None))[1],
            step_map.get("opener", (None, None))[1],
        )
    )
    errors.extend(_validate_render_pr_step_order_and_gated_if(relative, step_map))
    errors.extend(_validate_render_pr_step_text(relative, step_map))
    return errors


def validate_render_pr_workflow() -> list[str]:
    """ADR-0252: validate changelog-render-pr.yml against its contract."""
    return _validate_checked_files(
        ((RENDER_PR_WORKFLOW, validate_render_pr_workflow_text),)
    )


def _swap_mint_and_opener(source: str) -> str:
    """Helper to swap the mint step and opener step in source."""
    mint_marker = "      - name: Mint the release-bot installation token\n"
    opener_marker = "      - name: Render and open, or close, the render pull request\n"
    mint_idx = source.find(mint_marker)
    opener_idx = source.find(opener_marker)
    if mint_idx < 0 or opener_idx < 0:
        return source
    mint_block = source[mint_idx:opener_idx]
    opener_block = source[opener_idx:]
    return source[:mint_idx] + opener_block + mint_block


def _render_pr_workflow_cases_top(source: str) -> dict[str, tuple[str, str]]:
    """Planted mutations R1 through R7 of changelog-render-pr.yml."""
    return {
        "R1 schedule block removed": (
            re.sub(r"  schedule:\n    - cron: '[^']+'\n", "", source),
            "must define a schedule trigger",
        ),
        "R2 cron daily '41 3 * * *'": (
            source.replace("cron: '41 * * * *'", "cron: '41 3 * * *'"),
            "schedule cron must be hourly",
        ),
        "R3 workflow_dispatch removed": (
            source.replace("  workflow_dispatch:\n", ""),
            "must include workflow_dispatch trigger",
        ),
        "R4 decide step removed": (
            re.sub(
                r"      - name: Decide whether the render pull request is due\n.*?(?=      - name:|\Z)",
                "",
                source,
                flags=re.DOTALL,
            ),
            "missing decide step",
        ),
        "R5 --open-after-hours 24": (
            source.replace("--open-after-hours 6", "--open-after-hours 24"),
            "exact decide command",
        ),
        "R6 || true appended to decide": (
            source.replace('>> "$GITHUB_OUTPUT"', '>> "$GITHUB_OUTPUT" || true'),
            "decide step must not contain pipe",
        ),
        'R6b decide piped through | tee -a "$GITHUB_OUTPUT"': (
            source.replace('>> "$GITHUB_OUTPUT"', '| tee -a "$GITHUB_OUTPUT"'),
            "decide step must not contain pipe",
        ),
        "R7 permission-administration: write added": (
            source.replace(
                "          permission-pull-requests: write\n",
                "          permission-pull-requests: write\n          permission-administration: write\n",
            ),
            "mint step with keys must be exactly",
        ),
    }


def _render_pr_workflow_cases_steps(source: str) -> dict[str, tuple[str, str]]:
    """Planted mutations R8 through R15 of changelog-render-pr.yml."""
    return {
        "R8 app-id: in place of client-id:": (
            source.replace(
                "client-id: ${{ vars.RELEASE_BOT_CLIENT_ID }}",
                "app-id: ${{ vars.RELEASE_BOT_CLIENT_ID }}",
            ),
            "mint step must not set app-id",
        ),
        "R9 opener step removed": (
            re.sub(
                r"      - name: Render and open, or close, the render pull request\n.*?\Z",
                "",
                source,
                flags=re.DOTALL,
            ),
            "missing opener step",
        ),
        "R9b settings step removed": (
            re.sub(
                r"      - name: Release-bot settings are present\n.*?(?=      - name:|\Z)",
                "",
                source,
                flags=re.DOTALL,
            ),
            "missing settings step",
        ),
        "R10 continue-on-error: true on opener": (
            source.replace(
                '        run: python3 -I scripts/release/open-render-pr.py --due "$RENDER_DUE" --app-slug "$APP_SLUG" --branch chore/changelog-render-auto\n',
                '        continue-on-error: true\n        run: python3 -I scripts/release/open-render-pr.py --due "$RENDER_DUE" --app-slug "$APP_SLUG" --branch chore/changelog-render-auto\n',
            ),
            "step must not set continue-on-error",
        ),
        "R11 job if: dropped": (
            source.replace("    if: vars.RELEASE_BOT_CLIENT_ID != ''\n", ""),
            "render job must set if: vars.RELEASE_BOT_CLIENT_ID != ''",
        ),
        "R12 permissions: write-all": (
            source.replace("permissions:\n  contents: read", "permissions: write-all"),
            "top-level permissions must be exactly contents: read",
        ),
        "R13 mint step if: changed to always()": (
            source.replace(
                "        id: app-token\n        if: steps.decide.outputs.open == 'true' || steps.decide.outputs.current == 'true'",
                "        id: app-token\n        if: always()",
            ),
            "mint step must carry the exact if: condition",
        ),
        "R14 opener step moved before mint": (
            _swap_mint_and_opener(source),
            "steps must be in order checkout < decide < settings < mint < opener",
        ),
        "R15 file missing": (
            "",
            "missing",
        ),
    }


def _render_pr_workflow_cases_contract(source: str) -> dict[str, tuple[str, str]]:
    """Planted guard gaps R16 through R24; change exactly one contract value."""
    mutations = [
        (
            "R16 W1 extra permission",
            "  contents: read\n",
            "  contents: read\n  actions: write\n",
            "top-level permissions must be exactly contents: read",
        ),
        (
            "R17 W11 unsafe trigger",
            "  workflow_dispatch:\n",
            "  workflow_dispatch:\n  pull_request_target:\n",
            "on: must be exactly schedule and workflow_dispatch",
        ),
        (
            "R18 W3 sixth step",
            source,
            source + "      - run: echo '${{ steps.app-token.outputs.token }}'\n",
            "render job must have exactly 5 steps (checkout, decide, settings, mint, opener)",
        ),
        (
            "R19 W5 wrong due output",
            "RENDER_DUE: ${{ steps.decide.outputs.open }}",
            "RENDER_DUE: ${{ steps.decide.outputs.current }}",
            "opener step must match the ADR-0252 contract",
        ),
        (
            "R20 W6 wrong opener authentication",
            "${{ steps.app-token.outputs.token }}",
            "${{ github.token }}",
            "opener step must match the ADR-0252 contract",
        ),
        (
            "R21 W7 wrong client setting",
            "CLIENT_ID: ${{ vars.RELEASE_BOT_CLIENT_ID }}",
            "CLIENT_ID: ${{ vars.OTHER }}",
            "settings step must match the ADR-0252 contract",
        ),
        (
            "R22 W8 persisted checkout authentication",
            "persist-credentials: false",
            "persist-credentials: true",
            "checkout step must match the ADR-0252 contract",
        ),
        (
            "R23 W10 wrong private key setting",
            "private-key: ${{ secrets.RELEASE_BOT_PRIVATE_KEY }}",
            "private-key: ${{ secrets.OTHER_KEY }}",
            "mint step must match the ADR-0252 contract",
        ),
        (
            "R24 W12 untrusted checkout ref",
            "          fetch-depth: 0\n",
            "          fetch-depth: 0\n          ref: ${{ github.head_ref }}\n",
            "checkout step must match the ADR-0252 contract",
        ),
    ]
    return {name: (source.replace(old, new), msg) for name, old, new, msg in mutations}


ACTION_PIN_COMMENT_RE = re.compile(
    r"@(?P<digest>[0-9a-f]{40}) # v(?P<major>\d+)\.\d+\.\d+"
)


def _bump_one_action_pin(match: re.Match[str]) -> str:
    """Rewrite one @<40hex> # vX.Y.Z match to a distinct digest and next major."""
    digest = match.group("digest")
    flipped = f"{int(digest[0], 16) ^ 1:x}{digest[1:]}"
    next_major = int(match.group("major")) + 1
    return f"@{flipped} # v{next_major}.0.0"


def bump_action_pins(source: str) -> str:
    """Bump every @<40hex> # vX.Y.Z action pin in source to a new digest and major."""
    return ACTION_PIN_COMMENT_RE.sub(_bump_one_action_pin, source)


def _run_with_bumped_pins(
    source: str,
    run_source: Callable[[str], list[str]],
) -> list[str]:
    """Run workflow regressions on source and again with every action pin bumped."""
    failures = list(run_source(source))
    bumped = bump_action_pins(source)
    if bumped == source:
        failures.append("bumped pin: bump_action_pins did not mutate workflow text")
        return failures
    failures.extend(f"bumped pin: {failure}" for failure in run_source(bumped))
    return failures


def _render_pr_workflow_cases(source: str) -> dict[str, tuple[str, str]]:
    """Planted mutations of changelog-render-pr.yml (ADR-0252)."""
    cases = _render_pr_workflow_cases_top(source)
    cases.update(_render_pr_workflow_cases_steps(source))
    cases.update(_render_pr_workflow_cases_contract(source))
    return cases


def _all_rejected(name: str, mutated: str, original: str, validate, expected: str) -> list[str]:
    if mutated == original:
        return [f"tester publish regression: {name} mutation changed nothing"]
    if not any(expected in error for error in validate(mutated)):
        return [f"tester publish regression: {name} was accepted"]
    return []


def _tester_trigger_job_cases(text: str) -> dict[str, tuple[str, str]]:
    pinned = r"([0-9a-f]{40}) # v\d+\.\d+\.\d+"
    return {
        "push trigger": (
            text.replace("on:\n", "on:\n  push:\n    branches: [master]\n", 1),
            "triggers must be exactly",
        ),
        "no schedule trigger": (
            text.replace("  schedule:\n    - cron: '17 2 * * *'\n", "", 1),
            "triggers must be exactly",
        ),
        "second cron entry": (
            text.replace("    - cron: '17 2 * * *'\n", "    - cron: '17 2 * * *'\n    - cron: '17 3 * * *'\n", 1),
            "schedule needs exactly one cron entry",
        ),
        "workflow_run trigger": (
            text.replace("  workflow_dispatch:\n    inputs:", "  workflow_run:\n    workflows: [CI]\n  workflow_dispatch:\n    inputs:", 1),
            "triggers must be exactly",
        ),
        "floating action tag": (
            re.sub(r"(actions/attest@)" + pinned, r"\1v4", text, count=1),
            "must be pinned by full commit digest",
        ),
        "pin without release comment": (
            re.sub(r"(actions/checkout@[0-9a-f]{40}) # v\d+\.\d+\.\d+", r"\1", text, count=1),
            "must be pinned by full commit digest",
        ),
    }


def _tester_ref_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0199: the validate job resolves the ref through the planted-ref checked script."""
    return {
        "validate without the ref check": (
            text.replace('check-publish-ref.sh "$INPUT_REF" "$GITHUB_SHA"', 'check-publish-ref.sh "$INPUT_REF"', 1),
            "validate job is missing bash scripts/release/check-publish-ref.sh",
        ),
        "validate without the ref check self-test": (
            text.replace("bash scripts/release/check-publish-ref.sh --self-test", "true", 1),
            "validate job is missing bash scripts/release/check-publish-ref.sh --self-test",
        ),
        "validate runs the ref check self-test after the check": (
            text.replace("bash scripts/release/check-publish-ref.sh --self-test", "true", 1).replace(
                'check-publish-ref.sh "$INPUT_REF" "$GITHUB_SHA")"',
                'check-publish-ref.sh "$INPUT_REF" "$GITHUB_SHA")"\n'
                "          bash scripts/release/check-publish-ref.sh --self-test",
                1,
            ),
            "self-test before the ref check",
        ),
        "run name without the input ref": (
            text.replace("${{ inputs.ref || github.sha }}", "${{ github.sha }}", 1),
            "run-name must be tester-publish",
        ),
    }


def _tester_job_cases(text: str) -> dict[str, tuple[str, str]]:
    draft = "      - name: Stop on a draft pull request"
    return {
        **_tester_ref_cases(text),
        "publish without environment": (
            text.replace("    environment: tester-publish\n", "", 1),
            "publish job is missing environment: tester-publish",
        ),
        "publish on pull_request": (
            text.replace(
                "    needs: validate\n    if: github.event_name == 'workflow_dispatch'\n",
                "    needs: validate\n",
                1,
            ),
            "publish job must run only on workflow_dispatch",
        ),
        "build job pushes": (
            replace_in_job(text, "build", "          docker build \\\n", "          docker push x\n          docker build \\\n"),
            "job build must not use docker push",
        ),
        "build job holds packages: write": (
            replace_in_job(text, "build", "    timeout-minutes: 90\n", "    timeout-minutes: 90\n    permissions:\n      packages: write\n"),
            "job build must not use packages: write",
        ),
        "no draft step": (
            text.replace("name: Stop on a draft pull request", "name: Other", 1),
            "must stop on a draft pull request",
        ),
        "draft step after checkout": (
            text.replace(
                draft,
                "      - uses: actions/checkout@" + "0" * 40 + " # v1.0.0\n        with:\n          persist-credentials: false\n" + draft,
                1,
            ),
            "must stop on a draft pull request",
        ),
        "checkout keeps credentials": (
            text.replace("          persist-credentials: false\n", "", 1),
            "must set persist-credentials: false",
        ),
        "write permission at top level": (
            text.replace("permissions:\n  contents: read\n", "permissions:\n  contents: write\n", 1),
            "top-level permissions must be contents: read only",
        ),
        "inline build-config load": (
            text.replace(
                LOAD_CONFIG_ACTION_USES,
                'run: grep -E "^(FFMPEG_REMOTE|FFMPEG_TAG|FFMPEG_COMMIT)=" build-config.env >> "$GITHUB_ENV"',
                1,
            ),
            'must not inline build-config.env >> "$GITHUB_ENV"',
        ),
    }


def _tester_cost_cases(text: str) -> dict[str, tuple[str, str]]:
    """#235: a docs-only pull request does not start the image build."""
    return {
        "docs path in the filter": (
            text.replace("      - 'LICENSES/**'\n", "      - 'LICENSES/**'\n      - 'docs/**'\n", 1),
            "match a docs-only change (docs/development/tester-image.md)",
        ),
        "catch-all path in the filter": (
            text.replace("      - 'LICENSES/**'\n", "      - '**'\n", 1),
            "match a docs-only change (CHANGELOG.md)",
        ),
        "markdown path in the filter": (
            text.replace("      - 'LICENSES/**'\n", "      - '**/*.md'\n", 1),
            "match a docs-only change (README.md)",
        ),
        "tester tools dropped from the filter": (
            text.replace("      - 'tools/tester/**'\n", "", 1),
            "miss an image input (tools/tester/Containerfile)",
        ),
        "libpelorus dropped from the filter": (
            text.replace("      - 'libpelorus/**'\n", "", 1),
            "miss an image input (libpelorus/src/pelorus.c)",
        ),
        "no paths filter": (
            re.sub(r"    paths:\n(?:      - .*\n)+", "", text, count=1),
            "pull_request needs a paths filter",
        ),
    }


def _tester_nightly_cases(text: str) -> dict[str, tuple[str, str]]:
    """#235: the nightly schedule never reaches publish; every job has a bounded timeout."""
    publish_if = "    needs: validate\n    if: github.event_name == 'workflow_dispatch'\n"
    validate_if = "    if: github.event_name == 'workflow_dispatch'\n    runs-on"
    return {
        "nightly reaches publish": (
            text.replace(
                publish_if,
                "    needs: validate\n    if: github.event_name == 'workflow_dispatch' || github.event_name == 'schedule'\n",
                1,
            ),
            "job publish must not run on schedule",
        ),
        "nightly reaches validate": (
            text.replace(
                validate_if,
                "    if: github.event_name == 'workflow_dispatch' || github.event_name == 'schedule'\n    runs-on",
                1,
            ),
            "job validate must not run on schedule",
        ),
        "publish negates dispatch": (
            text.replace(
                publish_if,
                "    needs: validate\n    if: github.event_name != 'workflow_dispatch'\n",
                1,
            ),
            "job publish must not negate workflow_dispatch",
        ),
        "publish runs always": (
            text.replace(publish_if, "    needs: validate\n    if: always()\n", 1),
            "job publish must not run on schedule or use always()",
        ),
        "nightly build runs always": (
            text.replace(" || github.event_name == 'schedule'\n", " || always()\n", 1),
            "build job must run only on pull_request or schedule",
        ),
        **_tester_timeout_cases(text),
    }


def _tester_timeout_cases(text: str) -> dict[str, tuple[str, str]]:
    """#235: every tester job has a bounded numeric timeout."""
    return {
        "build timeout removed": (
            replace_in_job(text, "build", "    timeout-minutes: 90\n", ""),
            "job build needs a numeric timeout-minutes",
        ),
        "build timeout too large": (
            replace_in_job(
                text, "build", "timeout-minutes: 90", "timeout-minutes: 360"
            ),
            "job build timeout-minutes 360 exceeds its cap 90",
        ),
        "publish timeout too large": (
            replace_in_job(
                text, "publish", "timeout-minutes: 150", "timeout-minutes: 151"
            ),
            "job publish timeout-minutes 151 exceeds its cap 150",
        ),
        "timeout from an expression": (
            replace_in_job(
                text,
                "validate",
                "timeout-minutes: 10",
                "timeout-minutes: ${{ vars.T }}",
            ),
            "job validate needs a numeric timeout-minutes",
        ),
    }


def _tester_gate_cases(text: str) -> dict[str, tuple[str, str]]:
    return {
        "no licence record step": (
            replace_in_job(text, "publish", "name: Licence record is valid and its gate refuses planted defects", "name: Other"),
            "publish job is missing name: Licence record is valid",
        ),
        "no licence record gate on the image": (
            text.replace("name: Licence record gate on the built image", "name: Other", 1),
            "publish job is missing name: Licence record gate on the built image",
        ),
        "licence record self-test dropped": (
            text.replace("python3 -I -B tools/tester/licensing.py self-test", "true"),
            "publish job is missing python3 -I -B tools/tester/licensing.py self-test",
        ),
        "licence record gate on the image dropped": (
            text.replace('/opt/pelorus/tester/licensing.py check --kit "${KIT}" --root /', "/opt/pelorus/tester/licensing.py record"),
            'publish job is missing /opt/pelorus/tester/licensing.py check --kit "${KIT}" --root /',
        ),
        "no licence gate on the image": (
            text.replace("name: Licence gate on the built image", "name: Other", 1),
            "publish job is missing name: Licence gate on the built image",
        ),
        "no planted-flag self-test": (
            text.replace("bash tools/tester/check-ffmpeg-licence-self-test.sh", "true"),
            "publish job is missing bash tools/tester/check-ffmpeg-licence-self-test.sh",
        ),
        "planted nonfree flag": (
            text + "\n# --enable-nonfree\n",
            "forbidden workflow token --enable-nonfree",
        ),
        "planted cuda-nvcc flag": (
            text + "\n# --enable-cuda-nvcc\n",
            "forbidden workflow token --enable-cuda-nvcc",
        ),
    }


def _tester_build_kit_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0180: the pull-request build covers every kit and checks its no-device report."""
    return {
        "build job drops a kit": (
            replace_in_job(text, "build", "kit: [generic, nvidia, intel]", "kit: [generic, nvidia]"),
            "build job is missing kit: [generic, nvidia, intel]",
        ),
        "build job skips the no-device report": (
            replace_in_job(text, "build", '/report/report.json" --kit "${KIT}"', '/report/report.json"'),
            "build job is missing pelorus_tester_report.py validate",
        ),
        "build job builds one fixed kit": (
            replace_in_job(text, "build", '--target "final-${KIT}"', "--target final-generic"),
            'build job is missing --target "final-${KIT}"',
        ),
        "build job without the shared series": (
            replace_in_job(text, "build", TESTER_SERIES_FETCH, "run: true\n"),
            "build job must fetch and verify the shared FFmpeg fix series",
        ),
        "publish job without the shared series": (
            replace_in_job(text, "publish", TESTER_SERIES_FETCH, "run: true\n"),
            "publish job must fetch and verify the shared FFmpeg fix series",
        ),
        "build job without cosign": (
            replace_in_job(text, "build", "uses: sigstore/cosign-installer@", "uses: other/cosign@"),
            "build job is missing uses: sigstore/cosign-installer@",
        ),
    }


def _tester_kit_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0180: every kit publishes, with its own tags, and one kit never cancels another."""
    return {
        "publish drops a kit": (
            replace_in_job(text, "publish", "kit: [generic, nvidia, intel]", "kit: [generic, intel]"),
            "publish job is missing         kit: [generic, nvidia, intel]",
        ),
        "publish is fail-fast": (
            replace_in_job(text, "publish", "fail-fast: false", "fail-fast: true"),
            "publish job is missing       fail-fast: false",
        ),
        "generic tag shape changed": (
            text.replace('tag="tester-${STAMP}"', 'tag="tester-generic-${STAMP}"', 1),
            'publish job is missing tag="tester-${STAMP}"',
        ),
        "vendor tag without the kit": (
            text.replace('tag="tester-${KIT}-${STAMP}"', 'tag="tester-${STAMP}-x"', 1),
            'publish job is missing tag="tester-${KIT}-${STAMP}"',
        ),
        "report not checked against the kit": (
            replace_in_job(text, "publish", '/report/report.json" --kit "${KIT}"', '/report/report.json"'),
            'publish job is missing pelorus_tester_report.py validate "${RUNNER_TEMP}/report/report.json" --kit',
        ),
        "licence record gate without the kit": (
            text.replace('licensing.py check --kit "${KIT}" --root /', "licensing.py check --kit generic --root /", 1),
            'publish job is missing /opt/pelorus/tester/licensing.py check --kit "${KIT}"',
        ),
        "-source of one fixed kit": (
            text.replace('--target "source-${KIT}"', "--target source-generic", 1),
            'publish job is missing --target "source-${KIT}"',
        ),
    }


def _tester_publish_cases(text: str) -> dict[str, tuple[str, str]]:
    sbom = "      - name: SBOM of the tester image (SPDX JSON)\n"
    sbom_path = "sbom-path: ${{ runner.temp }}/tester.spdx.json\n          push-to-registry: "
    return {
        "no -source image": (
            text.replace('--target "source-${KIT}"', '--target "final-${KIT}"', 1),
            'publish job is missing --target "source-${KIT}"',
        ),
        "SBOM not pushed to registry": (
            text.replace(sbom_path + "true", sbom_path + "false", 1),
            "must attest the image, its SBOM",
        ),
        "no SBOM": (
            text.replace("anchore/sbom-action@", "other/sbom-action@", 1),
            "publish job is missing uses: anchore/sbom-action@",
        ),
        "-source image unsigned": (
            text.replace('          cosign sign --yes "${IMAGE}@${SOURCE_DIGEST}"\n', "", 1),
            "must sign both",
        ),
        "no signature verification": (
            text.replace("cosign verify \\\n", "cosign inspect \\\n", 1),
            "publish job is missing cosign verify",
        ),
        "no attestation verification": (
            text.replace("gh attestation verify", "gh attestation download"),
            "publish job is missing gh attestation verify",
        ),
        "signing before the push": (
            text.replace(sbom, "      - run: cosign sign --yes x\n" + sbom, 1),
            "publish steps are out of order",
        ),
        "no anonymous pull check": (
            text.replace("name: The package is public", "name: Other", 1),
            "publish job is missing name: The package is public",
        ),
        "runner floats": (
            text.replace("ubuntu-26.04", "ubuntu-latest", 1),
            "forbidden workflow token ubuntu-latest",
        ),
    }


def _tester_arm64_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0208, #170: generic kit tester image built natively on arm64."""
    arm64_block = workflow_job_blocks(text).get("build-arm64", "")
    return {
        "build-arm64 runner is not arm64": (
            replace_in_job(
                text, "build-arm64", f"runs-on: {ARM64_RUNNER}", "runs-on: ubuntu-26.04"
            ),
            f"job build-arm64 must run exactly on {ARM64_RUNNER}",
        ),
        "build-arm64 job dropped": (
            text.replace(arm64_block, "", 1) if arm64_block else text,
            "missing job build-arm64",
        ),
        "build-arm64 platform check removed": (
            replace_in_job(
                text,
                "build-arm64",
                "docker image inspect --format '{{.Os}}/{{.Architecture}}'",
                "true",
            ),
            "build-arm64 job is missing docker image inspect",
        ),
        "build-arm64 aarch64 report check removed": (
            replace_in_job(text, "build-arm64", '"aarch64"', '"other"'),
            'build-arm64 job is missing "aarch64"',
        ),
        "build-arm64 runs always": (
            replace_in_job(
                text,
                "build-arm64",
                " || github.event_name == 'schedule'\n",
                " || always()\n",
            ),
            "build-arm64 job must run only on pull_request or schedule",
        ),
        "build-arm64 pushes": (
            replace_in_job(
                text,
                "build-arm64",
                "          docker build \\\n",
                "          docker push x\n          docker build \\\n",
            ),
            "job build-arm64 must not use docker push",
        ),
    }


def _tester_publish_load_cases(text: str) -> dict[str, tuple[str, str]]:
    """Prove tester-publish publish job requires actions checkout and separate action path."""
    action = f"uses: ./{TESTER_PUBLISH_ACTIONS_DIR}/.github/actions/load-build-config"
    checkout_pat = re.compile(
        r"[ ]+- (?:name: [^\n]*\n[ ]+)?uses: actions/checkout@[^\n]*\n(?:[ ]+(?!- )\S[^\n]*\n)*?[ ]+path: \.actions\n"
    )
    step_match = checkout_pat.search(text)
    step = step_match.group(0) if step_match else ""
    load_step = (
        "      - name: Load build configuration\n"
        "        uses: ./.actions/.github/actions/load-build-config\n"
    )
    return {
        "publish loads un-namespaced load-build-config": (
            text.replace(action, "uses: ./.github/actions/load-build-config", 1),
            f"job publish build-config step is missing uses: ./{TESTER_PUBLISH_ACTIONS_DIR}/.github/actions/load-build-config",
        ),
        "publish job without actions checkout": (
            checkout_pat.sub("", text, count=1),
            "job publish must check out workflow actions",
        ),
        "publish actions checkout after load step": (
            text.replace(step, "", 1).replace(load_step, load_step + step, 1),
            "actions checkout must precede Load build configuration",
        ),
        "publish actions checkout wrong ref": (
            text.replace(
                step,
                step.replace("ref: ${{ github.sha }}", "ref: ${{ needs.validate.outputs.sha }}", 1),
                1,
            ),
            "actions checkout must set ref: ${{ github.sha }}",
        ),
        "publish actions checkout persists credentials": (
            text.replace(
                step,
                step.replace("persist-credentials: false", "persist-credentials: true", 1),
                1,
            ),
            "actions checkout must set persist-credentials: false",
        ),
        "publish actions checkout wrong path": (
            text.replace(step, step.replace("path: .actions", "path: .", 1), 1),
            "actions checkout must set path: .actions",
        ),
    }


def _move_block_after(text: str, moved: str, anchor: str) -> str:
    """Remove `moved` and reinsert it after `anchor`; no-op when either is missing."""
    if not moved or not anchor or moved not in text or anchor not in text:
        return text
    return text.replace(moved, "", 1).replace(anchor, anchor + moved, 1)


def _tester_publish_checkout_order_cases(text: str) -> dict[str, tuple[str, str]]:
    """Target checkout after the actions checkout, adjacent or not, must fail."""
    checkout_pat = re.compile(
        r"[ ]+- (?:name: [^\n]*\n[ ]+)?uses: actions/checkout@[^\n]*\n(?:[ ]+(?!- )\S[^\n]*\n)*?[ ]+path: \.actions\n"
    )
    target_pat = re.compile(
        r"[ ]+- uses: actions/checkout@[^\n]*\n[ ]+with:\n[ ]+ref: \${{ needs\.validate\.outputs\.sha }}\n[ ]+persist-credentials: false\n"
    )
    step_match = checkout_pat.search(text)
    target_match = target_pat.search(text)
    step = step_match.group(0) if step_match else ""
    target_step = target_match.group(0) if target_match else ""
    spacer = "      # planted spacer between the two checkouts\n"
    spaced = text.replace(target_step, target_step + spacer, 1) if target_step else text
    return {
        "publish target checkout after actions checkout": (
            _move_block_after(text, target_step, step),
            "target checkout must precede the actions checkout",
        ),
        "publish target checkout after non-adjacent actions checkout": (
            _move_block_after(spaced, target_step, step),
            "target checkout must precede the actions checkout",
        ),
    }


def _tester_publish_checkout_key_cases(text: str) -> dict[str, tuple[str, str]]:
    """Actions checkout keys inside comments must not satisfy the validator."""
    checkout_pat = re.compile(
        r"[ ]+- (?:name: [^\n]*\n[ ]+)?uses: actions/checkout@[^\n]*\n(?:[ ]+(?!- )\S[^\n]*\n)*?[ ]+path: \.actions\n"
    )
    step_match = checkout_pat.search(text)
    step = step_match.group(0) if step_match else ""
    return {
        "publish actions checkout persist-credentials only in a comment": (
            text.replace(
                step,
                step.replace(
                    "          persist-credentials: false\n",
                    "          # persist-credentials: false\n          persist-credentials: true\n",
                    1,
                ),
                1,
            ),
            "actions checkout must set persist-credentials: false",
        ),
        "publish actions checkout ref only in a comment": (
            text.replace(
                step,
                step.replace(
                    "          ref: ${{ github.sha }}\n",
                    "          # ref: ${{ github.sha }}\n          ref: main\n",
                    1,
                ),
                1,
            ),
            "actions checkout must set ref: ${{ github.sha }}",
        ),
        "publish actions checkout ref only under env": (
            text.replace(
                step,
                step.replace(
                    "          ref: ${{ github.sha }}\n",
                    "          ref: main\n",
                    1,
                )
                + "        env:\n          ref: ${{ github.sha }}\n",
                1,
            ),
            "actions checkout must set ref: ${{ github.sha }}",
        ),
        "publish actions checkout persist-credentials only under env": (
            text.replace(
                step,
                step.replace(
                    "          persist-credentials: false\n",
                    "          persist-credentials: true\n",
                    1,
                )
                + "        env:\n          persist-credentials: false\n",
                1,
            ),
            "actions checkout must set persist-credentials: false",
        ),
    }


def _tester_workflow_cases(text: str) -> dict[str, tuple[str, str]]:
    return {
        **_tester_trigger_job_cases(text),
        **_tester_job_cases(text),
        **_tester_cost_cases(text),
        **_tester_nightly_cases(text),
        **_tester_gate_cases(text),
        **_tester_publish_cases(text),
        **_tester_publish_load_cases(text),
        **_tester_publish_checkout_order_cases(text),
        **_tester_publish_checkout_key_cases(text),
        **_tester_kit_cases(text),
        **_tester_build_kit_cases(text),
        **_tester_arm64_cases(text),
    }


def _tester_containerfile_licence_cases(text: str) -> dict[str, tuple[str, str]]:
    """The licence flags, the gates and their order in every kit."""
    flags = '"--enable-gpl --enable-version3"'
    return {
        "nonfree default": (
            text.replace(flags, '"--enable-gpl --enable-version3 --enable-nonfree"', 1),
            "forbidden FFmpeg flag --enable-nonfree",
        ),
        "planted cuda-sdk": (text + "\n# --enable-cuda-sdk\n", "forbidden FFmpeg flag --enable-cuda-sdk"),
        "planted fdk-aac": (text + "\n# --enable-libfdk-aac\n", "forbidden FFmpeg flag --enable-libfdk-aac"),
        "planted decklink": (text + "\n# --enable-decklink\n", "forbidden FFmpeg flag --enable-decklink"),
        "LGPL default": (
            text.replace(flags, '"--enable-version3"', 1),
            "licence flags must default to",
        ),
        "gate scripts not copied": (
            text.replace("tools/tester/check-ffmpeg-licence-self-test.sh /opt/gate/", "/opt/gate/", 1),
            "stage build must copy build-ffmpeg.sh and the licence gate",
        ),
        "kit built without the gate script": (
            text.replace("RUN /opt/gate/build-ffmpeg.sh --enable-libvpl", "RUN /src/ffmpeg/configure --enable-libvpl", 1),
            "stage build-intel must build FFmpeg with /opt/gate/build-ffmpeg.sh",
        ),
        "licence self-test removed": (
            text.replace("licensing.py self-test", "licensing.py record", 1),
            "stage licence-generic must run licensing.py self-test",
        ),
        "licence check of another kit": (
            text.replace("licensing.py check --kit nvidia ", "licensing.py check --kit generic ", 1),
            "stage licence-nvidia must run licensing.py self-test, notices --kit nvidia and check --kit nvidia",
        ),
        "licence check before notices": (
            text.replace("licensing.py notices --kit nvidia", "licensing.py zzz --kit nvidia", 1)
            .replace("licensing.py check --kit nvidia", "licensing.py notices --kit nvidia", 1)
            .replace("licensing.py zzz --kit nvidia", "licensing.py check --kit nvidia", 1),
            "stage licence-nvidia must run licensing.py self-test",
        ),
        "final skips the licence stage": (
            text.replace("COPY --from=licence-nvidia ", "COPY --from=assembled-nvidia ", 1),
            "stage final-nvidia must copy from stage licence-nvidia",
        ),
        "licence stage without the commit": (
            text.replace("ARG FFMPEG_COMMIT\nARG PELORUS_COMMIT\nRUN python3", "ARG PELORUS_COMMIT\nRUN python3", 1),
            "stage licence-generic needs ARG FFMPEG_COMMIT",
        ),
        "floating base image": (
            re.sub(r"(ARG DEBIAN_IMAGE=\S+)@sha256:[0-9a-f]{64}", r"\1", text, count=1),
            "base image must be pinned by digest",
        ),
    }


def _tester_containerfile_stage_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0180: every kit has its stages, its kit name and its own FFmpeg tree in -source."""
    return {
        "no nvidia -source stage": (
            text.replace("AS source-nvidia", "AS other", 1),
            "missing stage AS source-nvidia",
        ),
        "no intel licence stage": (
            text.replace("AS licence-intel", "AS other", 1),
            "missing stage AS licence-intel",
        ),
        "final without its kit": (
            text.replace("PELORUS_TESTER_KIT=intel ", "PELORUS_TESTER_KIT=generic ", 1),
            "stage final-intel must set PELORUS_TESTER_KIT=intel",
        ),
        "-source without the kit's FFmpeg tree": (
            text.replace("COPY --from=build-intel /opt/source /source/ffmpeg", "COPY --from=build-generic /opt/source /source/ffmpeg", 1),
            "stage source-intel is missing COPY --from=build-intel /opt/source /source/ffmpeg",
        ),
        "shared series pin not re-checked": (
            text.replace("/src/pelorus/scripts/fetch-ffmpeg-series.sh --unpack", "tar -xzf", 1),
            "stage build is missing /src/pelorus/scripts/fetch-ffmpeg-series.sh --unpack",
        ),
        "shared series applied after the Pelorus stack": (
            text.replace("/src/ffmpeg-series/series/series.txt", "SWAP", 1)
            .replace("/src/pelorus/ffmpeg-patches/series.txt", "/src/ffmpeg-series/series/series.txt", 1)
            .replace("SWAP", "/src/pelorus/ffmpeg-patches/series.txt", 1),
            "stage build must apply the shared FFmpeg fix series before",
        ),
    }


def _tester_containerfile_vendor_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0180: what each vendor kit needs, and no vendor driver or non-free package."""
    intel_apt = "        intel-media-va-driver-non-free libdav1d7"
    return {
        "nvidia without the graphics capability": (
            text.replace("NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics", "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video", 1),
            "stage final-nvidia is missing NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics",
        ),
        "nvidia without libXext for the host ICD": (
            text.replace("libdav1d7 libegl1 libxext6", "libdav1d7 libegl1", 1),
            "stage assembled-nvidia is missing libxext6",
        ),
        "nvidia without the GLVND libEGL for the host ICD": (
            text.replace("libdav1d7 libegl1 libxext6", "libdav1d7 libxext6", 1),
            "stage assembled-nvidia is missing libegl1",
        ),
        "intel without libdrm picks the first render node": (
            text.replace("--enable-vaapi --enable-libdrm", "--enable-vaapi", 1),
            "stage build-intel is missing --enable-libvpl --enable-vaapi --enable-libdrm",
        ),
        "intel without an AV1 decoder for the steering check": (
            text.replace("--disable-xlib --enable-libdav1d", "--disable-xlib", 1),
            "stage build-intel is missing --enable-libdav1d",
        ),
        "nvidia without NVENC": (
            text.replace("--enable-ffnvcodec --enable-nvenc", "--enable-ffnvcodec", 1),
            "stage build-nvidia is missing --enable-ffnvcodec --enable-nvenc",
        ),
        "planted NVIDIA driver package": (
            text.replace(intel_apt, "        libnvidia-encode1 " + intel_apt.strip(), 1),
            "forbidden package libnvidia-encode1",
        ),
        "planted CUDA toolkit": (
            text.replace("libva-dev libvpl-dev", "libva-dev libvpl-dev nvidia-cuda-toolkit", 1),
            "forbidden package nvidia-cuda-toolkit",
        ),
        "non-free archive component": (
            text.replace("RUN sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources",
                         "RUN sed -i 's/^Components: main$/Components: main contrib/' /etc/apt/sources.list.d/debian.sources", 1),
            "a non-free or contrib archive component is enabled",
        ),
    }


def _tester_containerfile_cases(text: str) -> dict[str, tuple[str, str]]:
    return {
        **_tester_containerfile_licence_cases(text),
        **_tester_containerfile_stage_cases(text),
        **_tester_containerfile_vendor_cases(text),
        **_tester_nonfree_exception_cases(text),
    }


def _tester_nonfree_exception_cases(text: str) -> dict[str, tuple[str, str]]:
    """ADR-0180 decision 4a: the one non-free package stays in the Intel kit, and nothing else follows it."""
    nvidia_apt = "    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libdav1d7 libegl1"
    return {
        "non-free media driver in the NVIDIA kit": (
            text.replace(nvidia_apt, nvidia_apt.replace("libdav1d7", TESTER_NONFREE_PACKAGE + " libdav1d7"), 1),
            f"forbidden package {TESTER_NONFREE_PACKAGE}",
        ),
        "non-free media driver in the build stage": (
            text.replace("libva-dev libvpl-dev", "libva-dev libvpl-dev " + TESTER_NONFREE_PACKAGE, 1),
            f"forbidden package {TESTER_NONFREE_PACKAGE}",
        ),
        "non-free area enabled in the generic kit": (
            text.replace("FROM base AS assembled-generic\nSHELL [\"/bin/bash\", \"-o\", \"pipefail\", \"-c\"]\n",
                         "FROM base AS assembled-generic\nSHELL [\"/bin/bash\", \"-o\", \"pipefail\", \"-c\"]\n"
                         f"RUN sed -i '{TESTER_NONFREE_AREA_SED}' /etc/apt/sources.list.d/debian.sources\n", 1),
            "a non-free or contrib archive component is enabled",
        ),
        "contrib area enabled in the Intel kit": (
            text.replace(TESTER_NONFREE_AREA_SED, "s/^Components: main$/Components: main non-free contrib/", 1),
            "a non-free or contrib archive component is enabled",
        ),
        "second non-free package in the Intel kit": (
            text.replace(TESTER_NONFREE_PACKAGE + " libdav1d7", TESTER_NONFREE_PACKAGE + " firmware-misc-nonfree libdav1d7", 1),
            "forbidden package firmware-misc-nonfree",
        ),
        "Intel kit without the non-free media driver": (
            text.replace(TESTER_NONFREE_PACKAGE + " libdav1d7", "intel-media-va-driver libdav1d7", 1),
            f"stage assembled-intel is missing {TESTER_NONFREE_PACKAGE}",
        ),
        "Intel -source without the non-free area": (
            text.replace(" -e '" + TESTER_NONFREE_AREA_SED + "'", "", 1),
            f"stage debian-sources-intel is missing {TESTER_NONFREE_AREA_SED}",
        ),
    }


def _tester_build_script_cases(text: str) -> dict[str, tuple[str, str]]:
    gate = "/opt/gate/check-ffmpeg-licence.sh /opt/ffmpeg/bin/ffmpeg\n"
    selftest = "/opt/gate/check-ffmpeg-licence-self-test.sh\n"
    return {
        "gate removed": (text.replace(gate, "true\n", 1), "the licence gate self-test must run, then the gate"),
        "gate self-test removed": (text.replace(selftest, "true\n", 1), "the licence gate self-test must run, then the gate"),
        "gate before its self-test": (
            text.replace(selftest, "SELFTEST\n", 1).replace(gate, selftest, 1).replace("SELFTEST\n", gate, 1),
            "the licence gate self-test must run, then the gate",
        ),
        "kit flag guard removed": (
            text.replace("is a licence decision, not a kit feature; refused", "accepted", 1),
            "build-ffmpeg.sh is missing is a licence decision",
        ),
        "planted nonfree flag": (text + "\n# --enable-nonfree\n", "forbidden FFmpeg flag --enable-nonfree"),
        "configure line not kept": (
            text.replace("/opt/source/ffmpeg-configure-line.txt", "/dev/null", 1),
            "build-ffmpeg.sh is missing /opt/source/ffmpeg-configure-line.txt",
        ),
        "shared series left out of the -source image": (
            text.replace("/src/ffmpeg-series-release/ffmpeg-patches-*.tar.gz /opt/source/", "/dev/null /tmp/", 1),
            "build-ffmpeg.sh is missing /src/ffmpeg-series-release/",
        ),
    }


def _candidate_legs_failures() -> list[str]:
    release = WORKFLOWS[1].read_text(encoding="utf-8")
    legs = CANDIDATE_LEGS.read_text(encoding="utf-8")
    names = {p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")}
    failures: list[str] = []
    if validate_candidate_legs_text(legs, release, names):
        failures.append("tester publish regression: the shipped candidate legs are rejected")
    cases = {
        "leg names a missing job": (legs.replace('"job": "ci"', '"job": "nope"', 1), release),
        "leg names a missing workflow": (legs.replace("tester-publish.yml", "gone.yml", 1), release),
        "needs leg the release build does not need": (
            legs,
            release.replace("    needs: ci\n", "    needs: []\n", 1),
        ),
        "legs file is not JSON": ("{", release),
    }
    for name, (legs_text, release_text) in cases.items():
        if release_text == release and legs_text == legs and "need" not in name:
            failures.append(f"tester publish regression: {name} mutation changed nothing")
        elif not validate_candidate_legs_text(legs_text, release_text, names):
            failures.append(f"tester publish regression: {name} was accepted")
    return failures


def tester_publish_regressions() -> list[str]:
    """Prove each ADR-0173/0176 publish rule rejects its planted defect."""
    failures: list[str] = []
    workflow = TESTER_PUBLISH.read_text(encoding="utf-8")
    wf_rel = TESTER_PUBLISH.relative_to(ROOT).as_posix()
    container = TESTER_CONTAINERFILE.read_text(encoding="utf-8")
    cf_rel = TESTER_CONTAINERFILE.relative_to(ROOT).as_posix()
    script = TESTER_BUILD_SCRIPT.read_text(encoding="utf-8")
    sc_rel = TESTER_BUILD_SCRIPT.relative_to(ROOT).as_posix()
    if validate_tester_publish_text(wf_rel, workflow):
        failures.append("tester publish regression: the current workflow is rejected")
    if validate_tester_containerfile_text(cf_rel, container):
        failures.append("tester publish regression: the current Containerfile is rejected")
    if validate_tester_build_script_text(sc_rel, script):
        failures.append("tester publish regression: the current build-ffmpeg.sh is rejected")
    for name, (mutated, expected) in _tester_build_script_cases(script).items():
        failures.extend(
            _all_rejected(name, mutated, script, lambda t: validate_tester_build_script_text(sc_rel, t), expected)
        )
    for name, (mutated, expected) in _tester_workflow_cases(workflow).items():
        failures.extend(
            _all_rejected(name, mutated, workflow, lambda t: validate_tester_publish_text(wf_rel, t), expected)
        )
    for name, (mutated, expected) in _tester_containerfile_cases(container).items():
        failures.extend(
            _all_rejected(name, mutated, container, lambda t: validate_tester_containerfile_text(cf_rel, t), expected)
        )
    return failures + _candidate_legs_failures() + rc_release_regressions()


def _rc_build_cases(build: str) -> dict[str, tuple[str, str]]:
    return {
        "no tag shape step": (
            build.replace("name: Release tag shape and rc numbering", "name: Other", 1),
            "release build is missing the tag shape and rc numbering step",
        ),
        "shape step does not read existing tags": (
            build.replace("git ls-remote --tags --refs origin", "git tag --list", 1),
            "tag shape step is missing git ls-remote",
        ),
        "shape step accepts an empty tag list": (
            build.replace('          test -s "$RUNNER_TEMP/tags.txt"\n', "", 1),
            "tag shape step is missing test -s",
        ),
        "shape step does not read published releases": (
            build.replace("gh api --paginate --slurp", "echo", 1),
            "tag shape step is missing gh api --paginate --slurp",
        ),
        "shape step ignores published releases": (
            build.replace("--releases-file", "--other-file", 1),
            "tag shape step is missing --releases-file",
        ),
        "no version file check": (
            build.replace("verify-release.py version", "verify-release.py other", 1),
            "tag==version step is missing python3 -I scripts/release/verify-release.py version",
        ),
        "no candidate legs step": (
            build.replace(
                "name: Candidate legs are green on this commit", "name: Other", 1
            ),
            "release build is missing the candidate legs step",
        ),
        "legs step for every tag": (
            build.replace(" && steps.tag.outputs.prerelease == 'true'", "", 1),
            "candidate legs step is missing steps.tag.outputs.prerelease == 'true'",
        ),
        "legs checked against another commit": (
            build.replace('--sha "$GITHUB_SHA"', '--sha "$GITHUB_REF"', 1),
            'candidate legs step is missing --sha "$GITHUB_SHA"',
        ),
        "no prerelease output": (
            build.replace("prerelease: ${{ steps.tag.outputs.prerelease }}", "", 1),
            "release build is missing prerelease: ${{ steps.tag.outputs.prerelease }}",
        ),
    }


def _rc_release_cases(release: str) -> dict[str, tuple[str, str]]:
    return {
        "rc published as a normal release": (
            release.replace("true) kind=(--prerelease --latest=false) ;;", "true) kind=() ;;", 1),
            "publish job is missing true) kind=(--prerelease --latest=false) ;;",
        ),
        "kind flags not passed": (
            release.replace('"${kind[@]}"', "", 1),
            'publish job is missing "${kind[@]}"',
        ),
        "unclassified tag treated as final": (
            release.replace('*) echo "::error::release build did not classify', '*) echo "::notice::', 1),
            "publish job is missing *) echo",
        ),
        "no flag read-back": (
            release.replace("--json isPrerelease", "--json url", 1),
            "publish job is missing --json isPrerelease",
        ),
        "prerelease output not consumed": (
            release.replace("PRERELEASE: ${{ needs.build.outputs.prerelease }}", "PRERELEASE: ''", 1),
            "publish job is missing PRERELEASE:",
        ),
    }


def _release_reusable_trigger_cases(release: str) -> dict[str, tuple[str, str]]:
    """Plant an untrusted trigger on the release workflow that calls local reusable workflows."""
    return {
        "release caller on workflow_run": (
            release.replace(
                "  workflow_dispatch:\n",
                "  workflow_dispatch:\n  workflow_run:\n    workflows: [CI]\n",
                1,
            ),
            "must not trigger on workflow_run",
        ),
    }


def rc_release_regressions() -> list[str]:
    """Prove the ADR-0176 rc rules of release.yml and release-build.yml are pinned."""
    failures: list[str] = []
    build_path, release_path = WORKFLOWS[2], WORKFLOWS[1]
    build = build_path.read_text(encoding="utf-8")
    release = release_path.read_text(encoding="utf-8")
    build_rel = build_path.relative_to(ROOT).as_posix()
    release_rel = release_path.relative_to(ROOT).as_posix()
    build_cases = _rc_build_cases(build)
    release_cases = _rc_release_cases(release) | _release_reusable_trigger_cases(release)
    for name, (mutated, expected) in build_cases.items():
        failures.extend(
            _all_rejected(name, mutated, build, lambda t: validate_workflow_text(build_rel, t), expected)
        )
    for name, (mutated, expected) in release_cases.items():
        failures.extend(
            _all_rejected(name, mutated, release, lambda t: validate_workflow_text(release_rel, t), expected)
        )
    return failures


def _docs_pin_shape_cases(source: str) -> dict:
    """Shape mutations of the docs job's setup-go and actionlint pins (ADR-0170)."""
    return {
        "floating setup-go tag": (
            re.sub(r"actions/setup-go@[0-9a-f]{40} # v\d+\.\d+\.\d+", "actions/setup-go@v7", source, count=1),
            "docs job must pin actions/setup-go once by full commit digest",
        ),
        "setup-go pin without release comment": (
            re.sub(r"(actions/setup-go@[0-9a-f]{40}) # v\d+\.\d+\.\d+", r"\1", source, count=1),
            "docs job must pin actions/setup-go once by full commit digest",
        ),
        "short setup-go digest": (
            re.sub(r"actions/setup-go@[0-9a-f]{40}", "actions/setup-go@b7ad1da", source, count=1),
            "docs job must pin actions/setup-go once by full commit digest",
        ),
        "second setup-go step": (
            re.sub(
                r"(\n( +)- name: Validate workflow syntax)",
                r"\n\2- uses: actions/setup-go@v7\1",
                source,
                count=1,
            ),
            "docs job must pin actions/setup-go once by full commit digest",
        ),
        "actionlint @latest": (
            re.sub(r"(actionlint/cmd/actionlint)@v\d+\.\d+\.\d+", r"\1@latest", source, count=1),
            "docs job must run actionlint once as",
        ),
        "actionlint branch ref": (
            re.sub(r"(actionlint/cmd/actionlint)@v\d+\.\d+\.\d+", r"\1@main", source, count=1),
            "docs job must run actionlint once as",
        ),
        "actionlint without version": (
            re.sub(r"(actionlint/cmd/actionlint)@v\d+\.\d+\.\d+", r"\1", source, count=1),
            "docs job must run actionlint once as",
        ),
    }


def _docs_pr_render_structural_cases(
    source: str, step_block: str
) -> dict[str, tuple[str, str]]:
    """Structural and condition mutations of the PR render step."""
    return {
        "pr render step removed": (
            source.replace(step_block, ""),
            "docs job needs exactly one step named",
        ),
        "pr render step renamed": (
            source.replace(
                "name: Changelog render owed at most 20 h on pull requests",
                "name: Changelog render check",
            ),
            "docs job needs exactly one step named",
        ),
        "pr render step duplicated": (
            source.replace(step_block, step_block + step_block),
            "docs job needs exactly one step named",
        ),
        "pr render step if flipped": (
            source.replace(
                step_block,
                step_block.replace(
                    "if: github.event_name == 'pull_request'",
                    "if: github.event_name != 'pull_request'",
                ),
            ),
            "must not set if other than",
        ),
        "pr render step if dropped": (
            source.replace(
                step_block,
                step_block.replace(
                    "        if: github.event_name == 'pull_request'\n", ""
                ),
            ),
            "must set",
        ),
        "pr render step continue-on-error": (
            source.replace(
                step_block, step_block + "        continue-on-error: true\n"
            ),
            "must not set continue-on-error",
        ),
    }


def _docs_pr_render_override_cases(
    source: str, step_block: str
) -> dict[str, tuple[str, str]]:
    """Execution override mutations of the PR render step and docs job."""
    return {
        "pr render step shell": (
            source.replace(step_block, step_block + "        shell: echo {0}\n"),
            "must not set shell",
        ),
        "pr render step working-directory": (
            source.replace(
                step_block, step_block + "        working-directory: docs\n"
            ),
            "must not set working-directory",
        ),
        "pr render step env": (
            source.replace(
                step_block,
                step_block + "        env:\n          EXTRA: 1\n",
            ),
            "must not set env",
        ),
        "pr render job continue-on-error": (
            source.replace("  docs:\n", "  docs:\n    continue-on-error: true\n"),
            "docs job must not set continue-on-error",
        ),
        "pr render job if": (
            source.replace("  docs:\n", "  docs:\n    if: false\n"),
            "docs job must not set if",
        ),
        "pr render job defaults": (
            source.replace(
                "  docs:\n",
                "  docs:\n    defaults:\n      run:\n        shell: echo {0}\n",
            ),
            "docs job must not set defaults",
        ),
        "pr render job quoted continue-on-error": (
            source.replace("  docs:\n", '  docs:\n    "continue-on-error": true\n'),
            'docs job must not set "continue-on-error"',
        ),
        "pr render workflow top-level defaults": (
            "defaults:\n  run:\n    shell: echo {0}\n" + source,
            "ci.yml must not set top-level defaults",
        ),
        "pr render workflow top-level env": (
            source.replace("\njobs:\n", "\nenv:\n  GIT_DIR: /dev/null\njobs:\n"),
            "ci.yml must not set top-level env",
        ),
    }


def _docs_pr_render_command_cases(
    source: str, step_block: str
) -> dict[str, tuple[str, str]]:
    """Command-line mutations of the PR render step."""

    def mutate(old: str, new: str) -> str:
        return source.replace(step_block, step_block.replace(old, new))

    cmd = (
        "run: python3 -I scripts/release/check-changelog-staleness.py "
        "--pull-request --max-age-hours 20"
    )
    return {
        "pr render step pull-request flag dropped": (
            mutate(" --pull-request", ""),
            "must run",
        ),
        "pr render step max-age-hours 24": (
            mutate("--max-age-hours 20", "--max-age-hours 24"),
            "must run",
        ),
        "pr render step or-true appended": (
            mutate("--max-age-hours 20", "--max-age-hours 20 || true"),
            "must run",
        ),
        "pr render step command moved to echo": (
            mutate("run: python3 -I", "run: echo python3 -I"),
            "must run",
        ),
        "pr render step command replaced by comment and true": (
            mutate(
                cmd,
                "run: |\n          # python3 -I scripts/release/check-changelog-staleness.py --pull-request --max-age-hours 20\n          true",
            ),
            "must run",
        ),
    }


def _docs_pr_render_wrapper_cases(
    source: str, step_block: str
) -> dict[str, tuple[str, str]]:
    """Block run: mutations that keep the command as a line but stop it running."""
    wrappers = {
        "pr render step exit 0 before command": (["exit 0"], []),
        "pr render step exit 0 after command": ([], ["exit 0"]),
        "pr render step heredoc wrapper": (["cat <<'EOF'"], ["EOF"]),
        "pr render step if false wrapper": (["if false; then"], ["fi"]),
    }
    run_line = f"run: {DOCS_PR_RENDER_COMMAND}"
    cases: dict[str, tuple[str, str]] = {}
    for name, (before, after) in wrappers.items():
        body = "\n          ".join([*before, DOCS_PR_RENDER_COMMAND, *after])
        block = step_block.replace(run_line, "run: |\n          " + body)
        cases[name] = (source.replace(step_block, block), "must run")
    return cases


def _docs_pr_render_repeat_cases(
    source: str, step_block: str
) -> dict[str, tuple[str, str]]:
    """Duplicate key mutations in the step, docs job, jobs map and ci.yml top level."""
    docs = workflow_job_blocks(source)["docs"]
    return {
        "pr render docs job duplicated": (
            source.replace(docs, docs.replace(step_block, "") + docs),
            "sets job docs more than once",
        ),
        "pr render job quoted key": (
            source.replace("  semgrep:\n", '  "docs":\n  semgrep:\n'),
            "must be a plain `  <name>:` key",
        ),
        "pr render step run duplicated": (
            source.replace(step_block, step_block + "        run: true\n"),
            "sets run more than once",
        ),
        "pr render job steps duplicated": (
            source.replace(
                "  semgrep:\n",
                "    steps:\n      - run: true\n  semgrep:\n",
            ),
            "docs job sets steps more than once",
        ),
        "pr render workflow top-level jobs duplicated": (
            source + "\njobs:\n",
            "sets top-level jobs more than once",
        ),
    }


def _docs_pr_render_comment_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations proving column-0 comments do not truncate the jobs map."""
    return {
        "pr render docs job after column-0 comment": (
            source
            + "# planted comment\n  docs:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: true\n",
            "sets job docs more than once",
        ),
        "pr render quoted job key after column-0 comment": (
            source + '# planted comment\n  "docs":\n    runs-on: ubuntu-24.04\n',
            "must be a plain",
        ),
    }


def _docs_pr_render_cases(source: str) -> dict[str, tuple[str, str]]:
    """Planted mutations of the docs job PR changelog render step (ADR-0251)."""
    step_block = (
        "      - name: Changelog render owed at most 20 h on pull requests\n"
        "        if: github.event_name == 'pull_request'\n"
        "        run: python3 -I scripts/release/check-changelog-staleness.py --pull-request --max-age-hours 20\n"
    )
    cases = _docs_pr_render_structural_cases(source, step_block)
    cases.update(_docs_pr_render_override_cases(source, step_block))
    cases.update(_docs_pr_render_command_cases(source, step_block))
    cases.update(_docs_pr_render_wrapper_cases(source, step_block))
    cases.update(_docs_pr_render_repeat_cases(source, step_block))
    cases.update(_docs_pr_render_comment_cases(source))
    return cases


def lavapipe_workflow_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of the #228 lavapipe lane that the validator must reject."""
    lane = workflow_job_blocks(source).get(LAVAPIPE_JOB, "")

    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, LAVAPIPE_JOB, old, new)

    pin = re.search(r"actions/checkout@[0-9a-f]{40}", lane)
    return {
        "missing lavapipe job": (
            source.replace(lane, "", 1) if lane else source,
            f"missing lavapipe job {LAVAPIPE_JOB}",
        ),
        "lavapipe lane without draft stop": (
            mutate(LAVAPIPE_DRAFT_STEP, "- name: Something else"),
            "must start with the draft stop step",
        ),
        "lavapipe step without draft guard": (
            mutate(f"        {LAVAPIPE_DRAFT_GUARD}\n", "", ),
            "must guard every step after the draft stop",
        ),
        "lavapipe unbounded timeout": (
            mutate("timeout-minutes: 45", "timeout-minutes: 90"),
            "must set timeout-minutes of at most",
        ),
        "lavapipe unpinned action": (
            mutate(pin.group(0), "actions/checkout@v7") if pin else source,
            "must pin actions/checkout@v7 by full commit digest",
        ),
    }


def lavapipe_step_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of the lavapipe lane's packages and guard steps."""

    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, LAVAPIPE_JOB, old, new)

    return {
        "lavapipe without lavapipe driver": (
            mutate("mesa-vulkan-drivers", "mesa-drivers-removed"),
            "must install mesa-vulkan-drivers",
        ),
        "lavapipe without validation layers": (
            mutate("vulkan-validationlayers", "layers-removed"),
            "must install vulkan-validationlayers",
        ),
        "lavapipe without validation": (
            mutate('echo "PELORUS_VALIDATE=1"', 'echo "PELORUS_VALIDATE=0"'),
            "must not contain PELORUS_VALIDATE=0",
        ),
        "lavapipe guard red-proof dropped": (
            mutate("vulkan-lavapipe-guard.sh --self-test --disable", "vulkan-lavapipe-guard.sh --self-test"),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-guard.sh --self-test --disable",
        ),
        "lavapipe failure ignored": (
            mutate("vulkan-lavapipe-filters.sh\n", "vulkan-lavapipe-filters.sh || true\n"),
            "must not contain || true",
        ),
        "lavapipe continue-on-error": (
            mutate("    timeout-minutes: 45\n", "    timeout-minutes: 45\n    continue-on-error: true\n"),
            "must not contain continue-on-error",
        ),
        "lavapipe binary not kept": (
            mutate("KEEP_DIR=", "KEEP_DIR_REMOVED="),
            "is missing KEEP_DIR=",
        ),
    }


def soak_setting_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations that shrink a CI soak through a SOAK_ setting (issue #466)."""
    soak_run = "        run: ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak\n"
    expected = f"must not set {SOAK_SETTING} variables"
    return {
        "soak configs narrowed in lavapipe step env": (
            replace_in_job(
                source, LAVAPIPE_JOB, soak_run, soak_run + "        env:\n          SOAK_CONFIGS: denoise_ring\n"
            ),
            expected,
        ),
        "soak frames lowered in workflow env": (
            source.replace("\njobs:\n", "\nenv:\n  SOAK_FRAMES: '301'\njobs:\n", 1),
            expected,
        ),
        "soak frames lowered in arm64 step env": (
            replace_in_job(source, "arm64", soak_run, soak_run + "        env:\n          SOAK_FRAMES: '301'\n"),
            expected,
        ),
    }


def lavapipe_command_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations that drop, echo or comment out an executed lavapipe lane command."""

    def mutate(old: str, new: str) -> str:
        return replace_in_job(source, LAVAPIPE_JOB, old, new)

    return {
        "lavapipe device guard dropped": (
            mutate("ffmpeg-patches/test/vulkan-lavapipe-guard.sh\n", "true\n"),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-guard.sh",
        ),
        "lavapipe ten-filter run dropped": (
            mutate("ffmpeg-patches/test/vulkan-lavapipe-filters.sh\n", "true\n"),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-filters.sh",
        ),
        "lavapipe soak dropped": (
            mutate("ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak\n", "true\n"),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak",
        ),
        "lavapipe soak echoed, not run": (
            mutate(
                "run: ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak\n",
                "run: echo ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak\n",
            ),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-filters.sh --soak",
        ),
        "lavapipe report run commented out": (
            mutate(
                "run: ffmpeg-patches/test/vulkan-lavapipe-report.sh\n",
                "run: |\n          # ffmpeg-patches/test/vulkan-lavapipe-report.sh\n          true\n",
            ),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-report.sh",
        ),
        "lavapipe format matrix dropped": (
            mutate("ffmpeg-patches/test/vulkan-format-matrix.sh\n", "true\n"),
            "is missing ffmpeg-patches/test/vulkan-format-matrix.sh",
        ),
        "lavapipe report guard dropped": (
            mutate("ffmpeg-patches/test/vulkan-lavapipe-report.sh\n", "true\n"),
            "is missing ffmpeg-patches/test/vulkan-lavapipe-report.sh",
        ),
    }



def series_workflow_cases(source: str) -> dict[str, tuple[str, str]]:
    """ADR-0185: mutations of the stack lanes' shared series prerequisites."""
    return {
        "FFmpeg job without cosign": (
            replace_in_job(source, "ffmpeg-stack", "uses: sigstore/cosign-installer@", "uses: other/cosign@"),
            "FFmpeg job is missing uses: sigstore/cosign-installer@",
        ),
        "FFmpeg job without a token for the attestation": (
            replace_in_job(source, "ffmpeg-stack", "GH_TOKEN: ${{ github.token }}", "OTHER: x"),
            "FFmpeg job is missing GH_TOKEN",
        ),
        "FFmpeg job without the series verifier self-test": (
            replace_in_job(source, "ffmpeg-stack", "scripts/fetch-ffmpeg-series.sh --self-test", "true"),
            "FFmpeg job is missing scripts/fetch-ffmpeg-series.sh --self-test",
        ),
        "lavapipe without cosign": (
            replace_in_job(source, LAVAPIPE_JOB, "uses: sigstore/cosign-installer@", "uses: other/cosign@"),
            "lavapipe job is missing uses: sigstore/cosign-installer@",
        ),
        "lavapipe without a token for the attestation": (
            replace_in_job(source, LAVAPIPE_JOB, "GH_TOKEN: ${{ github.token }}", "OTHER: x"),
            "lavapipe job is missing GH_TOKEN",
        ),
    }


def _load_step_cases(source: str) -> dict[str, tuple[str, str]]:
    """Every workflow job loads build-config.env via the composite action, never inline."""
    inline = (
        "run: |\n"
        "          grep -E '^(FFMPEG_REMOTE|FFMPEG_TAG|FFMPEG_COMMIT)=' "
        'build-config.env >> "$GITHUB_ENV"'
    )
    return {
        "inline build-config load in workflow": (
            source.replace(LOAD_CONFIG_ACTION_USES, inline, 1),
            'must not inline build-config.env >> "$GITHUB_ENV"',
        ),
        "build-config step without local action": (
            source.replace(LOAD_CONFIG_ACTION_USES, "run: echo ok", 1),
            f"build-config step is missing {LOAD_CONFIG_ACTION_USES}",
        ),
        "missing build-config load step": (
            source.replace("name: Load build configuration", "name: Other step", 1),
            "must load build-config.env after checkout",
        ),
        "load-build-config on pull_request_target": (
            source.replace("on:\n", "on:\n  pull_request_target:\n", 1),
            "must not trigger on pull_request_target",
        ),
        "load-build-config on workflow_run": (
            source.replace("on:\n", "on:\n  workflow_run:\n", 1),
            "must not trigger on workflow_run",
        ),
        "load-build-config on spaces before colon with workflow_run": (
            source.replace("on:\n", "on :\n  workflow_run:\n", 1),
            "must not trigger on workflow_run",
        ),
        "echo-in-run build-config action": (
            source.replace(
                LOAD_CONFIG_ACTION_USES,
                f"run: echo '{LOAD_CONFIG_ACTION_USES}'",
                1,
            ),
            f"build-config step is missing {LOAD_CONFIG_ACTION_USES}",
        ),
    }


def _load_action_copy_cases(
    source: str, step_with_append: str
) -> dict[str, tuple[str, str]]:
    """Inert or wrapped copies of the export; each trips one action rule."""
    return {
        "echoed copy beside the export in build-config action": (
            source.replace(
                step_with_append,
                f'{step_with_append}\n        echo "{step_with_append}"',
                1,
            ),
            "export inside echo, printf, quotes or comment is refused",
        ),
        "commented copy beside the export in build-config action": (
            source.replace(
                step_with_append, f"{step_with_append}\n        # {step_with_append}", 1
            ),
            "export inside echo, printf, quotes or comment is refused",
        ),
        "export behind another command in build-config action": (
            source.replace(step_with_append, f"true && {step_with_append}", 1),
            "build-config action must execute the export in run: body",
        ),
    }


def _load_action_cases(source: str) -> dict[str, tuple[str, str]]:
    """The composite action selects keys with one grep appended to GITHUB_ENV, no loop."""
    grep = (
        "grep -E '^(FFMPEG_REMOTE|FFMPEG_TAG|FFMPEG_COMMIT|GO_VERSION)=' "
        "build-config.env"
    )
    loop = (
        "while IFS= read -r entry; do printf '%s\\n' \"$entry\"; done"
        " < build-config.env"
        " | grep -E '^(FFMPEG_REMOTE|FFMPEG_TAG|FFMPEG_COMMIT|GO_VERSION)='"
    )
    step_with_append = f'{grep} >> "$GITHUB_ENV"'
    echo_load = (
        "echo build-config.env FFMPEG_REMOTE FFMPEG_TAG FFMPEG_COMMIT "
        "GO_VERSION GITHUB_ENV"
    )
    return {
        **_load_action_copy_cases(source, step_with_append),
        "looping build-config action": (
            source.replace(grep, loop, 1),
            "build-config action must not loop",
        ),
        "build-config action missing key": (
            source.replace("FFMPEG_COMMIT", "OTHER_KEY", 1),
            "build-config action is missing FFMPEG_COMMIT",
        ),
        "build-config action missing GO_VERSION": (
            source.replace("GO_VERSION", "OTHER_KEY", 1),
            "build-config action is missing GO_VERSION",
        ),
        "echo build-config action": (
            source.replace(step_with_append, echo_load, 1),
            "build-config action is missing grep",
        ),
        "echo-only grep in build-config action": (
            source.replace(step_with_append, f'echo "{step_with_append}"', 1),
            "export inside echo, printf, quotes or comment is refused",
        ),
        "build-config action missing append": (
            source.replace(step_with_append, grep, 1),
            'build-config action is missing >> "$GITHUB_ENV"',
        ),
        "build-config action without bash": (
            source.replace("shell: bash", "shell: sh", 1),
            "build-config action is missing shell: bash",
        ),
    }


def _ci_toolchain_cases(source: str) -> dict[str, tuple[str, str]]:
    """Mutations of the ci.yml jobs, runners and toolchain pins."""
    return {
        **windows_workflow_cases(source),
        **windows_msvc_workflow_cases(source),
        **lavapipe_workflow_cases(source),
        **lavapipe_step_cases(source),
        **lavapipe_command_cases(source),
        **soak_setting_cases(source),
        **series_workflow_cases(source),
        "floating runner": (
            source.replace("ubuntu-26.04", "ubuntu-latest", 1),
            "forbidden workflow token ubuntu-latest",
        ),
        "retired LunarG source": (
            source + "\n# https://packages.lunarg.com/retired\n",
            "forbidden workflow token packages.lunarg.com",
        ),
        "missing native glslc": (
            source.replace("glslc", "shader-compiler-removed", 1),
            "must install native package glslc",
        ),
        "missing optional encoder SDK": (
            source.replace("libsvtav1enc-dev", "encoder-sdk-removed", 1),
            "FFmpeg job is missing libsvtav1enc-dev",
        ),
        "stale actionlint Go toolchain": (
            source.replace(
                "go-version: ${{ env.GO_VERSION }}", "go-version: '1.0.x'", 1
            ),
            "docs job must set exactly one go-version",
        ),
        "second Go toolchain in docs job": (
            source.replace(
                "go-version: ${{ env.GO_VERSION }}",
                "go-version: ${{ env.GO_VERSION }}\n          go-version: '1.0.x'",
                1,
            ),
            "docs job must set exactly one go-version",
        ),
        "missing Go env load in docs job": (
            replace_in_job(source, "docs", LOAD_CONFIG_ACTION_USES, "# removed action load"),
            f"docs job must run {LOAD_CONFIG_ACTION_USES} before setup-go",
        ),
        "Go env load only in a comment before setup-go": (
            replace_in_job(
                replace_in_job(source, "docs", LOAD_CONFIG_ACTION_USES, "# removed action load"),
                "docs",
                "    steps:\n",
                f"    steps:\n      # {LOAD_CONFIG_ACTION_USES}\n",
            ),
            f"docs job must run {LOAD_CONFIG_ACTION_USES} before setup-go",
        ),
        "versioned Go step name": (
            source.replace(
                ACTIONLINT_GO_STEP, "- name: Set up Go 1.0 for actionlint", 1
            ),
            f"docs job is missing {ACTIONLINT_GO_STEP}",
        ),
    }


def run_key_scope_regression() -> list[str]:
    """Prove only step-level `run:` keys count: siblings after a block and nested keys do not."""
    planted = (
        "    steps:\n"
        "      - run: |\n          make x\n        env:\n          K: v\n"
        "      - name: nested\n        run: echo done\n        env:\n          run: make y\n"
    )
    got = job_executed_run_commands(planted)
    if got != "make x\necho done":
        return [f"workflow regression: run-key scope read {got!r}"]
    return []


def job_blocks_reader_regression() -> list[str]:
    """Prove workflow_job_blocks scans past comments and stops at jobs section end."""
    failures: list[str] = []
    positive = "jobs:\n  a:\n    runs-on: x\n# c\n  b:\n    runs-on: y\nenv:\n  Z: 1\n"
    expected_positive = {
        "a": "  a:\n    runs-on: x\n# c\n",
        "b": "  b:\n    runs-on: y\n",
    }
    got_positive = workflow_job_blocks(positive)
    if got_positive != expected_positive:
        failures.append(
            f"workflow regression: job blocks reader positive got {got_positive!r}"
        )
    if workflow_job_blocks("env:\n  Z: 1\n") != {}:
        failures.append("workflow regression: job blocks reader negative got non-empty")
    if workflow_job_blocks("jobs:\n") != {}:
        failures.append(
            "workflow regression: job blocks reader boundary empty got non-empty"
        )
    if workflow_job_blocks("jobs:\n  a:\n") != {"a": "  a:\n"}:
        failures.append(
            "workflow regression: job blocks reader boundary bodyless got unexpected"
        )
    return failures


def sei_fit_qualifying_jobs(source: str) -> list[str]:
    """Return CI job names whose check-test-skips invocation carries pelorus:sei-fit requires."""
    jobs = workflow_job_blocks(source)
    qualifying: list[str] = []
    for name, block in jobs.items():
        invocations = check_test_skips_requires(job_executed_run_commands(block))
        if any("pelorus:sei-fit" in inv for inv in invocations):
            qualifying.append(name)
    return qualifying


def _check_test_skips_command_regression() -> list[str]:
    """Unit-check _is_check_test_skips_command token shapes."""
    failures: list[str] = []
    cases: tuple[tuple[list[str], bool], ...] = (
        (["python3", "-I", "scripts/check-test-skips.py", "testlog.json"], True),
        (["scripts/check-test-skips.py", "--require", "pelorus:sei-fit"], True),
        (["FOO=1", "BAR=baz", "python3.12", "-I", "-u", "scripts/check-test-skips.py"], True),
        (["echo", "scripts/check-test-skips.py", "--require", "pelorus:sei-fit"], False),
        (["cat", "scripts/check-test-skips.py", "--require", "pelorus:sei-fit"], False),
        (["python", "-I", "scripts/check-test-skips.py.bak", "testlog.json"], False),
        (["python", "-m", "scripts/check-test-skips.py"], False),
    )
    for tokens, expected in cases:
        if _is_check_test_skips_command(tokens) != expected:
            failures.append(
                f"workflow regression: _is_check_test_skips_command({tokens!r}) != {expected}"
            )
    return failures


def _sei_fit_must_run_regression(source: str, relative: str) -> list[str]:
    """Prove disguised or dropped check-test-skips invocations fail per SEI_FIT_CI_JOBS."""
    failures = _check_test_skips_command_regression()
    must_run = "must run check-test-skips.py with --require pelorus:sei-fit"
    bak = source.replace("check-test-skips.py", "check-test-skips.py.bak")
    echo_pref = re.sub(
        r"(python3?\s+-I\s+scripts/check-test-skips\.py)", r"echo \1", source
    )
    for label, mutated in (("bak script", bak), ("echo prefix", echo_pref)):
        if mutated == source:
            failures.append(f"workflow regression: {label} mutation changed nothing")
            continue
        errors = validate_workflow_text(relative, mutated)
        for name in SEI_FIT_CI_JOBS:
            if not any(f"job {name} {must_run}" in e for e in errors):
                failures.append(f"workflow regression: job {name} accepted {label}")
    msvc_block = workflow_job_blocks(source).get(WINDOWS_MSVC_JOB, "")
    msvc_stripped = re.sub(
        r"\s*--require\s+pelorus:sei-fit(?:-planted-[A-Za-z0-9_-]+)?", "", msvc_block
    )
    msvc_mut = source.replace(msvc_block, msvc_stripped, 1) if msvc_block else source
    if msvc_mut == source:
        failures.append("workflow regression: windows-msvc sei-fit strip changed nothing")
    else:
        errors = validate_workflow_text(relative, msvc_mut)
        if not any(f"job {WINDOWS_MSVC_JOB} {must_run}" in e for e in errors):
            failures.append(
                f"workflow regression: job {WINDOWS_MSVC_JOB} accepted stripped sei-fit requires"
            )
    return failures


def _sei_fit_base_require_regression(source: str, relative: str) -> list[str]:
    """Prove dropping base --require pelorus:sei-fit while keeping planted requires fails."""
    failures: list[str] = []
    mutated = re.sub(r"--require pelorus:sei-fit(?=\s)", "", source)
    if mutated == source:
        return ["workflow regression: base sei-fit require strip changed nothing"]
    errors = validate_workflow_text(relative, mutated)
    for name in SEI_FIT_CI_JOBS:
        expected = f"job {name} is missing --require pelorus:sei-fit"
        if not any(e.endswith(expected) for e in errors):
            failures.append(
                f"workflow regression: job {name} missing base sei-fit was accepted"
            )
    return failures


def sei_fit_planted_rule_regression(source: str, relative: str) -> list[str]:
    """Prove a new rule in meson.build without a ci.yml require is refused."""
    failures: list[str] = []
    qualifying = sei_fit_qualifying_jobs(source)
    want_jobs = set(SEI_FIT_CI_JOBS)
    got_jobs = set(qualifying)
    if got_jobs != want_jobs:
        diff = sorted(got_jobs ^ want_jobs)
        failures.append(
            f"workflow regression: sei_fit_qualifying_jobs {sorted(got_jobs)} != {sorted(want_jobs)} (diff: {diff})"
        )
    meson, meson_errors = read_tracked_text(ROOT / "meson.build")
    if meson_errors:
        return meson_errors
    mutated_meson = re.sub(
        r"(foreach\s+rule\s*:\s*\[[^\]]+)\]",
        r"\1, 'extra_check_rule']",
        meson,
        count=1,
    )
    if mutated_meson == meson:
        return ["workflow regression: new meson rule mutation changed nothing"]
    errors = validate_workflow_text(relative, source, meson_text=mutated_meson)
    expected = "pelorus:sei-fit-planted-extra_check_rule"
    for name in SEI_FIT_CI_JOBS:
        if not any(f"job {name} is missing --require {expected}" in error for error in errors):
            failures.append(
                f"workflow regression: job {name} missing {expected} was accepted"
            )
    return (
        failures
        + sei_fit_require_form_regression(source, relative, qualifying)
        + _sei_fit_must_run_regression(source, relative)
        + _sei_fit_base_require_regression(source, relative)
    )


def sei_fit_require_form_regression(
    source: str, relative: str, qualifying: list[str] | None = None
) -> list[str]:
    """Prove a prefix or a separate-command require is refused and `--require=` accepted."""
    failures: list[str] = []
    if qualifying is None:
        qualifying = sei_fit_qualifying_jobs(source)
    if len(qualifying) < 1:
        failures.append(
            f"workflow regression: expected >= 1 qualifying sei-fit jobs, found {len(qualifying)}"
        )

    target = "pelorus:sei-fit-planted-wrap"
    mut_wrap = source.replace(f"--require {target}", f"--require {target}per")
    mut_echo = re.sub(
        r"(\s+build(?:-san)?/meson-logs/testlog\.json)",
        rf"\1\n          echo --require {target}",
        source.replace(f" --require {target}", ""),
    )
    mut_eq = source.replace(f"--require {target}", f"--require={target}")

    for mutated, kind in [(mut_wrap, "prefix wrapper"), (mut_echo, "echo require")]:
        if mutated == source:
            failures.append(f"workflow regression: {kind} mutation changed nothing")
            continue
        errors = validate_workflow_text(relative, mutated)
        for name in qualifying:
            if not any(f"job {name} is missing --require {target}" in e for e in errors):
                failures.append(f"workflow regression: job {name} accepted {kind}")

    if mut_eq == source:
        failures.append("workflow regression: equals mutation changed nothing")
    else:
        eq_errors = validate_workflow_text(relative, mut_eq)
        for name in qualifying:
            if any(f"job {name} is missing --require {target}" in e for e in eq_errors):
                failures.append(f"workflow regression: job {name} rejected --require= form")

    return failures


def workflow_validator_regressions() -> list[str]:
    """Prove runner and native-toolchain regressions are rejected."""
    failures: list[str] = []
    ci_path = WORKFLOWS[0]
    source = ci_path.read_text(encoding="utf-8")
    cases = _ci_toolchain_cases(source)
    cases |= (
        _docs_pin_shape_cases(source)
        | _load_step_cases(source)
        | _docs_pr_render_cases(source)
    )
    relative = ci_path.relative_to(ROOT).as_posix()
    failures.extend(windows_pin_bump_regression(source, relative))
    failures.extend(sei_fit_planted_rule_regression(source, relative))
    for name, (mutated, expected) in cases.items():
        if mutated == source:
            failures.append(f"workflow regression: {name} mutation changed nothing")
            continue
        errors = validate_workflow_text(relative, mutated)
        if not any(expected in error for error in errors):
            failures.append(f"workflow regression: {name} was accepted")

    failures.extend(run_key_scope_regression())
    failures.extend(job_blocks_reader_regression())
    msvc_errors = [
        err
        for err in validate_workflow_text(relative, source)
        if "MSVC Windows job" in err
    ]
    if msvc_errors:
        failures.append(
            f"workflow regression: unchanged workflow yields MSVC errors: {msvc_errors}"
        )

    failures.extend(release_gate_regressions(source, relative))
    action_rel = LOAD_CONFIG_ACTION.relative_to(ROOT).as_posix()
    action_src = LOAD_CONFIG_ACTION.read_text(encoding="utf-8")
    if validate_load_config_action_text(action_rel, action_src):
        failures.append(f"workflow regression: current {action_rel} is rejected")
    for name, (mutated, expected) in _load_action_cases(action_src).items():
        if mutated == action_src:
            failures.append(f"workflow regression: {name} mutation changed nothing")
        elif not any(
            expected in e for e in validate_load_config_action_text(action_rel, mutated)
        ):
            failures.append(f"workflow regression: {name} was accepted")
    failures.extend(render_pr_workflow_regressions())
    return failures


def _render_pr_source_regressions(rel: str, source: str) -> list[str]:
    """Prove source is accepted and its R1-R24, R6b and R9b mutations are refused."""
    failures: list[str] = []
    if validate_render_pr_workflow_text(rel, source):
        failures.append(f"workflow regression: current {rel} is rejected")
    for name, (mutated, expected) in _render_pr_workflow_cases(source).items():
        if mutated == source:
            failures.append(f"workflow regression: {name} mutation changed nothing")
        elif not any(
            expected in e for e in validate_render_pr_workflow_text(rel, mutated)
        ):
            failures.append(f"workflow regression: {name} was accepted")
    return failures


def render_pr_workflow_regressions() -> list[str]:
    """Prove the ADR-0252 render workflow guard refuses R1-R24, R6b and R9b and accepts the
    workflow, on today's pins and again with every pin bumped (R25)."""
    render_pr_rel = RENDER_PR_WORKFLOW.relative_to(ROOT).as_posix()
    return _run_with_bumped_pins(
        RENDER_PR_WORKFLOW.read_text(encoding="utf-8"),
        lambda text: _render_pr_source_regressions(render_pr_rel, text),
    )


def _go_pin_workflow_order_regressions(source: str, rel: str) -> list[str]:
    """Prove setup-go step placed before load step is rejected."""
    failures: list[str] = []
    load_step = (
        f"      - name: Load build configuration\n        {LOAD_CONFIG_ACTION_USES}\n"
    )
    setup_step = _step_block(source, "name: Set up Go\n")
    reordered = _move_block_after(source, load_step, setup_step)
    if reordered == source:
        failures.append("go-pin regression: swapping load and setup-go did not mutate standards-gate.yml")
    else:
        errs = validate_workflow_go_pins(rel, reordered)
        if not any("must load GO_VERSION before setup-go" in e for e in errs):
            failures.append("go-pin regression: setup-go step placed before load step was accepted")
    return failures


def _go_pin_skipped_load_regressions(source: str, rel: str) -> list[str]:
    """Prove a load step skippable while setup-go runs is refused, a shared condition passes."""
    failures: list[str] = []
    load_head = "      - name: Load build configuration\n"
    setup_head = "      - name: Set up Go\n"
    skipped = source.replace(load_head, load_head + "        if: false\n", 1)
    if skipped == source:
        failures.append("go-pin regression: planting if: false on the load step did not mutate standards-gate.yml")
    elif not any("can skip it while setup-go runs" in e for e in validate_workflow_go_pins(rel, skipped)):
        failures.append("go-pin regression: a load step with if: false before setup-go was accepted")
    shared = source.replace(load_head, load_head + "        if: always()\n", 1).replace(
        setup_head, setup_head + "        if: always()\n", 1
    )
    if validate_workflow_go_pins(rel, shared):
        failures.append("go-pin regression: load and setup-go steps with the same condition were rejected")
    return failures


def _go_pin_workflow_yaml_regressions() -> list[str]:
    """Prove workflow discovery scans .yaml files alongside .yml files."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        (tmp_dir / "workflow-a.yml").write_text("name: A\n", encoding="utf-8")
        (tmp_dir / "workflow-b.yaml").write_text("name: B\n", encoding="utf-8")
        (tmp_dir / "other.txt").write_text("other\n", encoding="utf-8")
        found = [p.name for p in workflow_paths(tmp_dir)]
        if found != ["workflow-a.yml", "workflow-b.yaml"]:
            failures.append(
                f"go-pin regression: workflow_paths did not pick *.yaml and *.yml: {found}"
            )
    return failures


def _go_pin_script_discovery_regressions() -> list[str]:
    """Prove the repository scan finds literal pins in .py, .sh and .bash scripts."""
    failures: list[str] = []
    planted = {
        "pin.py": 'GO_VERSION = "1.24"\n',
        "pin.sh": "GO_VERSION=1.24\n",
        "pin.bash": "export GO_VERSION=1.24\n",
    }
    with tempfile.TemporaryDirectory() as tmp_str:
        scripts_dir = Path(tmp_str) / "scripts"
        (scripts_dir / "nested").mkdir(parents=True)
        for name, text in planted.items():
            (scripts_dir / "nested" / name).write_text(text, encoding="utf-8")
        for name in ("bad.py", "bad.sh"):
            (scripts_dir / "nested" / name).write_bytes(b"GO_VERSION=\xff\xfe\n")
        errs = validate_script_pin_literals(scripts_dir)
    for name in planted:
        if not any(f"scripts/nested/{name}:" in e for e in errs):
            failures.append(f"go-pin regression: repository scan missed a literal pin in {name}")
    for name in ("bad.py", "bad.sh"):
        if not any(f"scripts/nested/{name}: could not read" in e for e in errs):
            failures.append(f"go-pin regression: unreadable {name} was not reported")
    return failures


def _go_pin_unreadable_workflow_regressions() -> list[str]:
    """Prove an undecodable workflow is reported by path and the scan continues."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        workflow_dir = Path(tmp_str)
        (workflow_dir / "a-bad.yml").write_bytes(b"name: \xff\xfe\n")
        (workflow_dir / "b-good.yml").write_text(
            "jobs:\n  go:\n    steps:\n      - uses: actions/setup-go@v5\n"
            "        with:\n          go-version: '1.24'\n",
            encoding="utf-8",
        )
        errs = validate_all_workflow_go_pins(workflow_dir)
    if not any(e.startswith("a-bad.yml: could not read") for e in errs):
        failures.append("go-pin regression: undecodable workflow was not reported by path")
    if not any(e.startswith("b-good.yml:") for e in errs):
        failures.append("go-pin regression: scan stopped after an unreadable workflow")
    return failures


def _go_pin_script_literal_regressions() -> list[str]:
    """Prove literal Go version pins in scripts are rejected while non-literals are permitted."""
    failures: list[str] = []
    # Exported shell pin -> error
    errs = validate_script_content_go_pins("scripts/test.sh", "export GO_VERSION=1.24\n", ".sh")
    if not any("literal GO_VERSION assignment" in e for e in errs):
        failures.append("go-pin regression: exported shell pin was accepted")

    # Quoted shell pin -> error
    errs = validate_script_content_go_pins("scripts/test.sh", 'GO_VERSION="1.24"\n', ".sh")
    if not any("literal GO_VERSION assignment" in e for e in errs):
        failures.append("go-pin regression: double-quoted shell pin was accepted")
    errs = validate_script_content_go_pins("scripts/test.sh", "GO_VERSION='1.24'\n", ".sh")
    if not any("literal GO_VERSION assignment" in e for e in errs):
        failures.append("go-pin regression: single-quoted shell pin was accepted")

    # Tab-indented pin -> error
    errs = validate_script_content_go_pins("scripts/test.sh", "\tGO_VERSION=1.24\n", ".sh")
    if not any("literal GO_VERSION assignment" in e for e in errs):
        failures.append("go-pin regression: tab-indented shell pin was accepted")
    errs = validate_script_content_go_pins("scripts/test.py", '\tGO_VERSION = "1.24"\n', ".py")
    if not any("literal GO_VERSION pin" in e for e in errs):
        failures.append("go-pin regression: tab-indented python pin was accepted")

    # Non-literal GO_VERSION="${GO_VERSION}" -> allowed
    errs = validate_script_content_go_pins("scripts/test.sh", 'GO_VERSION="${GO_VERSION}"\n', ".sh")
    if errs:
        failures.append(f"go-pin regression: non-literal shell assignment was rejected: {errs}")
    errs = validate_script_content_go_pins("scripts/test.sh", 'export GO_VERSION="${GO_VERSION}"\n', ".sh")
    if errs:
        failures.append(f"go-pin regression: non-literal export shell assignment was rejected: {errs}")

    return failures


def _go_pin_action_regressions(rel: str, source: str) -> list[str]:
    """Prove setup-go needs a real load-build-config uses: step before it."""
    failures: list[str] = []
    missing_action = source.replace(LOAD_CONFIG_ACTION_USES, "run: echo no-action", 1)
    if missing_action == source:
        failures.append(
            "go-pin regression: removing load-build-config action did not mutate standards-gate.yml"
        )
    elif not any(
        f"must run {LOAD_CONFIG_ACTION_USES!r} before setup-go" in e
        for e in validate_workflow_go_pins(rel, missing_action)
    ):
        failures.append(
            "go-pin regression: setup-go without load-build-config action was accepted"
        )

    echoed_action = source.replace(
        LOAD_CONFIG_ACTION_USES, f"run: echo '{LOAD_CONFIG_ACTION_USES}'", 1
    )
    if echoed_action == source:
        failures.append(
            "go-pin regression: echoing the load-build-config action did not mutate "
            "standards-gate.yml"
        )
    elif not any(
        f"must run {LOAD_CONFIG_ACTION_USES!r} before setup-go" in e
        for e in validate_workflow_go_pins(rel, echoed_action)
    ):
        failures.append(
            "go-pin regression: a run step that only echoes the load-build-config "
            "uses: line was accepted"
        )

    failures.extend(_go_pin_step_boundary_regressions(rel, source))
    return failures


def _step_text_boundary_regressions() -> list[str]:
    """Prove _step_text ends a step at the next item, whatever its first key."""
    failures: list[str] = []
    load = (
        "      - name: Load build configuration\n"
        f"        {LOAD_CONFIG_ACTION_USES}\n"
    )
    for head in ("- id: next", "- run: echo build-config.env"):
        block = load + f"      {head}\n        shell: bash\n"
        step = _step_text(block, block.find("name: Load build configuration"))
        if head in step:
            failures.append(f"step-text regression: {head!r} merged into the load step")
    keyed = "      - id: load\n        name: Load build configuration\n"
    block = keyed + "      - run: echo x\n"
    if "run:" in _step_text(block, block.find("name: Load")):
        failures.append("step-text regression: step after an id-first load step merged")
    return failures


def _go_pin_step_boundary_regressions(rel: str, source: str) -> list[str]:
    """Prove steps whose first key is id: or run: are split correctly."""
    failures: list[str] = _step_text_boundary_regressions()
    orig_setup = (
        "      - name: Set up Go\n"
        "        uses: actions/setup-go@"
    )
    id_first_setup = (
        "      - id: go\n"
        "        uses: actions/setup-go@"
    )
    id_first_source = source.replace(orig_setup, id_first_setup, 1)
    if id_first_source == source:
        failures.append(
            "go-pin regression: rewriting setup-go with id first did not mutate standards-gate.yml"
        )
    else:
        if validate_workflow_go_pins(rel, id_first_source):
            failures.append(
                "go-pin regression: canonical source with id-first setup-go was rejected"
            )
        id_first_missing = id_first_source.replace(
            LOAD_CONFIG_ACTION_USES, "run: echo no-action", 1
        )
        if id_first_missing == id_first_source:
            failures.append(
                "go-pin regression: removing load-build-config action from id-first source "
                "did not mutate standards-gate.yml"
            )
        elif not any(
            f"must run {LOAD_CONFIG_ACTION_USES!r} before setup-go" in e
            for e in validate_workflow_go_pins(rel, id_first_missing)
        ):
            failures.append(
                "go-pin regression: id-first setup-go without load-build-config action was accepted"
            )

    run_step = "      - run: echo x\n        if: github.event_name == 'push'\n"
    load_step = (
        "      - name: Load build configuration\n"
        f"        {LOAD_CONFIG_ACTION_USES}\n"
    )
    run_after_load = source.replace(load_step, load_step + run_step, 1)
    if run_after_load == source:
        failures.append(
            "go-pin regression: inserting run step after load did not mutate standards-gate.yml"
        )
    elif any(
        "can skip it while setup-go runs" in e
        for e in validate_workflow_go_pins(rel, run_after_load)
    ):
        failures.append(
            "go-pin regression: run step condition was incorrectly attributed to load step"
        )

    return failures


def _go_pin_source_regressions(rel: str, source: str) -> list[str]:
    """Run all standards-gate.yml source regressions on one workflow text."""
    failures: list[str] = []
    if validate_workflow_go_pins(rel, source):
        failures.append("go-pin regression: canonical env form was rejected")
    failures.extend(_go_pin_action_regressions(rel, source))
    failures.extend(_go_pin_workflow_order_regressions(source, rel))
    failures.extend(_go_pin_skipped_load_regressions(source, rel))
    return failures


def go_pin_regressions() -> list[str]:
    """Prove literal Go version pins are rejected across workflows and build-config."""
    failures: list[str] = []
    standards_gate = ROOT / ".github" / "workflows" / "standards-gate.yml"
    source = standards_gate.read_text(encoding="utf-8")
    rel = ".github/workflows/standards-gate.yml"

    planted = source.replace(
        "go-version: ${{ env.GO_VERSION }}", "go-version: '1.0.0'", 1
    )
    if planted == source:
        failures.append("go-pin regression: planting literal go-version did not mutate standards-gate.yml")
    else:
        errs = validate_workflow_go_pins(rel, planted)
        if not any("literal go-version" in e for e in errs):
            failures.append(
                "go-pin regression: planted literal go-version: '1.0.0' was accepted"
            )

    config_text = CONFIG.read_text(encoding="utf-8")
    missing_go = "\n".join(
        line for line in config_text.splitlines()
        if not line.startswith("GO_VERSION=") and "datasource=golang-version" not in line
    ) + "\n"
    if not any("GO_VERSION" in err for err in validate_config(missing_go)):
        failures.append("go-pin regression: missing GO_VERSION in build-config.env was accepted")

    failures.extend(
        _run_with_bumped_pins(
            source,
            lambda text: _go_pin_source_regressions(rel, text),
        )
    )
    failures.extend(_go_pin_workflow_yaml_regressions())
    failures.extend(_go_pin_script_literal_regressions())
    failures.extend(_go_pin_script_discovery_regressions())
    failures.extend(_go_pin_unreadable_workflow_regressions())
    return failures


class RenovatePatternError(ValueError):
    """A managerFilePatterns entry this checker cannot evaluate like Renovate."""


def renovate_glob_segment_regex(segment: str, glob: str) -> str:
    """Translate one path segment of a Renovate glob (see below)."""
    out: list[str] = []
    braces: list[bool] = []  # per open `{`: seen a top-level `,` yet
    index = 0
    while index < len(segment):
        char = segment[index]
        pair = segment[index : index + 2]
        if char in "[]\\" or (char in "@!+*?" and pair[1:] == "("):
            raise RenovatePatternError(
                f"managerFilePatterns {glob!r}: glob syntax {pair!r} is not "
                "evaluated by this checker; use a /regex/ entry"
            )
        if char == "*":
            while segment[index + 1 : index + 2] == "*":
                index += 1
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "{":
            braces.append(False)
            out.append("(?:")
        elif char == "," and braces:
            braces[-1] = True
            out.append("|")
        elif char == "}" and braces:
            if not braces.pop():
                raise RenovatePatternError(
                    f"managerFilePatterns {glob!r}: only {{a,b}} brace "
                    "alternation is evaluated by this checker"
                )
            out.append(")")
        else:
            out.append(re.escape(char))
        index += 1
    if braces:
        raise RenovatePatternError(
            f"managerFilePatterns {glob!r}: brace group spans a `/` or is unclosed"
        )
    return "".join(out)


def renovate_glob_regex(glob: str) -> str:
    """Translate the minimatch subset this checker models into a regex.

    Renovate matches non-regex managerFilePatterns with minimatch
    (`dot: true, nocase: true`): `*` and `?` stay inside one path segment, a
    whole `**` segment spans any number of segments, and `{a,b}` alternates.
    Anything else (classes, extglobs, escapes, ranges) raises instead of
    being approximated.
    """
    segments = glob.split("/")
    parts: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]*/)*")
            continue
        if segment in (".", ".."):
            raise RenovatePatternError(
                f"managerFilePatterns {glob!r}: relative segments are not "
                "evaluated by this checker"
            )
        parts.append(renovate_glob_segment_regex(segment, glob) + ("" if last else "/"))
    return "".join(parts)


def renovate_file_pattern_matches(pattern: object, relative: str) -> bool:
    """Apply one managerFilePatterns entry like Renovate's matchRegexOrGlob.

    Mirrors lib/util/string-match.ts: `*` matches every file; `/re/` and
    `/re/i`, optionally `!`-negated, are regexes; anything else is a minimatch
    glob (`dot`, `nocase`, leading `!` negates, leading `#` never matches).
    Raises RenovatePatternError rather than guess at an entry it cannot model.
    """
    if not isinstance(pattern, str):
        return False
    if pattern == "*":
        return True
    if re.match(r"!?/", pattern) and re.search(r"/i?$", pattern):
        body = re.sub(r"/i?$", "", re.sub(r"^!?/", "", pattern, count=1), count=1)
        flags = re.IGNORECASE if pattern.endswith("i") else 0
        try:
            compiled = re.compile(python_regex(body), flags)
        except re.error as exc:
            raise RenovatePatternError(
                f"managerFilePatterns {pattern!r}: regex not evaluable here: {exc}"
            ) from exc
        return (compiled.search(relative) is not None) != pattern.startswith("!")
    if pattern.startswith("#"):
        return False
    glob = pattern.lstrip("!")
    negated = (len(pattern) - len(glob)) % 2 == 1
    matched = re.fullmatch(renovate_glob_regex(glob), relative, re.IGNORECASE)
    return (matched is not None) != negated


def renovate_pattern_regressions() -> list[str]:
    """Pin renovate_file_pattern_matches to Renovate's matching semantics."""
    failures: list[str] = []
    cases = {
        "/^scripts/check-build-config\\.py$/": True,
        "/CHECK-BUILD-CONFIG\\.PY$/i": True,
        "/CHECK-BUILD-CONFIG\\.PY$/": False,
        "!/^renovate\\.json$/": True,
        "!/check-build-config/": False,
        "/(?<name>check)-build/": True,
        "*": True,
        "scripts/*.py": True,
        "*.py": False,
        "**/*.py": True,
        "scripts/**": True,
        "**/scripts/**/check-build-config.py": True,
        "SCRIPTS/{check-build-config,other}.PY": True,
        "scripts/{other,x}.py": False,
        "scripts/check-build-config.p?": True,
        "!scripts/**": False,
        "!!scripts/*.py": True,
        "#scripts/*.py": False,
    }
    for pattern, expected in cases.items():
        try:
            actual = renovate_file_pattern_matches(pattern, CHECKER_RELATIVE)
        except RenovatePatternError as exc:
            failures.append(f"renovate pattern regression: {pattern!r} raised {exc}")
            continue
        if actual != expected:
            failures.append(
                f"renovate pattern regression: {pattern!r} gave {actual}, "
                f"Renovate gives {expected}"
            )
    for pattern in (
        "/(?<name/",
        "scripts/[a-c]*.py",
        "scripts/@(check)*.py",
        "scripts/{1..3}.py",
        "scripts\\/check-build-config.py",
        "{scripts/x,y}.py",
        "./scripts/*.py",
    ):
        try:
            renovate_file_pattern_matches(pattern, CHECKER_RELATIVE)
        except RenovatePatternError:
            continue
        failures.append(
            f"renovate pattern regression: unmodelled {pattern!r} was evaluated"
        )
    return failures


def python_regex(renovate_regex: str) -> str:
    """Translate JS/RE2 named groups `(?<name>` to Python's `(?P<name>`."""
    return re.sub(r"\(\?<(?=[A-Za-z_])", "(?P<", renovate_regex)


def _config_manager_matches(manager: dict, pin: str) -> bool:
    """Identify a regex manager by its target file and assignment key."""
    patterns = manager.get("managerFilePatterns")
    strings = manager.get("matchStrings")
    return (
        manager.get("customType") == "regex"
        and isinstance(patterns, list)
        and any(renovate_file_pattern_matches(p, CONFIG_RELATIVE) for p in patterns)
        and isinstance(strings, list)
        and any(isinstance(s, str) and pin in s for s in strings)
    )


def _single_regex_manager(managers: list, pin: str) -> tuple[dict | None, list[str]]:
    """Find the unique build-config.env regex manager for a pin."""
    try:
        covering = [
            m
            for m in managers
            if isinstance(m, dict) and _config_manager_matches(m, pin)
        ]
    except RenovatePatternError as exc:
        return None, [f"renovate.json: {exc}"]
    if len(covering) != 1:
        return None, [
            f"renovate.json: expected exactly one regex customManager for "
            f"{CONFIG_RELATIVE} ({pin}) (found {len(covering)})"
        ]
    return covering[0], []


def _validate_pin_captures(
    manager: dict, source: str, name: str, pins: dict[str, str]
) -> list[str]:
    """Require one match that captures each named pin at its configured value."""
    prefix = f"renovate.json: {CONFIG_RELATIVE} {name}"
    strings = manager["matchStrings"]
    if len(strings) != 1:
        return [f"{prefix} manager needs one matchString"]
    try:
        matches = list(re.finditer(python_regex(strings[0]), source))
    except re.error as exc:
        return [f"{prefix} matchString: {exc}"]
    values, _ = parse_assignments(source)
    captured = matches[0].groupdict() if len(matches) == 1 else {}
    return [
        f"{prefix} matchString must capture exactly {key}={values.get(key, '')} "
        f"as {group} (found {len(matches)} matches)"
        for group, key in pins.items()
        if key not in values or captured.get(group) != values[key]
    ]


def _validate_go_manager_text(managers: list, config_source: str) -> list[str]:
    """Require one regex manager that bumps GO_VERSION in build-config.env."""
    manager, errors = _single_regex_manager(managers, "GO_VERSION")
    if manager is None:
        return errors
    errors.extend(
        f"renovate.json: {CONFIG_RELATIVE} Go manager needs {key} {value!r}"
        for key, value in GO_RENOVATE_TEMPLATES.items()
        if manager.get(key) != value
    )
    return errors + _validate_pin_captures(
        manager, config_source, "Go", {"currentValue": "GO_VERSION"}
    )


def _validate_ffmpeg_manager(managers: list, config_source: str) -> list[str]:
    """Check extraction of the FFmpeg tag and digest and versioning of that tag."""
    manager, errors = _single_regex_manager(managers, "FFMPEG_TAG")
    if manager is None:
        return errors
    errors = _validate_pin_captures(
        manager,
        config_source,
        "FFmpeg",
        {"currentValue": "FFMPEG_TAG", "currentDigest": "FFMPEG_COMMIT"},
    )
    template = manager.get("versioningTemplate")
    prefix = "renovate.json: FFmpeg versioningTemplate"
    if not isinstance(template, str) or not template.startswith("regex:"):
        return errors + [f"{prefix} must use regex versioning"]
    values, _ = parse_assignments(config_source)
    tag = values.get("FFMPEG_TAG", "")
    try:
        if not re.search(python_regex(template.removeprefix("regex:")), tag):
            errors.append(f"{prefix} must accept {tag}")
    except re.error as exc:
        errors.append(f"{prefix}: {exc}")
    return errors


_NON_ACTIONLINT_DATASOURCES = frozenset({"git-refs"})

def _validate_actionlint_manager(managers: object, ci_source: str) -> list[str]:
    """Require one ci.yml regex manager that bumps the actionlint tag (ADR-0170)."""
    prefix = f"renovate.json: {CI_RELATIVE} manager"
    try:
        covering = [
            m
            for m in (managers if isinstance(managers, list) else [])
            if isinstance(m, dict)
            and m.get("customType") == "regex"
            and isinstance(m.get("managerFilePatterns"), list)
            and any(
                renovate_file_pattern_matches(pat, CI_RELATIVE)
                for pat in m["managerFilePatterns"]
            )
            and m.get("datasourceTemplate") not in _NON_ACTIONLINT_DATASOURCES
        ]
    except RenovatePatternError as exc:
        return [f"renovate.json: {exc}"]
    errors: list[str] = []
    if len(covering) != 1:
        return [
            f"renovate.json: expected exactly one regex customManager "
            f"for {CI_RELATIVE} (found {len(covering)})"
        ]
    manager = covering[0]
    for pattern in manager.get("managerFilePatterns", []):
        if not renovate_file_pattern_matches(pattern, CI_RELATIVE):
            errors.append(f"{prefix}: pattern {pattern!r} must target {CI_RELATIVE} only")
    errors += [
        f"{prefix} needs {key} {value!r}"
        for key, value in ACTIONLINT_RENOVATE_TEMPLATES.items()
        if manager.get(key) != value
    ]
    pinned = ACTIONLINT_RUN.search(ci_source)
    match_strings = manager.get("matchStrings")
    if pinned is None:
        return errors + [f"{prefix}: ci.yml has no exact-tag actionlint run line"]
    if not isinstance(match_strings, list) or len(match_strings) != 1:
        return errors + [f"{prefix} needs one matchString"]
    try:
        matches = list(re.finditer(python_regex(str(match_strings[0])), ci_source))
    except re.error as exc:
        return errors + [f"{prefix} matchString: {exc}"]
    if len(matches) != 1 or matches[0].groupdict().get("currentValue") != pinned["tag"]:
        errors.append(
            f"{prefix} matchString must capture exactly the actionlint tag "
            f"{pinned['tag']} as currentValue (found {len(matches)} matches)"
        )
    return errors


def validate_renovate_text(text: str, config_source: str, ci_source: str) -> list[str]:
    """Validate the build pin managers and the ci.yml actionlint manager."""
    try:
        config = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"renovate.json: invalid JSON: {exc}"]
    managers = config.get("customManagers") if isinstance(config, dict) else None
    if not isinstance(managers, list):
        return ["renovate.json: customManagers must be a list"]
    return (
        _validate_go_manager_text(managers, config_source)
        + _validate_ffmpeg_manager(managers, config_source)
        + _validate_actionlint_manager(managers, ci_source)
    )


def documented_python_floor(doc_text: str) -> tuple[str | None, list[str]]:
    """Read the single declared minimum without copying its version here."""
    matches = re.findall(PYTHON_FLOOR_PATTERN, doc_text)
    if len(matches) != 1:
        return None, [
            'docs/development/build.md: expected one "Python X.Y or newer" '
            f"minimum (found {len(matches)})"
        ]
    return matches[0], []


def _python_floor_pin_errors(step: str, step_id: str, floor: str) -> list[str]:
    """Require a setup-python step with a quoted minimum-version input."""
    prefix = f"{CI_RELATIVE}: step {step_id}"
    errors: list[str] = []
    uses = _step_key(step, "uses") or ""
    if not uses.strip("'\"").startswith("actions/setup-python@"):
        errors.append(f"{prefix} must use actions/setup-python@ (found {uses!r})")
    value = _step_mapping(step, "with").get("python-version")
    quoted = re.fullmatch(r"(['\"])(.*?)\1", value or "")
    if quoted is None:
        errors.append(
            f"{prefix} python-version must be quoted (found {value!r}, "
            f"declared minimum is {floor})"
        )
    elif quoted.group(2) != floor:
        errors.append(
            f"{prefix} pins python-version {value}, declared minimum is {floor}"
        )
    return errors


def _strip_yaml_quotes(value: str) -> str:
    """A YAML scalar with its surrounding quotes removed."""
    return value.strip("'\"")


def _floor_step_id(step: str) -> str:
    """The step's id: value with YAML quotes removed, empty when absent."""
    return _strip_yaml_quotes(_step_key(step, "id") or "")


def validate_python_floor_text(ci_source: str, doc_text: str) -> list[str]:
    """Check floor steps against documentation, independent of Renovate rules."""
    floor, errors = documented_python_floor(doc_text)
    if floor is None:
        return errors
    steps = [
        step
        for job in workflow_job_blocks(ci_source).values()
        for _, step in _job_steps(job)
    ]
    for step_id in PYTHON_FLOOR_STEP_IDS:
        matches = [step for step in steps if _floor_step_id(step) == step_id]
        if len(matches) != 1:
            errors.append(
                f"{CI_RELATIVE}: expected one step with id {step_id} "
                f"(found {len(matches)})"
            )
            continue
        errors.extend(_python_floor_pin_errors(matches[0], step_id, floor))
    consumers = [
        step
        for step in steps
        if any(
            "steps.floor-py-scripts.outputs.python-path" in value
            for value in [*_step_mapping(step, "env").values(), *_step_commands(step)]
        )
    ]
    expected_name = f"Python {floor} script floor (declared minimum)"
    if len(consumers) != 1:
        errors.append(
            f"{CI_RELATIVE}: expected one script floor consumer (found {len(consumers)})"
        )
    elif _step_name(consumers[0]) != expected_name:
        errors.append(
            f"{CI_RELATIVE}: script floor step name {_step_name(consumers[0])!r}, "
            f"expected {expected_name!r}"
        )
    return errors


def validate_python_floor() -> list[str]:
    """Read only the workflow and the documented Python minimum."""
    return validate_python_floor_text(
        (ROOT / CI_RELATIVE).read_text(encoding="utf-8"),
        PYTHON_FLOOR_DOC.read_text(encoding="utf-8"),
    )


def _mutate_python_floor_step(
    ci_source: str, step_id: str, mutate: Callable[[str], str]
) -> str:
    """Mutate one actual step, leaving other setup-python versions alone."""
    for job in workflow_job_blocks(ci_source).values():
        for _, step in _job_steps(job):
            if _floor_step_id(step) == step_id:
                return ci_source.replace(step, mutate(step), 1)
    return ci_source


def _set_floor_pin(step: str, value: str) -> str:
    """Replace one step's python-version value, whatever its quoting."""
    return re.sub(
        r"(python-version:[ ]*)\S+", lambda match: match.group(1) + value, step, count=1
    )


def _raised_minor(floor: str) -> str:
    """The next minor version after the declared minimum."""
    major, minor = floor.split(".")
    return f"{major}.{int(minor) + 1}"


def _python_floor_step_cases(ci: str, doc: str, floor: str, raised: str) -> dict:
    """Workflow mutations and the diagnostics each must produce."""
    return {
        "p1 Meson floor bumped": (
            _mutate_python_floor_step(
                ci, "floor-py", lambda s: _set_floor_pin(s, f"'{raised}'")
            ),
            doc,
            (f"step floor-py pins python-version '{raised}', declared minimum is {floor}",),
        ),
        "p2 script floor bumped": (
            _mutate_python_floor_step(
                ci, "floor-py-scripts", lambda s: _set_floor_pin(s, f"'{raised}'")
            ),
            doc,
            (f"step floor-py-scripts pins python-version '{raised}'",),
        ),
        "p3 script floor id renamed": (
            _mutate_python_floor_step(
                ci,
                "floor-py-scripts",
                lambda s: s.replace("floor-py-scripts", "floor-py-script", 1),
            ),
            doc,
            ("expected one step with id floor-py-scripts (found 0)",),
        ),
        "p4 duplicate Meson floor": (
            _mutate_python_floor_step(ci, "floor-py", lambda s: s + s),
            doc,
            ("expected one step with id floor-py (found 2)",),
        ),
        "p5 unquoted floor": (
            _mutate_python_floor_step(ci, "floor-py", lambda s: _set_floor_pin(s, floor)),
            doc,
            ("must be quoted",),
        ),
        "p9 script floor name drift": (
            ci.replace(f"Python {floor} script floor", f"Python {raised} script floor", 1),
            doc,
            (f"script floor step name 'Python {raised} script floor (declared minimum)'",),
        ),
        "wrong setup action": (
            _mutate_python_floor_step(
                ci,
                "floor-py",
                lambda s: s.replace("actions/setup-python@", "other/setup@"),
            ),
            doc,
            ("step floor-py must use actions/setup-python@",),
        ),
    }


def _python_floor_doc_cases(ci: str, doc: str, floor: str, raised: str) -> dict:
    """Missing, ambiguous and changed documentation must fail closed."""
    return {
        "p6 minimum removed": (
            ci,
            re.sub(PYTHON_FLOOR_PATTERN, "Python", doc, count=1),
            ('expected one "Python X.Y or newer" minimum (found 0)',),
        ),
        "p7 minimum duplicated": (
            ci,
            doc + f"\nPython {floor} or newer\n",
            ('expected one "Python X.Y or newer" minimum (found 2)',),
        ),
        "p8 minimum raised": (
            ci,
            re.sub(PYTHON_FLOOR_PATTERN, f"Python {raised} or newer", doc, count=1),
            (
                "step floor-py pins python-version",
                "step floor-py-scripts pins python-version",
                f"declared minimum is {raised}",
            ),
        ),
    }


def _python_floor_passing_cases(ci: str, doc: str, floor: str) -> dict:
    """The other YAML quote style and a wrapped minimum sentence both pass."""
    single, double = f"python-version: '{floor}'", f'python-version: "{floor}"'
    other_quotes = ci.replace(single, double) if single in ci else ci.replace(double, single)
    wrapped = re.sub(PYTHON_FLOOR_PATTERN, f"Python {floor} or\nnewer", doc, count=1)
    return {"other quote style": (other_quotes, doc), "wrapped minimum": (ci, wrapped)}


def python_floor_regressions_text(ci: str, doc: str) -> list[str]:
    """Prove floor drift fails, with every case built from the declared minimum."""
    floor, doc_errors = documented_python_floor(doc)
    if floor is None:
        return [f"Python floor regression: real tree: {error}" for error in doc_errors]
    failures = [
        f"Python floor regression: real tree: {error}"
        for error in validate_python_floor_text(ci, doc)
    ]
    raised = _raised_minor(floor)
    for name, (mutated_ci, mutated_doc) in _python_floor_passing_cases(ci, doc, floor).items():
        if (mutated_ci, mutated_doc) == (ci, doc):
            failures.append(f"Python floor regression: {name}: mutation changed nothing")
            continue
        failures.extend(
            f"Python floor regression: {name}: {error}"
            for error in validate_python_floor_text(mutated_ci, mutated_doc)
        )
    cases = _python_floor_step_cases(ci, doc, floor, raised)
    cases |= _python_floor_doc_cases(ci, doc, floor, raised)
    for name, (mutated_ci, mutated_doc, expected) in cases.items():
        if (mutated_ci, mutated_doc) == (ci, doc):
            failures.append(f"Python floor regression: {name}: mutation changed nothing")
            continue
        errors = validate_python_floor_text(mutated_ci, mutated_doc)
        failures.extend(
            f"Python floor regression: {name} was accepted (missing {substring!r})"
            for substring in expected
            if not any(substring in error for error in errors)
        )
    return failures


def _raise_python_floor(ci: str, doc: str, floor: str, raised: str) -> tuple[str, str]:
    """A consistent one-PR raise: both pins, the step name and the documented minimum."""
    for step_id in PYTHON_FLOOR_STEP_IDS:
        ci = _mutate_python_floor_step(ci, step_id, lambda s: _set_floor_pin(s, f"'{raised}'"))
    ci = ci.replace(f"Python {floor} script floor", f"Python {raised} script floor", 1)
    return ci, re.sub(PYTHON_FLOOR_PATTERN, f"Python {raised} or newer", doc, count=1)


def _edit_step_id_line(step: str, edit: Callable[[str, str], str]) -> str:
    """The step with edit(value, comment) applied on the line its id is read from."""
    span = _step_key_span(step, "id")
    if span is None:
        return step
    index, start = span
    lines = step.splitlines(keepends=True)
    rest = lines[index][start:]
    body = rest.rstrip("\r\n")
    value, mark, comment = body.partition(" #")
    lines[index] = (
        lines[index][:start] + edit(value, mark + comment) + rest[len(body) :]
    )
    return "".join(lines)


def _flip_quotes(value: str, comment: str) -> str:
    """The id value quoted if bare, bare if quoted; spacing and comment kept."""
    core = value.strip()
    bare = _strip_yaml_quotes(core)
    lead, tail = value.split(core, 1) if core else (value, "")
    return lead + (bare if core != bare else f'"{bare}"') + tail + comment


def _flip_floor_step_id_quotes(ci: str) -> str:
    """The same workflow with each floor step id quoted if bare, bare if quoted."""
    for step_id in PYTHON_FLOOR_STEP_IDS:
        ci = _mutate_python_floor_step(
            ci, step_id, lambda step: _edit_step_id_line(step, _flip_quotes)
        )
    return ci


def _comment_floor_step_ids(ci: str) -> str:
    """The same workflow with a trailing comment on each floor step id line."""
    for step_id in PYTHON_FLOOR_STEP_IDS:
        ci = _mutate_python_floor_step(
            ci,
            step_id,
            lambda step: _edit_step_id_line(
                step, lambda value, comment: f"{value}{comment}  # floor step"
            ),
        )
    return ci


def _without_quotes(text: str) -> str:
    """The text with every YAML quote character removed."""
    return text.translate(str.maketrans("", "", "'\""))


def _id_flip_failures(base: str, doc: str, name: str) -> list[str]:
    """Flipping must change only quotes, and flipping back must change them again and pass."""
    flipped = _flip_floor_step_id_quotes(base)
    back = _flip_floor_step_id_quotes(flipped)
    if flipped == base or back == flipped:
        return [f"Python floor regression: {name} tree: id flip changed nothing"]
    plain = _without_quotes(base)
    if _without_quotes(flipped) != plain or _without_quotes(back) != plain:
        return [
            f"Python floor regression: {name} tree: id flip changed more than quotes"
        ]
    return [
        f"Python floor regression: {name} tree flipped back: {error}"
        for error in validate_python_floor_text(back, doc)
    ]


def python_floor_regressions() -> list[str]:
    """Run the floor cases on the real tree and five valid variants of it."""
    ci = (ROOT / CI_RELATIVE).read_text(encoding="utf-8")
    doc = PYTHON_FLOOR_DOC.read_text(encoding="utf-8")
    failures = python_floor_regressions_text(ci, doc)
    floor, _ = documented_python_floor(doc)
    if floor is None:
        return failures
    commented = _comment_floor_step_ids(ci)
    variants = {
        "consistent raise": _raise_python_floor(ci, doc, floor, _raised_minor(floor)),
        "other quote style": _python_floor_passing_cases(ci, doc, floor)["other quote style"],
        "other id quoting": (_flip_floor_step_id_quotes(ci), doc),
        "id comments": (commented, doc),
        "id comments, other id quoting": (_flip_floor_step_id_quotes(commented), doc),
    }
    failures.extend(
        f"Python floor regression: {name} tree: mutation changed nothing"
        for name, variant in variants.items()
        if variant == (ci, doc)
    )
    failures.extend(_id_flip_failures(ci, doc, "other id quoting"))
    failures.extend(_id_flip_failures(commented, doc, "id comments, other id quoting"))
    for name, (variant_ci, variant_doc) in variants.items():
        prefix = "Python floor regression: "
        failures.extend(
            failure.replace(prefix, f"{prefix}{name} tree: ", 1)
            for failure in python_floor_regressions_text(variant_ci, variant_doc)
        )
    return failures


def validate_renovate() -> list[str]:
    """Validate the checked-in Renovate config against this checker."""
    if not RENOVATE_CONFIG.is_file():
        return ["renovate.json: missing"]
    if not CONFIG.is_file():
        return ["build-config.env: missing"]
    return validate_renovate_text(
        RENOVATE_CONFIG.read_text(encoding="utf-8"),
        CONFIG.read_text(encoding="utf-8"),
        (ROOT / CI_RELATIVE).read_text(encoding="utf-8"),
    )


def _without_go_manager(value: dict) -> dict:
    """Drop the Go manager for the missing-manager fixture."""
    value["customManagers"] = [
        m
        for m in value["customManagers"]
        if not _config_manager_matches(m, "GO_VERSION")
    ]
    return value


def _mutate_go_manager(key: str, replacement: object):
    """Change one property of the Go manager for a negative case."""

    def mutate(value: dict) -> dict:
        """Apply the change to a fresh copy of the configuration."""
        for manager in value["customManagers"]:
            if _config_manager_matches(manager, "GO_VERSION"):
                manager[key] = replacement
        return value

    return mutate


def _ci_manager(manager: dict) -> bool:
    return (
        manager.get("depNameTemplate") == ACTIONLINT_MODULE
        and any(
            renovate_file_pattern_matches(pattern, CI_RELATIVE)
            for pattern in manager.get("managerFilePatterns", [])
        )
    )


def _mutate_ci_manager(key: str, replacement: object):
    def mutate(value: dict) -> dict:
        for manager in value["customManagers"]:
            if _ci_manager(manager):
                manager[key] = replacement
        return value

    return mutate


def _without_ci_manager(value: dict) -> dict:
    value["customManagers"] = [m for m in value["customManagers"] if not _ci_manager(m)]
    return value


def _ci_manager_also_targets_config(value: dict) -> dict:
    for manager in value["customManagers"]:
        if _ci_manager(manager):
            manager["managerFilePatterns"].append("/^build-config\\.env$/")
    return value


def _with_extra_manager(patterns: list[str]):
    def mutate(value: dict) -> dict:
        value["customManagers"].append(
            {
                "customType": "regex",
                "managerFilePatterns": patterns,
                "matchStrings": [
                    "# renovate: datasource=(?<datasource>\\S+) depName=(?<depName>\\S+)\\nGO_VERSION=(?<currentValue>\\d+\\.\\d+\\.\\d+)"
                ],
                "datasourceTemplate": "golang-version",
                "depNameTemplate": "go",
            }
        )
        return value

    return mutate


def _with_extra_go_ci_manager(value: dict) -> dict:
    value["customManagers"].append(
        {
            "customType": "regex",
            "managerFilePatterns": ["/^\\.github/workflows/ci\\.yml$/"],
            "matchStrings": ["FAKE=(?<currentValue>\\S+)"],
            "datasourceTemplate": "go",
            "depNameTemplate": ACTIONLINT_MODULE,
        }
    )
    return value


def _actionlint_renovate_cases() -> dict:
    """Broken-manager mutations for the ci.yml actionlint manager (ADR-0170)."""
    return {
        "missing actionlint manager": (
            _without_ci_manager,
            f"expected exactly one regex customManager for {CI_RELATIVE}",
        ),
        "second ci.yml manager": (
            _with_extra_go_ci_manager,
            f"expected exactly one regex customManager for {CI_RELATIVE}",
        ),
        "actionlint manager also targets build-config.env": (
            _ci_manager_also_targets_config,
            f"must target {CI_RELATIVE} only",
        ),
        "actionlint github-tags datasource": (
            _mutate_ci_manager("datasourceTemplate", "github-tags"),
            "needs datasourceTemplate 'go'",
        ),
        "actionlint different depName": (
            _mutate_ci_manager("depNameTemplate", "rhysd/actionlint"),
            f"needs depNameTemplate {ACTIONLINT_MODULE!r}",
        ),
        "actionlint floating matchString": (
            _mutate_ci_manager(
                "matchStrings", ["actionlint@(?<currentValue>[a-z]+)"]
            ),
            "matchString must capture exactly the actionlint tag",
        ),
    }


def _renovate_regression_cases() -> dict:
    """Each broken-manager mutation with the diagnostic the validator must give."""
    cases = {
        "second manager via /regex/i": (
            _with_extra_manager(["/BUILD-CONFIG\\.ENV$/i"]),
            "expected exactly one regex customManager",
        ),
        "second manager via glob": (
            _with_extra_manager(["**/*.env"]),
            "expected exactly one regex customManager",
        ),
        "unevaluable file pattern": (
            _with_extra_manager(["build-[a-z]*.env"]),
            "is not evaluated by this checker",
        ),
        "missing Go manager": (
            _without_go_manager,
            "expected exactly one regex customManager",
        ),
        "different datasource": (
            _mutate_go_manager("datasourceTemplate", "github-releases"),
            "needs datasourceTemplate 'golang-version'",
        ),
        "different depName": (
            _mutate_go_manager("depNameTemplate", "golang"),
            "needs depNameTemplate 'go'",
        ),
        "matchString misses literal": (
            _mutate_go_manager(
                "matchStrings", ['GO_VERSION=(?<currentValue>\\d+\\.\\d+)']
            ),
            "Go matchString must capture exactly",
        ),
    }
    return cases | _actionlint_renovate_cases()


def _renovate_case_failures(config: dict, config_source: str, ci: str) -> list[str]:
    """Run every mutation case and report the ones the validator accepted."""
    failures: list[str] = []
    for name, (mutate, expected) in _renovate_regression_cases().items():
        try:
            mutated = json.dumps(mutate(json.loads(json.dumps(config))))
        except RenovatePatternError as exc:
            failures.append(f"renovate regression: {name} not run: {exc}")
            continue
        if json.loads(mutated) == config:
            failures.append(f"renovate regression: {name} mutation changed nothing")
            continue
        errors = validate_renovate_text(mutated, config_source, ci)
        if not any(expected in error for error in errors):
            failures.append(f"renovate regression: {name} was accepted")
    return failures


def _ffmpeg_manager_regressions(managers: list, source: str) -> list[str]:
    """Exercise both release shapes, prereleases and the old three-part rules."""
    manager, errors = _single_regex_manager(managers, "FFMPEG_TAG")
    if manager is None:
        return errors

    def with_tag(tag: str) -> str:
        """Keep the live remote and digest while changing only the tag."""
        return re.sub(r"(?m)^FFMPEG_TAG=\S+", f"FFMPEG_TAG={tag}", source, count=1)

    for tag in ("n9.1", "n9.0.2"):
        errors.extend(_validate_ffmpeg_manager(managers, with_tag(tag)))
    for tag in ("n9.2-dev", "n9.1-rc1"):
        rejected = _validate_ffmpeg_manager(managers, with_tag(tag))
        for rule in ("matchString", "versioningTemplate"):
            if not any(rule in error for error in rejected):
                errors.append(f"renovate regression: FFmpeg {rule} accepted {tag}")

    old_match = (
        r"FFMPEG_TAG=(?<currentValue>n\d+\.\d+\.\d+)\n"
        r"FFMPEG_COMMIT=(?<currentDigest>[0-9a-f]{40})"
    )
    old_version = r"regex:^n(?<major>\d+)\.(?<minor>\d+)\.(?<patch>\d+)$"
    cases = (
        ([], "expected exactly one"),
        ([manager, manager], "expected exactly one"),
        ([dict(manager, matchStrings=[old_match])], "FFmpeg matchString"),
        ([dict(manager, versioningTemplate=old_version)], "FFmpeg versioningTemplate"),
        (
            [dict(manager, matchStrings=[r"FFMPEG_TAG=(?<currentValue>\S+)"])],
            "currentDigest",
        ),
    )
    for candidates, expected in cases:
        rejected = _validate_ffmpeg_manager(candidates, with_tag("n9.1"))
        if not any(expected in error for error in rejected):
            errors.append(f"renovate regression: missing FFmpeg diagnostic {expected}")
    return errors


def go_pin_literal(config_source: str) -> str:
    """The GO_VERSION=<pin> line as config_source spells it; fixtures never hardcode it."""
    values, _ = parse_assignments(config_source)
    return f"GO_VERSION={values.get('GO_VERSION', '')}"


def renovate_validator_regressions(config_source: str | None = None) -> list[str]:
    """Prove that removing or breaking a pin manager fails.

    config_source defaults to build-config.env; live_pin_regressions passes a
    bumped copy to prove the fixtures follow the pin.
    """
    source = RENOVATE_CONFIG.read_text(encoding="utf-8")
    if config_source is None:
        config_source = CONFIG.read_text(encoding="utf-8")
    ci = (ROOT / CI_RELATIVE).read_text(encoding="utf-8")
    config = json.loads(source)
    failures = _renovate_case_failures(config, config_source, ci)
    failures.extend(
        _ffmpeg_manager_regressions(config["customManagers"], config_source)
    )
    stale = config_source.replace(go_pin_literal(config_source), "GO_VERSION=go1.0", 1)
    if stale == config_source or not validate_renovate_text(source, stale, ci):
        failures.append("renovate regression: unmatched build-config literal was accepted")
    return failures


def _live_pin_literal_regressions(values: dict[str, str]) -> list[str]:
    """Prove the scan refuses each moving pin's current literal and keeps derived forms."""
    failures: list[str] = []
    for key in MOVING_PIN_KEYS:
        planted = f'stale = source.replace("{key}={values.get(key, "")}", "x")\n'
        if not validate_script_content_live_pins("scripts/x.py", planted, values):
            failures.append(f"live-pin regression: current {key} literal was accepted")
    derived = "stale = source.replace(go_pin_literal(source), 'GO_VERSION=go1.0')\n"
    if validate_script_content_live_pins("scripts/x.py", derived, values):
        failures.append("live-pin regression: a derived GO_VERSION fixture was refused")
    with tempfile.TemporaryDirectory() as tmp_str:
        scripts_dir = Path(tmp_str) / "scripts"
        (scripts_dir / "nested").mkdir(parents=True)
        literal = go_pin_literal(CONFIG.read_text(encoding="utf-8"))
        (scripts_dir / "nested" / "live.sh").write_text(
            f"# {literal}\n", encoding="utf-8"
        )
        errs = validate_script_pin_literals(scripts_dir, values)
    if not any(
        e.startswith("scripts/nested/live.sh: literal GO_VERSION=") for e in errs
    ):
        failures.append(
            "live-pin regression: repository scan missed a current GO_VERSION literal"
        )
    return failures


# (before, key, sep, value, after, refused?) against LIVE_PIN_BOUNDARY_VALUES:
# a longer key or value is another pin; spaces, tabs or quotes around '=' still
# match the current one. Key and value stay apart so this file never spells a
# pin a bump can reach; _next_bump_scan_regressions holds that (PR #626 review).
LIVE_PIN_BOUNDARY_CASES = (
    ("", "GO_VERSION", "=", "1.27.40", "", False),
    ("", "GO_VERSION", '="', "1.27.40", '"', False),
    ("", "GO_VERSION", "=", "1.27.4.1", "", False),
    ("", "FFMPEG_SERIES_TAG", "=", "v1.2.3-rc.1", "", False),
    ("", "FFMPEG_SERIES_TAG", "=", "v1.2.3+build.7", "", False),
    ("", "FFMPEG_SERIES_TAG", "=", "v1.2.3_x", "", False),
    ("# CAR", "GO_VERSION", "=", "1.27.4", "", False),
    ("MIN_", "GO_VERSION", "=", "1.27.4", "", False),
    ("OLD_", "FFMPEG_SERIES_TAG", "=", "v1.2.3", "", False),
    ("", "GO_VERSION", "=", "1.27.4", "", True),
    ("", "GO_VERSION", '="', "1.27.4", '"', True),
    ("env ", "GO_VERSION", "='", "1.27.4", "' go build", True),
    ("", "FFMPEG_SERIES_TAG", ' = "', "v1.2.3", '"', True),
    ("", "GO_VERSION", "\t=\t", "1.27.4", "", True),
    ("dict(X, ", "FFMPEG_SERIES_TAG", '="', "v1.2.3", '")', True),
    ('env "', "GO_VERSION", "=", "1.27.4", '" go build', True),
    ("# pinned at ", "GO_VERSION", "=", "1.27.4", ".", True),
    ("pins=(", "FFMPEG_SERIES_TAG", "=", "v1.2.3", ")", True),
)
LIVE_PIN_BOUNDARY_VALUES = {"GO_VERSION": "1.27.4", "FFMPEG_SERIES_TAG": "v1.2.3"}
VERSION_PIN_KEYS = ("FFMPEG_TAG", "FFMPEG_SERIES_TAG", "GO_VERSION")
RC_PIN_KEYS = ("FFMPEG_SERIES_TAG",)
# Dotted version pin (e.g. 1.2.3, n1.2.3, v1.2.3, v1.2.3-rc.4) with bounded
# non-zero-padded parts; commits and digests never match because a dot is required.
VERSION_PIN_RE = re.compile(
    r"([A-Za-z]*)((?:0|[1-9]\d{0,8})(?:\.(?:0|[1-9]\d{0,8}))+)(?:-rc\.([1-9]\d{0,8}))?"
)


def _live_pin_boundary_regressions() -> list[str]:
    """Prove the live-pin scan matches whole keys and values across quote and space forms."""
    failures: list[str] = []
    for before, key, sep, value, after, refused in LIVE_PIN_BOUNDARY_CASES:
        line = f"{before}{key}{sep}{value}{after}"
        found = validate_script_content_live_pins(
            "scripts/x.py", f"{line}\n", LIVE_PIN_BOUNDARY_VALUES
        )
        if bool(found) != refused:
            failures.append(
                f"live-pin regression: {line!r} "
                f"{'accepted' if refused else 'refused'} against {LIVE_PIN_BOUNDARY_VALUES}"
            )
    return failures


def bump_version_part(parts: list[int], index: int) -> str:
    """parts with parts[index] raised by one and every later part reset to 0."""
    bumped = [*parts[:index], parts[index] + 1] + [0] * (len(parts) - index - 1)
    return ".".join(str(part) for part in bumped)


def next_pin_versions(value: str, candidates: bool = False) -> list[str]:
    """Values a bump can move a version pin to: 1.2.3 -> 1.2.4, 1.3.0, 2.0.0.

    An -rc.N pin reaches -rc.N+1 and its release first; with candidates=True
    each bumped version also yields its -rc.1 candidate before the release.
    Anything else (a commit, digest, leading zero or oversized part) returns [].
    """
    match = VERSION_PIN_RE.fullmatch(value)
    if match is None:
        return []
    prefix, core, candidate = match.groups()
    parts = [int(part) for part in core.split(".")]
    released = (
        [f"{prefix}{core}-rc.{int(candidate) + 1}", prefix + core] if candidate else []
    )
    bumps: list[str] = []
    for index in reversed(range(len(parts))):
        bumped = prefix + bump_version_part(parts, index)
        if candidates:
            bumps.append(f"{bumped}-rc.1")
        bumps.append(bumped)
    return released + bumps


# (pin value, candidates?, values a bump reaches): plain, prefixed, release
# candidate, and values without a next version (commit, digest, leading zero,
# oversized part, empty).
NEXT_PIN_VERSION_CASES = (
    ("1.27.3", False, ("1.27.4", "1.28.0", "2.0.0")),
    ("n9.0.2", False, ("n9.0.3", "n9.1.0", "n10.0.0")),
    ("v0.6.0-rc.1", False, ("v0.6.0-rc.2", "v0.6.0", "v0.6.1", "v0.7.0", "v1.0.0")),
    (
        "v0.6.0-rc.1",
        True,
        (
            "v0.6.0-rc.2",
            "v0.6.0",
            "v0.6.1-rc.1",
            "v0.6.1",
            "v0.7.0-rc.1",
            "v0.7.0",
            "v1.0.0-rc.1",
            "v1.0.0",
        ),
    ),
    (
        "v0.5.0",
        True,
        (
            "v0.5.1-rc.1",
            "v0.5.1",
            "v0.6.0-rc.1",
            "v0.6.0",
            "v1.0.0-rc.1",
            "v1.0.0",
        ),
    ),
    ("1.9.9", False, ("1.9.10", "1.10.0", "2.0.0")),
    ("0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c", False, ()),
    ("deadbeef" * 8, False, ()),
    ("0" * 64, False, ()),
    ("9" * 40, False, ()),
    ("1." + "9" * 12 + ".0", False, ()),
    ("01.2.3", False, ()),
    ("", False, ()),
)


def _missing_next_pin_regressions(values: dict[str, str]) -> list[str]:
    """Report every version pin in values that has no next version."""
    return [
        f"live-pin regression: {key} has no next version"
        for key in VERSION_PIN_KEYS
        if not next_pin_versions(values.get(key, ""))
    ]


def _next_pin_version_regressions() -> list[str]:
    """Prove next_pin_versions reaches each next version and rc candidate, and nothing else."""
    failures = [
        f"live-pin regression: next versions of {value!r} (candidates={candidates}) are "
        f"{next_pin_versions(value, candidates=candidates)}, expected {list(expected)}"
        for value, candidates, expected in NEXT_PIN_VERSION_CASES
        if next_pin_versions(value, candidates=candidates) != list(expected)
    ]
    missing = _missing_next_pin_regressions(dict.fromkeys(VERSION_PIN_KEYS, ""))
    expected_missing = [
        f"live-pin regression: {key} has no next version" for key in VERSION_PIN_KEYS
    ]
    if missing != expected_missing:
        failures.append(
            f"live-pin regression: empty version pins reported {missing}, expected {expected_missing}"
        )
    return failures


def _next_bump_scan_regressions(values: dict[str, str], root: Path = ROOT) -> list[str]:
    """Replay the script scan on every value a bump or a fixture can reach (PR #626 review).

    A script spelling the next pin passes today and is refused the day the bump
    lands, which turns the bump PR red; scanning each moving pin's next patch,
    minor and major (plus series rc candidates and boundary values) fails it now.
    """
    reachable = dict.fromkeys(
        [
            (key, bumped)
            for key in MOVING_PIN_KEYS
            for bumped in next_pin_versions(
                values.get(key, ""), candidates=key in RC_PIN_KEYS
            )
        ]
        + list(LIVE_PIN_BOUNDARY_VALUES.items())
    )
    failures: list[str] = []
    texts: list[tuple[str, str]] = []
    for name in PIN_SCAN_TREES:
        for path in script_paths(root / name):
            rel = path.relative_to(root).as_posix()
            content, read_error = read_scanned_text(path, rel)
            if read_error is not None:
                failures.append(f"live-pin regression: {read_error}")
                continue
            texts.append((rel, content))
    failures.extend(
        f"live-pin regression: once {key} is {value}, {error}"
        for key, value in reachable
        for rel, content in texts
        for error in validate_script_content_live_pins(rel, content, {key: value})
    )
    return failures


def _next_bump_scan_planted_regressions(values: dict[str, str]) -> list[str]:
    """Prove _next_bump_scan_regressions catches next-bump pins, series rcs and bad bytes."""
    next_go = next_pin_versions(values.get("GO_VERSION", ""))
    series_rcs = [
        version
        for version in next_pin_versions(
            values.get("FFMPEG_SERIES_TAG", ""), candidates=True
        )
        if "-rc." in version
    ]
    if not next_go or not series_rcs:
        return ["live-pin regression: missing next version for planted scan"]
    go_next = next_go[0]
    rc_next = series_rcs[0]
    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        scripts_dir = root / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "planted.sh").write_text(
            "# " + "GO_VERSION" + "=" + go_next + "\n", encoding="utf-8"
        )
        (scripts_dir / "planted_rc.sh").write_text(
            "# " + "FFMPEG_SERIES_TAG" + "=" + rc_next + "\n", encoding="utf-8"
        )
        (scripts_dir / "bad.sh").write_bytes(b"\xff\xfe\n")
        found = _next_bump_scan_regressions(values, root=root)
    failures: list[str] = []
    if not any(
        f"once GO_VERSION is {go_next}, scripts/planted.sh:" in e for e in found
    ):
        failures.append("live-pin regression: next-bump scan missed planted GO_VERSION")
    if not any(
        f"once FFMPEG_SERIES_TAG is {rc_next}, scripts/planted_rc.sh:" in e
        for e in found
    ):
        failures.append(
            "live-pin regression: next-bump scan missed planted FFMPEG_SERIES_TAG rc"
        )
    if not any(
        e.startswith("live-pin regression: scripts/bad.sh: could not read:")
        for e in found
    ):
        failures.append("live-pin regression: next-bump scan missed unreadable script")
    return failures


def _unused_hex_digests(excluded: Iterable[str], count: int) -> list[str]:
    """Return count distinct 40-hex digests absent from excluded."""
    taken = set(excluded)
    found: list[str] = []
    for index in range(16 + count):
        candidate = f"{index:02x}" + f"{index % 16:x}" * 38
        if candidate not in taken:
            found.append(candidate)
            if len(found) == count:
                return found
    return found


def _live_action_pin_tree_regressions(values: dict[str, str]) -> list[str]:
    """Prove script scan refuses live action digests and accepts unpinned or 41+ hex."""
    live_pins, pin_errors = read_live_action_pins()
    if pin_errors or not live_pins:
        return [f"live-pin regression: read_live_action_pins failed: {pin_errors}"]
    digest, (action, workflow_rel) = next(iter(live_pins.items()))
    unpinned = _unused_hex_digests(live_pins, 1)[0]
    with tempfile.TemporaryDirectory() as tmp_str:
        scripts_dir = Path(tmp_str) / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "live.py").write_text(f'PIN = "{digest}"\n', encoding="utf-8")
        (scripts_dir / "unpinned.py").write_text(
            f'PIN = "{unpinned}"\n',
            encoding="utf-8",
        )
        (scripts_dir / "longer.py").write_text(
            f'SHA = "{digest}0"\nOTHER = "f{digest}"\n',
            encoding="utf-8",
        )
        errs = validate_script_pin_literals(scripts_dir, values)
    expected = (
        f"scripts/live.py: literal action pin {action}@{digest[:12]} "
        f"goes stale on the next Renovate bump; derive it from {workflow_rel}"
    )
    failures: list[str] = []
    if expected not in errs:
        failures.append(f"live-pin regression: expected {expected!r}, got {errs}")
    for clean_name in ("scripts/unpinned.py:", "scripts/longer.py:"):
        if any(err.startswith(clean_name) for err in errs):
            failures.append(f"live-pin regression: clean {clean_name} refused: {errs}")
    return failures


def _live_action_pin_workflow_regressions() -> list[str]:
    """Prove commentless uses: pins and unreadable workflows are handled."""
    digests = _unused_hex_digests((), 2)
    wf_digest, act_digest = digests[0], digests[1]
    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        wf_dir = root / ".github" / "workflows"
        act_dir = root / ".github" / "actions" / "custom"
        scripts_dir = root / "scripts"
        wf_dir.mkdir(parents=True)
        act_dir.mkdir(parents=True)
        scripts_dir.mkdir()
        (wf_dir / "a-bad.yml").write_bytes(b"name: \xff\xfe\n")
        (wf_dir / "b-bare.yaml").write_text(
            f"jobs:\n  j:\n    steps:\n      - uses: org/tool@{wf_digest}\n",
            encoding="utf-8",
        )
        (act_dir / "action.yml").write_text(
            "runs:\n  using: composite\n  steps:\n"
            f"    - uses: org/repo/sub@{act_digest}\n",
            encoding="utf-8",
        )
        (scripts_dir / "wf.py").write_text(f'X = "{wf_digest}"\n', encoding="utf-8")
        (scripts_dir / "act.sh").write_text(f"X={act_digest}\n", encoding="utf-8")
        errs = validate_script_pin_literals(scripts_dir, {}, root / ".github")
    checks = (
        (".github/workflows/a-bad.yml: could not read:", "unreadable workflow"),
        ("literal action pin org/tool@", "commentless workflow uses: pin"),
        ("literal action pin org/repo/sub@", "composite action subpath uses: pin"),
    )
    return [
        f"live-pin regression: {label} missed in {errs}"
        for needle, label in checks
        if not any(needle in err for err in errs)
    ]


def _live_action_pin_shape_regressions() -> list[str]:
    """Prove nested composite-action manifests and any digest letter case are scanned."""
    nested, upper, mixed = ("abcdef0123" * 4, "fedcba9876" * 4, "0a1b2c3d4e" * 4)
    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        deep_dir = root / ".github" / "actions" / "group" / "deep"
        wf_dir = root / ".github" / "workflows"
        scripts_dir = root / "scripts"
        for folder in (deep_dir, wf_dir, scripts_dir):
            folder.mkdir(parents=True)
        (deep_dir / "action.yaml").write_text(
            f"runs:\n  using: composite\n  steps:\n    - uses: org/nested@{nested}\n",
            encoding="utf-8",
        )
        (wf_dir / "case.yml").write_text(
            f"jobs:\n  j:\n    steps:\n      - uses: org/upper@{upper.upper()}\n"
            f"      - uses: org/mixed@{mixed}\n",
            encoding="utf-8",
        )
        (scripts_dir / "nested.py").write_text(f'X = "{nested}"\n', encoding="utf-8")
        (scripts_dir / "upper.py").write_text(f'X = "{upper}"\n', encoding="utf-8")
        (scripts_dir / "mixed.sh").write_text(
            f"X={mixed[:20].upper()}{mixed[20:]}\n", encoding="utf-8"
        )
        (scripts_dir / "longer.py").write_text(
            f'X = "{upper.upper()}0"\n', encoding="utf-8"
        )
        errs = validate_script_pin_literals(scripts_dir, {}, root / ".github")
    failures = [
        f"live-pin regression: {label} missed in {errs}"
        for needle, label in (
            (
                "scripts/nested.py: literal action pin org/nested@",
                "nested composite action pin",
            ),
            (
                "scripts/upper.py: literal action pin org/upper@",
                "upper-case workflow pin",
            ),
            (
                "scripts/mixed.sh: literal action pin org/mixed@",
                "mixed-case script copy",
            ),
        )
        if not any(err.startswith(needle) for err in errs)
    ]
    if any(err.startswith("scripts/longer.py:") for err in errs):
        failures.append(f"live-pin regression: upper-case 41-hex run refused: {errs}")
    return failures


def _run_action_pin_case_matrix(
    pinned: tuple[tuple[str, str, str], ...],
    clean: tuple[tuple[str, str], ...],
) -> list[str]:
    """Write one workflow and script copy per case; refuse only pinned digests."""
    hdr = "jobs:\n  j:\n    steps:\n      "
    split = len(pinned)
    digests = _unused_hex_digests((), split + len(clean))
    expected: list[str] = []
    with tempfile.TemporaryDirectory() as tmp_str:
        root = Path(tmp_str)
        wf_dir = root / ".github" / "workflows"
        scripts_dir = root / "scripts"
        wf_dir.mkdir(parents=True)
        scripts_dir.mkdir()
        for (name, action, step), digest in zip(pinned, digests[:split], strict=True):
            wf_rel = f".github/workflows/{name}.yml"
            wf_text = f"{hdr}{step}\n".replace("<digest>", digest)
            (root / wf_rel).write_text(wf_text, encoding="utf-8")
            (scripts_dir / f"{name}.py").write_text(
                f'PIN = "{digest}"\n', encoding="utf-8"
            )
            expected.append(
                f"scripts/{name}.py: literal action pin {action}@{digest[:12]} "
                f"goes stale on the next Renovate bump; derive it from {wf_rel}"
            )
        for (name, step), digest in zip(clean, digests[split:], strict=True):
            wf_text = f"{hdr}{step}\n".replace("<digest>", digest)
            (wf_dir / f"clean-{name}.yml").write_text(wf_text, encoding="utf-8")
            (scripts_dir / f"clean-{name}.py").write_text(
                f'PIN = "{digest}"\n', encoding="utf-8"
            )
        errs = validate_script_pin_literals(scripts_dir, {}, root / ".github")
    failures = [
        f"live-pin regression: {want!r} missed in {errs}"
        for want in expected
        if want not in errs
    ]
    unexpected = [err for err in errs if err not in expected]
    if unexpected:
        failures.append(f"live-pin regression: boundary key refused: {unexpected}")
    return failures


def _live_action_pin_key_regressions() -> list[str]:
    """Prove quoted, spaced, tagged and flow uses: keys scan while lookalikes pass."""
    pinned = (
        ("a-dquote", "org/dquote", '- "uses": org/dquote@<digest>'),
        ("b-squote", "org/squote", "- 'uses': org/squote@<digest>"),
        ("c-spaced", "org/spaced", "- uses : org/spaced@<digest>"),
        ("c-blockprop", "org/blockprop", "- uses: !!str org/blockprop@<digest>"),
        (
            "c-verbatim",
            "org/verbatim",
            "- uses: !<tag:yaml.org,2002:str> org/verbatim@<digest>",
        ),
        ("d-flow", "org/flow", "- { uses: org/flow@<digest> }"),
        ("d-named", "org/named", '- {name: x, uses: "org/named@<digest>"}'),
    )
    clean = (
        ("xuses", "- xuses: org/tool@<digest>"),
        ("uses-x", "- uses_x: org/tool@<digest>"),
        ("usesx-q", '- "usesx": org/tool@<digest>'),
        ("mismatched", "- \"uses': org/tool@<digest>"),
        ("flow-xuses", "- { xuses: org/tool@<digest> }"),
    )
    return _run_action_pin_case_matrix(pinned, clean)


def _live_action_pin_flow_regressions() -> list[str]:
    """Prove nested or quoted flow steps scan while run text and inner keys pass."""
    pinned = (
        (
            "e-nested",
            "org/nested",
            "- {with: {fetch-depth: 0}, uses: org/nested@<digest>}",
        ),
        ("e-seq", "org/seq", "- {with: [a, b], uses: org/seq@<digest>}"),
        ("e-qcomma", "org/qcomma", '- {name: "a, b", uses: org/qcomma@<digest>}'),
        ("e-qbrace", "org/qbrace", '- {name: "a } b", uses: org/qbrace@<digest>}'),
        ("e-qesc", "org/qesc", '- {name: "a \\"}", uses: org/qesc@<digest>}'),
        ("e-sqesc", "org/sqesc", "- {name: 'a''}', uses: org/sqesc@<digest>}"),
        ("e-apos", "org/apos", "- {name: Don't cache, uses: org/apos@<digest>}"),
        ("e-dqplain", "org/dqplain", '- {name: say "hi, uses: org/dqplain@<digest>}'),
        (
            "e-colplain",
            "org/colplain",
            "- {name: a:'x, uses: org/colplain@<digest>, y: z'}",
        ),
    )
    clean = (
        (
            "run-printf",
            "- run: |\n          printf '%s\\n' '{ uses: org/printed@<digest> }'",
        ),
        ("nested-input", "- {name: x, with: {uses: org/input@<digest>}}"),
        ("nested-mid", "- {name: x, with: {a: 1, uses: org/inmid@<digest>, b: 2}}"),
        ("quoted-uses", '- {name: "a, uses: org/qfake@<digest>, b"}'),
        ("json-key-quote", "- {\"name\":'a, uses: org/jsonq@<digest>, b'}"),
        ("unclosed-flow", "- { uses: org/open@<digest>,\n          name: x }"),
        ("commented-flow", "- { name: x # , uses: org/commented@<digest> }"),
        ("value-quote-mismatch", "- uses: \"org/vmis@<digest>'"),
    )
    return _run_action_pin_case_matrix(pinned, clean)


def _live_action_pin_property_regressions() -> list[str]:
    """Prove node properties and `? ` keys (YAML 1.2.2 6.9, 7.4) keep pins visible."""
    pinned = (
        (
            "e-anchorq",
            "org/anchorq",
            "- {name: &label 'a } b', uses: org/anchorq@<digest>}",
        ),
        ("e-tagq", "org/tagq", "- {name: !!str 'a } b', uses: org/tagq@<digest>}"),
        ("e-qkey", "org/qkey", "- {? 'a } b' : c, uses: org/qkey@<digest>}"),
        ("e-valprop", "org/valprop", "- {name: a, uses: !!str org/valprop@<digest>}"),
        ("e-keyprop", "org/keyprop", "- {name: a, &u uses: org/keyprop@<digest>}"),
        ("e-quses", "org/quses", "- {name: a, ? uses : org/quses@<digest>}"),
        (
            "e-colamp",
            "org/colamp",
            "- {name: a:&b 'x, uses: org/colamp@<digest>, y: z'}",
        ),
        (
            "e-stepprop",
            "org/stepprop",
            "- &s !!map {name: a, uses: org/stepprop@<digest>}",
        ),
        (
            "e-verbq",
            "org/verbq",
            "- {name: !<tag:yaml.org,2002:str> 'a } b', uses: org/verbq@<digest>}",
        ),
    )
    clean = (
        (
            "multiline-prop",
            "- run: |\n          uses: &bg\n            org/mlprop@<digest>",
        ),
        ("prop-hidden-uses", "- {name: &a 'b, uses: org/prophid@<digest>, c'}"),
    )
    return _run_action_pin_case_matrix(pinned, clean)


def _live_action_pin_backtrack_regressions() -> list[str]:
    """Prove YAML 1.2.2 section 6.9 property alternatives stay disjoint and linear.

    Overlapping verbatim and shorthand tags backtracked 2^n ways on `- !<a> ... x: y`,
    `- uses: !<a> ... x` and `- {name: a, !<a> ... x}` with no pin.
    """
    alts = (
        ACTION_PIN_VERBATIM_TAG_PATTERN,
        ACTION_PIN_TAG_PATTERN,
        ACTION_PIN_ANCHOR_PATTERN,
    )
    failures: list[str] = []
    for token in ("!<tag:x>", "!<a,b>", "!!str", "!", "!local", "&a"):
        count = sum(re.fullmatch(alt, token) is not None for alt in alts)
        if count != 1:
            failures.append(
                f"live-pin regression: {token!r} matched {count} property patterns"
            )
    tags = "!<a> " * 24
    redos_lines = (
        f"      - {tags}x: y\n",
        f"      - uses: {tags}x\n",
        f"      - {{name: a, {tags}x}}\n",
    )
    with tempfile.TemporaryDirectory() as tmp_str:
        github_dir = Path(tmp_str) / ".github"
        wf_dir = github_dir / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "redos.yml").write_text("".join(redos_lines), encoding="utf-8")
        started = time.monotonic()
        pins, errors = read_live_action_pins(github_dir)
        elapsed = time.monotonic() - started
    if elapsed >= 0.5:
        failures.append(
            f"live-pin regression: property scan took {elapsed:.3f} s (>= 0.5 s)"
        )
    if pins or errors:
        failures.append(
            f"live-pin regression: non-pin properties yielded {pins}, {errors}"
        )
    return failures


def _live_action_pin_bound_regressions() -> list[str]:
    """Prove the per-file byte and pin caps refuse past the cap and accept at it."""
    digests = _unused_hex_digests((), 1)
    pin_line = f"      - uses: org/tool@{digests[0]}\n"
    flow_line = f"      - {{ uses: org/tool@{digests[0]} }}\n"
    with tempfile.TemporaryDirectory() as tmp_str:
        github_dir = Path(tmp_str) / ".github"
        wf_dir = github_dir / "workflows"
        wf_dir.mkdir(parents=True)
        (wf_dir / "at-cap.yml").write_text(
            pin_line * (MAX_ACTION_PINS_PER_FILE - 1) + flow_line, encoding="utf-8"
        )
        _, at_cap = read_live_action_pins(github_dir)
        (wf_dir / "huge.yml").write_text(
            "#" * (MAX_ACTION_PIN_FILE_BYTES + 1), encoding="utf-8"
        )
        (wf_dir / "many.yml").write_text(
            pin_line * (MAX_ACTION_PINS_PER_FILE + 1), encoding="utf-8"
        )
        (wf_dir / "flow-many.yml").write_text(
            pin_line * MAX_ACTION_PINS_PER_FILE + flow_line, encoding="utf-8"
        )
        _, past_cap = read_live_action_pins(github_dir)
    failures = (
        [f"live-pin regression: file at the pin cap refused: {at_cap}"]
        if at_cap
        else []
    )
    for needle in (
        ".github/workflows/huge.yml: ",
        ".github/workflows/many.yml: more than ",
        ".github/workflows/flow-many.yml: more than ",
    ):
        if not any(err.startswith(needle) and "exceed" in err for err in past_cap):
            failures.append(
                f"live-pin regression: {needle.strip()} cap missed in {past_cap}"
            )
    return failures


def _action_pin_bump_regressions() -> list[str]:
    """Prove bump_action_pins mutates pinned text, keeps unpinned text and replays."""
    failures: list[str] = []
    pinned = f"      - uses: actions/checkout@{'a' * 40} # v9.9.9\n"
    bumped = bump_action_pins(pinned)
    if bumped == pinned or ACTION_PIN_COMMENT_RE.search(bumped) is None:
        failures.append(f"live-pin regression: bump_action_pins failed on {pinned!r}")
    unpinned = "      - uses: ./.github/actions/load-build-config\n"
    if bump_action_pins(unpinned) != unpinned:
        failures.append("live-pin regression: bump_action_pins altered unpinned text")
    caught = _run_with_bumped_pins(
        pinned,
        lambda text: [] if pinned in text else ["stale anchor"],
    )
    if caught != ["bumped pin: stale anchor"]:
        failures.append(f"live-pin regression: bumped replay returned {caught}")
    return failures


def live_pin_regressions() -> list[str]:
    """Replay Renovate fixtures and script scans past today's pins (PR #609, #634)."""
    config_source = CONFIG.read_text(encoding="utf-8")
    values, _ = parse_assignments(config_source)
    failures = (
        _live_pin_literal_regressions(values)
        + _live_pin_boundary_regressions()
        + _next_pin_version_regressions()
        + _next_bump_scan_regressions(values)
        + _next_bump_scan_planted_regressions(values)
        + _missing_next_pin_regressions(values)
        + _live_action_pin_tree_regressions(values)
        + _live_action_pin_workflow_regressions()
        + _live_action_pin_shape_regressions()
        + _live_action_pin_key_regressions()
        + _live_action_pin_flow_regressions()
        + _live_action_pin_property_regressions()
        + _live_action_pin_backtrack_regressions()
        + _live_action_pin_bound_regressions()
        + _action_pin_bump_regressions()
    )
    next_go = next_pin_versions(values.get("GO_VERSION", ""))
    if not next_go:
        return failures
    bumped = config_source.replace(
        go_pin_literal(config_source), f"GO_VERSION={next_go[0]}", 1
    )
    if bumped == config_source:
        return failures + ["live-pin regression: bumping GO_VERSION changed nothing"]
    renovate = RENOVATE_CONFIG.read_text(encoding="utf-8")
    ci = (ROOT / CI_RELATIVE).read_text(encoding="utf-8")
    failures.extend(
        f"live-pin regression: bumped GO_VERSION rejected: {error}"
        for error in validate_renovate_text(renovate, bumped, ci)
    )
    failures.extend(
        f"live-pin regression after a GO_VERSION bump: {failure}"
        for failure in renovate_validator_regressions(bumped)
    )
    return failures


def validate_consumers() -> list[str]:
    """Validate all operational consumers of the FFmpeg contract."""
    errors = _validate_checked_files(
        ((LIBAOM_ROI_PATCH, validate_libaom_roi_patch_text),)
    )
    for path in CONSUMERS:
        errors.extend(validate_consumer(path))

    generator = CONSUMERS[0].read_text(encoding="utf-8")
    errors.extend(validate_generator_text(generator))
    replay = CONSUMERS[1].read_text(encoding="utf-8")
    errors.extend(validate_replay_text(replay))
    if not QSV_REPLAY.is_file():
        errors.append("ffmpeg-patches/test/qsv-roi-regression.sh: missing")
    else:
        errors.extend(validate_qsv_replay_text(QSV_REPLAY.read_text(encoding="utf-8")))
    if not STATIC_AVFILTER_CONSUMER.is_file():
        errors.append("ffmpeg-patches/test/static-libavfilter-consumer.c: missing")
    else:
        errors.extend(
            validate_static_consumer_text(
                STATIC_AVFILTER_CONSUMER.read_text(encoding="utf-8")
            )
        )
    if not SVTAV1_ROI_PATCH.is_file():
        errors.append("ffmpeg-patches/files/svtav1-pelorus-roi.patch: missing")
    else:
        errors.extend(
            validate_svtav1_roi_patch_text(SVTAV1_ROI_PATCH.read_text(encoding="utf-8"))
        )
    errors.extend(validate_workflows())
    errors.extend(validate_all_workflow_go_pins())
    errors.extend(validate_script_pin_literals())
    if not PATCH_NOTICE.is_file():
        errors.append("scripts/release/write-patch-notice.sh: missing")
    else:
        errors.extend(validate_patch_notice_text(PATCH_NOTICE.read_text(encoding="utf-8")))
    if not ABI_UPGRADE_TEST.is_file():
        errors.append("scripts/test-abi-upgrade.sh: missing")
    else:
        errors.extend(validate_abi_upgrade_text(ABI_UPGRADE_TEST.read_text(encoding="utf-8")))
    return errors


# Variables that make Git pick a repository instead of discovering one from the working
# directory. Git sets them for every hook it runs; a fixture that inherited them would run
# its `git init`, `git branch` and `git commit` against the repository being pushed.
GIT_REPOSITORY_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)


def scrub_git_repository_env() -> None:
    """Drop the repository-selecting Git variables so fixtures stay in their temp dirs."""
    for key in GIT_REPOSITORY_ENV:
        os.environ.pop(key, None)


def git_repository_env_regression() -> list[str]:
    """Prove a hook's GIT_DIR cannot reach a fixture command."""
    saved = {key: os.environ.get(key) for key in GIT_REPOSITORY_ENV}
    os.environ["GIT_DIR"] = "/definitely/not/a/repository"
    os.environ["GIT_WORK_TREE"] = "/definitely/not/a/worktree"
    try:
        scrub_git_repository_env()
        leaked = [key for key in GIT_REPOSITORY_ENV if key in os.environ]
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    if leaked:
        return [f"fixture regression: {', '.join(leaked)} survived the Git env scrub"]
    return []


def isolate_from_invoking_repository() -> list[str]:
    """Drop the repository-locating Git variables before any fixture runs.

    Git exports GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE and related variables to
    hooks. A self-test started from a hook (the pre-push `make verify-all`)
    would otherwise run every fixture `git init`, `git config` and `git commit`
    against the invoking repository instead of its throwaway one, rewriting
    the developer's .git/config (core.bare, core.hooksPath, user.*, gpg.program)
    and branch refs. `git rev-parse --local-env-vars` is Git's own list of
    these variables, the same list its sample hooks unset.
    """
    listed = subprocess.run(
        ("git", "rev-parse", "--local-env-vars"),
        capture_output=True,
        text=True,
        check=False,
        timeout=SUBPROCESS_TIMEOUT_S,
    )
    if listed.returncode != 0:
        return [
            "self-test isolation: git rev-parse --local-env-vars failed: "
            + listed.stderr.strip()
        ]
    for name in listed.stdout.split():
        os.environ.pop(name, None)
    return []


# ADR-0179 (#256): the pelorus-dev image starts from plain Ubuntu, records every
# file it holds, and runs the licence gate in a stage the final stage depends on.
DEV_IMAGE_CONTAINERFILE = ROOT / ".devcontainer" / "base" / "Containerfile"
DEV_IMAGE_RECORD = ROOT / ".devcontainer" / "base" / "licensing.json"
DEV_IMAGE_WORKFLOW = ROOT / ".github" / "workflows" / "devcontainer-image.yml"
DEV_IMAGE_NOTICES_LABEL = "dev.vmafx.pelorus.notices"
DEV_IMAGE_FROM = re.compile(r"^FROM ubuntu:26\.04@sha256:[0-9a-f]{64} AS assembled$", re.MULTILINE)
DEV_IMAGE_GATE = ("licensing.py self-test", "licensing.py notices", "licensing.py check")
# ADR-0250: no consumer tag moves before the gate, the digest check and the attestation.
DEV_IMAGE_PUBLISH_JOB = "publish"
# Matched against each step's own name: key, never against comment or run: text.
DEV_IMAGE_PUBLISH_ORDER = (
    "Run the offline gate in the image",
    "Log in to ghcr.io",
    "Push by digest",
    "Verify digest",
    "Attest build provenance (SLSA v1.0)",
    "Promote tags",
)
DEV_IMAGE_GATE_STEP = DEV_IMAGE_PUBLISH_ORDER[0]
# Each ordered step does its own work: a run: step needs a command line (not a
# comment) with this start and end, a uses: step this action and these keys.
DEV_IMAGE_STEP_COMMANDS = {
    DEV_IMAGE_GATE_STEP: (("docker run --rm --network none ", " python3 -I /src/scripts/check-devcontainer-image.py --source /src"),),
    "Verify digest": (('python3 -I scripts/check-devcontainer-image.py --compare-digests "$LOADED" "$DIGEST"', ""),),
    "Promote tags": (
        ("docker buildx imagetools create --prefer-index=false ", ""),
        ('python3 -I scripts/check-devcontainer-image.py --compare-digests "$DIGEST" "$tagged"', ""),
    ),
}
DEV_IMAGE_STEP_USES = {
    "Log in to ghcr.io": ("docker/login-action@", ()),
    "Push by digest": ("docker/build-push-action@", ("push-by-digest=true",)),
    "Attest build provenance (SLSA v1.0)": ("actions/attest-build-provenance@", ("subject-digest: ${{ steps.push.outputs.digest }}",)),
}
# A digest step's own env: names where its digests come from. With a swapped
# source the check compares the pushed digest with itself, or tags a digest
# that was never attested, and the command line still matches.
DEV_IMAGE_PUSHED_DIGEST = "${{ steps.push.outputs.digest }}"
DEV_IMAGE_LOADED_DIGEST = "${{ steps.load.outputs.digest }}"
DEV_IMAGE_STEP_ENV = {
    "Verify digest": {"DIGEST": DEV_IMAGE_PUSHED_DIGEST, "LOADED": DEV_IMAGE_LOADED_DIGEST},
    "Promote tags": {"DIGEST": DEV_IMAGE_PUSHED_DIGEST},
}
# The pull request job may skip its gate on a draft only (HISS-18 draft step).
DEV_IMAGE_BUILD_JOB = "build"
DEV_IMAGE_BUILD_GATE_IF = "if: github.event.pull_request.draft != true"
DEV_IMAGE_MAKEFILE = ROOT / "Makefile"
DEV_IMAGE_OFFLINE_STEPS = ("build", "test", "format-check", "tidy", "docs-check")
# Native gate steps that need the network (python-lint installs Ruff and zizmor;
# changed-lint runs that Ruff; docs-site installs the site generator), so the
# dev image gate leaves them out.
DEV_IMAGE_NETWORK_STEPS = ("python-lint", "changed-lint", "docs-site")
DEV_IMAGE_WORKFLOW_TOKENS = (
    "PELORUS_COMMIT=${{ github.sha }}",
    "file: .devcontainer/base/Containerfile",
    "'tools/tester/licensing.py'",
    "'LICENSES/EUPL-1.2.txt'",
)


def _dev_image_stages(relative: str, text: str) -> list[str]:
    errors: list[str] = []
    start = text.find("FROM assembled AS licence")
    final = text.find("FROM assembled AS final")
    if start < 0 or final < start:
        return [f"{relative}: stage licence must come before stage final, both starting from assembled"]
    positions = [text.find(token, start, final) for token in DEV_IMAGE_GATE]
    if min(positions) < 0 or positions != sorted(positions):
        errors.append(f"{relative}: stage licence must run licensing.py self-test, notices and check in that order")
    if "ARG PELORUS_COMMIT" not in text[start:final]:
        errors.append(f"{relative}: stage licence needs ARG PELORUS_COMMIT")
    if "COPY --from=licence " not in text[final:]:
        errors.append(f"{relative}: stage final must copy from stage licence, so the gate cannot be skipped")
    return errors


def validate_dev_image_text(relative: str, text: str, record: dict) -> list[str]:
    """The Containerfile builds on plain Ubuntu behind the licence gate and agrees with its record."""
    errors: list[str] = []
    if not DEV_IMAGE_FROM.search(text):
        errors.append(f"{relative}: must start FROM a digest-pinned ubuntu:26.04 AS assembled, not a vendor base image")
    if "image.licenses=" in text:
        errors.append(f"{relative}: must not set org.opencontainers.image.licenses; the notices file names the licences")
    notices = "/" + str(record.get("notices_path", ""))
    if f'{DEV_IMAGE_NOTICES_LABEL}="{notices}"' not in text:
        errors.append(f"{relative}: label {DEV_IMAGE_NOTICES_LABEL} must name the record's notices file {notices}")
    for component in record.get("components", []):
        for licence_file in component.get("licence_files", []):
            directory = "/" + licence_file.rsplit("/", 1)[0]
            if directory not in text and not licence_file.startswith("usr/share/common-licenses/"):
                errors.append(f"{relative}: nothing installs {directory} for component {component.get('id')}")
    errors.extend(_dev_image_stages(relative, text))
    return errors


def validate_dev_image_workflow_text(relative: str, text: str) -> list[str]:
    errors = [f"{relative}: missing {token}" for token in DEV_IMAGE_WORKFLOW_TOKENS if token not in text]
    # ADR-0250: the publish job builds twice (load for the gate, then push from cache).
    steps = text.count("docker/build-push-action@")
    if steps == 0 or text.count("PELORUS_COMMIT=${{ github.sha }}") != steps:
        errors.append(f"{relative}: every docker build step must pass PELORUS_COMMIT build-arg")
    # ADR-0250: the offline gate in the image reads released ABI tags (issue #467).
    checkouts = text.count("actions/checkout@")
    if checkouts == 0 or text.count("fetch-depth: 0") != checkouts:
        errors.append(f"{relative}: every checkout must fetch full history (fetch-depth: 0) for the offline gate")
    if "context:.devcontainer/base" in text.replace(" ", ""):
        errors.append(f"{relative}: the build context must be the repository root, which holds the licence gate")
    jobs = workflow_job_blocks(text)
    errors += validate_dev_image_build_job(relative, jobs.get(DEV_IMAGE_BUILD_JOB))
    return errors + validate_dev_image_publish_job(relative, jobs.get(DEV_IMAGE_PUBLISH_JOB))


def _step_keys(step: str) -> list[str]:
    """The step's own keys (dash column + 2), never a nested or run: block line."""
    lines = step.splitlines()
    if not lines:
        return []
    key_indent = len(lines[0]) - len(lines[0].lstrip(" ")) + 2
    return [lines[0].lstrip(" ")[2:]] + [line[key_indent:] for line in lines[1:] if len(line) - len(line.lstrip(" ")) == key_indent]


def _step_commands(step: str) -> list[str]:
    """The step's own run: command lines, stripped, without blank or comment lines."""
    lines = step.splitlines()
    key_indent = len(lines[0]) - len(lines[0].lstrip(" ")) + 2 if lines else 0
    commands: list[str] = []
    in_run = False
    for index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip(" "))
        if index == 0 or (line.strip() and indent <= key_indent):
            key = line.lstrip(" ")[2:] if index == 0 else line.strip()
            value = key[len("run:") :].strip() if key.startswith("run:") else ""
            in_run = key.startswith("run:") and value[:1] in ("|", ">", "")
            if key.startswith("run:") and not in_run and not value.startswith("#"):
                commands.append(value)
        elif in_run and line.strip() and not line.strip().startswith("#"):
            commands.append(line.strip())
    return commands


def _step_mapping(step: str, parent: str) -> dict[str, str]:
    """The children of the step's own parent: key (key indent + 2), never a comment or a run: block line."""
    lines = step.splitlines()
    key_indent = len(lines[0]) - len(lines[0].lstrip(" ")) + 2 if lines else 0
    mapping: dict[str, str] = {}
    inside = False
    for index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip(" "))
        text = line.lstrip(" ")[2:] if index == 0 else line.strip()
        if text.startswith("#") or not text:
            continue
        if index == 0 or indent <= key_indent:
            inside = text.split(" #", 1)[0].strip() == f"{parent}:"
        elif inside and indent == key_indent + 2 and ":" in text:
            key, value = text.split(":", 1)
            mapping[key.strip()] = value.split(" #", 1)[0].strip()
    return mapping


def _dev_image_step_rules(relative: str, job: str, name: str, step: str) -> list[str]:
    """ADR-0250: the named step runs its own command or action, never only its name."""
    where = f"{relative}: {job} job step {name!r}"
    commands = _step_commands(step)
    errors = [
        f"{where} has no command starting {start!r}" + (f" and ending {end!r}" if end else "")
        for start, end in DEV_IMAGE_STEP_COMMANDS.get(name, ())
        if not any(command.startswith(start) and command.endswith(end) for command in commands)
    ]
    env = _step_mapping(step, "env")
    errors += [f"{where} must set env {key}: {value}" for key, value in DEV_IMAGE_STEP_ENV.get(name, {}).items() if env.get(key) != value]
    if name in DEV_IMAGE_STEP_USES:
        action, keys = DEV_IMAGE_STEP_USES[name]
        uses = next((key[len("uses:") :].split(" #", 1)[0].strip() for key in _step_keys(step) if key.startswith("uses:")), "")
        if not uses.startswith(action):
            errors.append(f"{where} must use {action}")
        own = [line.strip() for line in step.splitlines() if not line.strip().startswith("#")]
        errors.extend(f"{where} must set {key}" for key in keys if not any(key in line for line in own))
    return errors


def _dev_image_step_conditions(relative: str, job: str, name: str, step: str, allowed_if: str = "") -> list[str]:
    """A condition or continue-on-error on an ordered step lets the job go on without it."""
    keys = [key.split(" #", 1)[0].strip() for key in _step_keys(step)]
    errors = [f"{relative}: {job} job step {name!r} must not set continue-on-error" for key in keys if key.startswith("continue-on-error:")]
    conditions = [key for key in keys if key.startswith("if:")]
    if conditions not in ([], [allowed_if]):
        errors.append(f"{relative}: {job} job step {name!r} must not set if" + (f" other than {allowed_if!r}" if allowed_if else ""))
    return errors


def validate_dev_image_build_job(relative: str, block: str | None) -> list[str]:
    """ADR-0250: the pull request job runs the same gate, skipped on a draft only."""
    if block is None:
        return [f"{relative}: missing job {DEV_IMAGE_BUILD_JOB}"]
    gates = [step for _, step in _job_steps(block) if _step_name(step) == DEV_IMAGE_GATE_STEP]
    if len(gates) != 1:
        return [f"{relative}: {DEV_IMAGE_BUILD_JOB} job needs exactly one step named {DEV_IMAGE_GATE_STEP!r}"]
    return _dev_image_step_rules(relative, DEV_IMAGE_BUILD_JOB, DEV_IMAGE_GATE_STEP, gates[0]) + _dev_image_step_conditions(
        relative, DEV_IMAGE_BUILD_JOB, DEV_IMAGE_GATE_STEP, gates[0], DEV_IMAGE_BUILD_GATE_IF
    )


def validate_dev_image_publish_job(relative: str, block: str | None) -> list[str]:
    """ADR-0250: gate, log in, push untagged, verify, attest, then move the tags."""
    if block is None:
        return [f"{relative}: missing job {DEV_IMAGE_PUBLISH_JOB}"]
    steps = [(_step_name(step), step) for _, step in _job_steps(block)]
    names = [name for name, _ in steps]
    missing = [name for name in DEV_IMAGE_PUBLISH_ORDER if name not in names]
    errors = [f"{relative}: publish job has no step named {name!r}" for name in missing]
    positions = [names.index(name) for name in DEV_IMAGE_PUBLISH_ORDER if name in names]
    if not missing and positions != sorted(positions):
        errors.append(f"{relative}: publish job must run the gate, log in, push by digest, verify, attest and promote tags in that order")
    for name, step in steps:
        if name in DEV_IMAGE_PUBLISH_ORDER:
            errors += _dev_image_step_rules(relative, DEV_IMAGE_PUBLISH_JOB, name, step)
            errors += _dev_image_step_conditions(relative, DEV_IMAGE_PUBLISH_JOB, name, step)
    if "push: true" in block or "type=registry" in block or block.count("push-by-digest=true") != 1:
        errors.append(f"{relative}: publish job must push once, by digest and without a tag, before promotion")
    return errors


def make_prerequisites(text: str, target: str) -> tuple[list[str], bool] | None:
    """Return a Makefile rule's prerequisites and whether it has a recipe."""
    lines = text.replace("\\\n", " ").splitlines()
    for index, line in enumerate(lines):
        match = re.fullmatch(rf"{re.escape(target)}:(?![:=])([^#]*)(?:#.*)?", line)
        if match:
            following = lines[index + 1] if index + 1 < len(lines) else ""
            return match.group(1).split(), following.startswith("\t")
    return None


def validate_dev_image_makefile_text(relative: str, text: str) -> list[str]:
    """ADR-0250, ADR-0258: the image gate runs every native step except the networked lint steps."""
    errors: list[str] = []
    native = ["verify-offline", *DEV_IMAGE_NETWORK_STEPS]
    if make_prerequisites(text, "verify-native") != (native, False):
        errors.append(
            f"{relative}: verify-native must be exactly {' '.join(native)}, with no recipe of its own"
        )
    offline = make_prerequisites(text, "verify-offline")
    missing = [step for step in DEV_IMAGE_OFFLINE_STEPS if offline is None or step not in offline[0]]
    if (
        offline is None
        or missing
        or offline[1]
        or {*DEV_IMAGE_NETWORK_STEPS, "verify-native"} & set(offline[0])
    ):
        steps = " ".join(DEV_IMAGE_OFFLINE_STEPS)
        network = " or ".join(DEV_IMAGE_NETWORK_STEPS)
        errors.append(
            f"{relative}: verify-offline must list {steps}, without {network} or a recipe (missing: {' '.join(missing) or 'none'})"
        )
    return errors


def validate_dev_image() -> list[str]:
    try:
        record = json.loads(DEV_IMAGE_RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        return [f"{DEV_IMAGE_RECORD.relative_to(ROOT).as_posix()}: {err}"]
    return _validate_checked_files(
        (
            (DEV_IMAGE_CONTAINERFILE, lambda rel, text: validate_dev_image_text(rel, text, record)),
            (DEV_IMAGE_WORKFLOW, validate_dev_image_workflow_text),
            (DEV_IMAGE_MAKEFILE, validate_dev_image_makefile_text),
        )
    )


def _dev_image_cases(text: str) -> dict[str, tuple[str, str]]:
    first = DEV_IMAGE_FROM.search(text)
    base = first.group(0) if first else ""
    return {
        "vendor base image": (
            text.replace(base, "FROM mcr.microsoft.com/devcontainers/base:ubuntu26.04@sha256:" + "0" * 64 + " AS assembled", 1),
            "must start FROM a digest-pinned ubuntu:26.04",
        ),
        "tag-only base": (text.replace("@sha256:", "@sha256x:", 1), "must start FROM a digest-pinned ubuntu:26.04"),
        "licence label back": (
            text + '\nLABEL org.opencontainers.image.licenses="EUPL-1.2"\n',
            "must not set org.opencontainers.image.licenses",
        ),
        "notices label dropped": (text.replace(DEV_IMAGE_NOTICES_LABEL, "dev.example.notices", 1), "must name the record's notices file"),
        "gate check removed": (text.replace("licensing.py check --root", "licensing.py record --root", 1), "self-test, notices and check in that order"),
        "gate order swapped": (
            text.replace("licensing.py notices --root", "licensing.py zzz", 1).replace("licensing.py check --root", "licensing.py notices --root", 1)
            .replace("licensing.py zzz", "licensing.py check --root", 1),
            "self-test, notices and check in that order",
        ),
        "final stage skips the gate": (text.replace("COPY --from=licence ", "COPY --from=assembled ", 1), "must copy from stage licence"),
        "node licence not installed": (text.replace("/usr/local/share/licenses/node", "/opt/n", -1), "nothing installs /usr/local/share/licenses/node"),
        "lefthook licence not installed": (
            text.replace("/usr/local/share/licenses/lefthook", "/opt/l", -1),
            "nothing installs /usr/local/share/licenses/lefthook",
        ),
    }


def _move_publish_step(text: str, name: str, after: str) -> str:
    """Move the publish job's complete step `name` to just after its step `after`."""
    block = workflow_job_blocks(text).get(DEV_IMAGE_PUBLISH_JOB, "")
    steps = _job_steps(block)
    texts = [step if step.endswith("\n") else step + "\n" for _, step in steps]
    names = [_step_name(step) for step in texts]
    if name not in names or after not in names:
        return text
    moving = texts.pop(names.index(name))
    names.remove(name)
    texts.insert(names.index(after) + 1, moving)
    return text.replace(block, block[: steps[0][0]] + "".join(texts), 1)


def _dev_image_workflow_cases(text: str) -> dict[str, tuple[str, str]]:
    attest = "Attest build provenance (SLSA v1.0)"
    attest_last = _move_publish_step(text, attest, "Promote tags")
    return {
        "no commit argument": (
            text.replace("PELORUS_COMMIT=${{ github.sha }}", "OTHER=${{ github.sha }}", 1),
            "every docker build step must pass",
        ),
        "shallow checkout": (
            text.replace("fetch-depth: 0", "fetch-depth: 1", 1),
            "every checkout must fetch full history",
        ),
        "build step without commit": (
            text + "\n      - uses: docker/build-push-action@" + "0" * 40 + "\n",
            "every docker build step must pass",
        ),
        "gate not a trigger": (text.replace("      - 'tools/tester/licensing.py'\n", "", -1), "missing 'tools/tester/licensing.py'"),
        "context without the gate": (
            text.replace("context: .", "context: .devcontainer/base", 1),
            "the build context must be the repository root",
        ),
        "log in before the gate": (_move_publish_step(text, "Run the offline gate in the image", "Log in to ghcr.io"), "in that order"),
        "promote before attest": (attest_last, "in that order"),
        "attest named only in a comment before promotion": (
            attest_last.replace("      - name: Promote tags\n", f"      # - name: {attest}\n      - name: Promote tags\n", 1),
            "in that order",
        ),
        "attest named only in a run block before promotion": (
            attest_last.replace(
                '--compare-digests "$LOADED" "$DIGEST"\n',
                f'--compare-digests "$LOADED" "$DIGEST"\n      - name: Note\n        run: |\n          echo "- name: {attest}"\n',
                1,
            ),
            "in that order",
        ),
        "attest step renamed": (text.replace(f"- name: {attest}\n", "- name: Attest build provenance\n", 1), f"no step named {attest!r}"),
        "tagged push": (
            text.replace(
                "outputs: type=image,name=${{ steps.image.outputs.name }},push-by-digest=true,name-canonical=true,push=true",
                "tags: ${{ steps.image.outputs.name }}:latest\n          push: true",
                1,
            ),
            "must push once, by digest",
        ),
        "registry output with a tag": (
            text.replace("- name: Verify digest", "- name: Push latest\n        uses: docker/build-push-action@x\n"
                         "        with:\n          build-args: PELORUS_COMMIT=${{ github.sha }}\n"
                         "          outputs: type=registry,name=x:latest\n      - name: Verify digest", 1),
            "must push once, by digest",
        ),
    }


def _in_job(text: str, job: str, old: str, new: str) -> str:
    """Replace the first old with new inside one workflow job only."""
    block = workflow_job_blocks(text).get(job, "")
    return text.replace(block, block.replace(old, new, 1), 1) if old and old in block else text


def _dev_image_step_cases(text: str) -> dict[str, tuple[str, str]]:
    """Each ordered step keeps its name but no longer does its work."""
    gate = f"      - name: {DEV_IMAGE_GATE_STEP}\n"
    command = next((line for line in text.splitlines() if line.strip().startswith("docker run --rm --network none ")), "")
    pub, pr = f"{DEV_IMAGE_PUBLISH_JOB} job step", f"{DEV_IMAGE_BUILD_JOB} job step"
    publish = DEV_IMAGE_PUBLISH_JOB
    return {
        "gate runs echo skipped": (_in_job(text, publish, f"        run: |\n{command}\n", "        run: echo skipped\n"), f"{pub} {DEV_IMAGE_GATE_STEP!r} has no command"),
        "gate command only in a comment": (
            _in_job(text, publish, command, f"          # {command.strip()}\n          true"),
            f"{pub} {DEV_IMAGE_GATE_STEP!r} has no command",
        ),
        "gate command echoed": (_in_job(text, publish, command, f"          echo {command.strip()}"), f"{pub} {DEV_IMAGE_GATE_STEP!r} has no command"),
        "gate continues on error": (
            _in_job(text, publish, gate, gate + "        continue-on-error: true\n"),
            f"{pub} {DEV_IMAGE_GATE_STEP!r} must not set continue-on-error",
        ),
        "gate skipped by a condition": (_in_job(text, publish, gate, gate + "        if: false\n"), f"{pub} {DEV_IMAGE_GATE_STEP!r} must not set if"),
        "digest check continues on error": (
            _in_job(text, publish, "      - name: Verify digest\n", "      - name: Verify digest\n        continue-on-error: true\n"),
            f"{pub} 'Verify digest' must not set continue-on-error",
        ),
        "promotion runs always": (
            _in_job(text, publish, "      - name: Promote tags\n", "      - name: Promote tags\n        if: always()\n"),
            f"{pub} 'Promote tags' must not set if",
        ),
        "log in replaced": (_in_job(text, publish, "uses: docker/login-action@", "uses: docker/other-action@"), "'Log in to ghcr.io' must use docker/login-action@"),
        "attest another digest": (
            _in_job(text, publish, "subject-digest: ${{ steps.push.outputs.digest }}", "subject-digest: ${{ steps.load.outputs.digest }}"),
            "must set subject-digest: ${{ steps.push.outputs.digest }}",
        ),
        "pull request gate echoes": (_in_job(text, DEV_IMAGE_BUILD_JOB, command, "          echo skipped"), f"{pr} {DEV_IMAGE_GATE_STEP!r} has no command"),
        "pull request gate always skipped": (
            _in_job(text, DEV_IMAGE_BUILD_JOB, f"{gate}        {DEV_IMAGE_BUILD_GATE_IF}\n", f"{gate}        if: false\n"),
            f"{pr} {DEV_IMAGE_GATE_STEP!r} must not set if other than",
        ),
        "pull request gate continues on error": (
            _in_job(text, DEV_IMAGE_BUILD_JOB, gate, gate + "        continue-on-error: true\n"),
            f"{pr} {DEV_IMAGE_GATE_STEP!r} must not set continue-on-error",
        ),
        "index promotion": (
            text.replace("imagetools create --prefer-index=false", "imagetools create", 1),
            "publish job step 'Promote tags' has no command starting 'docker buildx imagetools create --prefer-index=false '",
        ),
        "tags not re-checked": (
            text.replace('--compare-digests "$DIGEST" "$tagged"', "--version", 1),
            "publish job step 'Promote tags' has no command starting 'python3 -I scripts/check-devcontainer-image.py --compare-digests",
        ),
        "no digest check": (
            text.replace('--compare-digests "$LOADED" "$DIGEST"', "--version", 1),
            "publish job step 'Verify digest' has no command starting",
        ),
    }


def _dev_image_env_cases(text: str) -> dict[str, tuple[str, str]]:
    """A digest step keeps its command but reads a digest from the wrong step."""
    pushed, loaded = DEV_IMAGE_PUSHED_DIGEST, DEV_IMAGE_LOADED_DIGEST
    verify = f"      - name: Verify digest\n        env:\n          DIGEST: {pushed}\n          LOADED: {loaded}\n"
    promote = f"      - name: Promote tags\n        env:\n          DIGEST: {pushed}\n"
    command = '--compare-digests "$LOADED" "$DIGEST"'
    hidden = f"        run: |\n          cat > /dev/null <<'EOF'\n          LOADED: {loaded}\n          EOF\n          python3 -I scripts/check-devcontainer-image.py {command}\n"
    where = f"{DEV_IMAGE_PUBLISH_JOB} job step"
    return {
        "digest check compares the push with itself": (
            text.replace(verify, verify.replace(f"LOADED: {loaded}", f"LOADED: {pushed}"), 1),
            f"{where} 'Verify digest' must set env LOADED: {loaded}",
        ),
        "digest check reads the load twice": (
            text.replace(verify, verify.replace(f"DIGEST: {pushed}", f"DIGEST: {loaded}"), 1),
            f"{where} 'Verify digest' must set env DIGEST: {pushed}",
        ),
        "promotion tags the loaded digest": (
            text.replace(promote, promote.replace(pushed, loaded), 1),
            f"{where} 'Promote tags' must set env DIGEST: {pushed}",
        ),
        "loaded source only in a comment": (
            text.replace(verify, verify.replace(f"          LOADED: {loaded}\n", f"          # LOADED: {loaded}\n          LOADED: {pushed}\n"), 1),
            f"{where} 'Verify digest' must set env LOADED: {loaded}",
        ),
        "loaded source only in a run heredoc": (
            text.replace(
                f"{verify}        run: python3 -I scripts/check-devcontainer-image.py {command}\n",
                verify.replace(f"LOADED: {loaded}", f"LOADED: {pushed}") + hidden,
                1,
            ),
            f"{where} 'Verify digest' must set env LOADED: {loaded}",
        ),
    }


def _dev_image_offline_cases(text: str) -> dict[str, tuple[str, str]]:
    """verify-offline drops one of its steps, keeps only build, or gains a recipe."""
    offline = next((line for line in text.splitlines() if line.startswith("verify-offline:")), "")
    if not offline:
        return {"offline rule missing": (text + "\n", "verify-offline must list")}
    cases = {
        "offline gate only builds": (text.replace(offline, "verify-offline: build", 1), "(missing: test format-check tidy docs-check)"),
        "offline gate with a recipe": (text.replace(offline + "\n", offline + "\n\t@true\n", 1), "verify-offline must list"),
    }
    for step in DEV_IMAGE_OFFLINE_STEPS:
        kept = " ".join(word for word in offline.split()[1:] if word != step)
        cases[f"offline gate without {step}"] = (text.replace(offline, f"verify-offline: {kept}", 1), f"(missing: {step})")
    return cases


def _dev_image_makefile_cases(text: str) -> dict[str, tuple[str, str]]:
    network = " ".join(DEV_IMAGE_NETWORK_STEPS)
    native = f"verify-native: verify-offline {network}"
    cases = _dev_image_offline_cases(text) | {
        "native lists a step directly": (
            text.replace(native, f"{native} build", 1),
            "verify-native must be exactly",
        ),
        "native without the offline gate": (
            text.replace(native, f"verify-native: build test {network}", 1),
            "verify-native must be exactly",
        ),
        "native with a recipe": (
            text.replace(native + "\n", native + "\n\t@true\n", 1),
            "verify-native must be exactly",
        ),
        "offline gate missing": (
            text.replace("verify-offline: build", "verify-offlinex: build", 1),
            "verify-offline must list",
        ),
    }
    for step in DEV_IMAGE_NETWORK_STEPS:
        kept = " ".join(word for word in DEV_IMAGE_NETWORK_STEPS if word != step)
        cases[f"native without {step}"] = (
            text.replace(native, f"verify-native: verify-offline {kept}", 1),
            "verify-native must be exactly",
        )
        cases[f"offline gate runs {step}"] = (
            text.replace(
                "verify-offline: build test", f"verify-offline: {step} build test", 1
            ),
            "verify-offline must list",
        )
    return cases


def _dev_image_regressions_for(name: str, original: str, cases: dict[str, tuple[str, str]], validate) -> list[str]:
    failures: list[str] = []
    for case, (mutated, expected) in cases.items():
        if mutated == original:
            failures.append(f"dev image regression: {name} {case} mutation changed nothing")
        elif not any(expected in error for error in validate(mutated)):
            failures.append(f"dev image regression: {name} {case} was accepted")
    return failures


def dev_image_regressions() -> list[str]:
    """Prove each ADR-0179 rule rejects its planted defect."""
    record = json.loads(DEV_IMAGE_RECORD.read_text(encoding="utf-8"))
    container = DEV_IMAGE_CONTAINERFILE.read_text(encoding="utf-8")
    workflow = DEV_IMAGE_WORKFLOW.read_text(encoding="utf-8")
    failures: list[str] = []
    if validate_dev_image_text("Containerfile", container, record):
        failures.append("dev image regression: the current Containerfile is rejected")
    if validate_dev_image_workflow_text("workflow", workflow):
        failures.append("dev image regression: the current workflow is rejected")
    failures += _dev_image_regressions_for(
        "Containerfile", container, _dev_image_cases(container), lambda t: validate_dev_image_text("Containerfile", t, record)
    )
    cases = _dev_image_workflow_cases(workflow) | _dev_image_step_cases(workflow) | _dev_image_env_cases(workflow)
    failures += _dev_image_regressions_for("workflow", workflow, cases, lambda t: validate_dev_image_workflow_text("workflow", t))
    makefile = DEV_IMAGE_MAKEFILE.read_text(encoding="utf-8")
    if validate_dev_image_makefile_text("Makefile", makefile):
        failures.append("dev image regression: the current Makefile is rejected")
    failures += _dev_image_regressions_for(
        "Makefile", makefile, _dev_image_makefile_cases(makefile), lambda t: validate_dev_image_makefile_text("Makefile", t)
    )
    return failures


WINDOWS_TESTER_WORKFLOW = ROOT / ".github" / "workflows" / "windows-tester.yml"
FORBIDDEN_WINDOWS_TESTER_TOKENS = (
    "gh release",
    "softprops/",
    "actions/create-release",
    "git tag",
    "attest-build-provenance",
    "cosign sign",
    "packages: write",
    "contents: write",
)


def validate_windows_tester_workflow(relative: str, text: str) -> list[str]:
    """Validate windows-tester.yml (ADR-0213)."""
    errors: list[str] = []
    errors.extend(_tester_pins(relative, text))

    crlf_pos = text.find("core.autocrlf false")
    checkout_pos = text.find("uses: actions/checkout@")
    if crlf_pos < 0:
        errors.append(f"{relative}: missing git config --global core.autocrlf false step")
    elif checkout_pos < 0:
        errors.append(f"{relative}: missing actions/checkout step")
    elif crlf_pos > checkout_pos:
        errors.append(f"{relative}: core.autocrlf false must be configured before actions/checkout")

    runners = re.findall(r"^\s+runs-on:\s*([^\s#]+)", text, re.MULTILINE)
    if runners != ["windows-2025"]:
        errors.append(f"{relative}: workflow must run on windows-2025 only (found: {runners})")

    paths = tester_pull_request_paths(text)
    if not paths:
        errors.append(f"{relative}: pull_request needs a paths filter")
    else:
        globs = [_path_glob(p) for p in paths]
        if any(g.match("docs/usage/tester.md") for g in globs):
            errors.append(f"{relative}: pull_request paths match docs-only path docs/usage/tester.md")
        if not any(g.match("ffmpeg-patches/0001-x.patch") for g in globs):
            errors.append(f"{relative}: pull_request paths miss required input ffmpeg-patches/0001-x.patch")
        if not any(g.match("scripts/windows/run.cmd") for g in globs):
            errors.append(f"{relative}: pull_request paths miss required input scripts/windows/run.cmd")

    if "uses: actions/upload-artifact@" not in text:
        errors.append(f"{relative}: missing upload-artifact step")
    elif "archive: false" not in text:
        errors.append(f"{relative}: upload-artifact must set archive: false")

    for token in FORBIDDEN_WINDOWS_TESTER_TOKENS:
        if token in text:
            errors.append(f"{relative}: forbidden token '{token}' found")
    errors.extend(_validate_no_inline_build_config(relative, text))
    for name, block in workflow_job_blocks(text).items():
        errors.extend(_validate_load_step(relative, name, block))

    return errors


def validate_windows_tester() -> list[str]:
    relative = WINDOWS_TESTER_WORKFLOW.relative_to(ROOT).as_posix()
    if not WINDOWS_TESTER_WORKFLOW.is_file():
        return [f"{relative}: missing"]
    return validate_windows_tester_workflow(relative, WINDOWS_TESTER_WORKFLOW.read_text(encoding="utf-8"))


def _windows_tester_pin_cases(text: str) -> dict[str, tuple[str, str]]:
    """Planted checkout pin mutations: a floating tag and a digest without its release comment."""
    pin_re = re.compile(r"(actions/checkout@[0-9a-f]{40}) # v\d+\.\d+\.\d+")
    expected = "must be pinned by full commit digest"
    return {
        "floating action pin": (
            pin_re.sub("actions/checkout@v7.0.1", text, count=1),
            expected,
        ),
        "pin without release comment": (pin_re.sub(r"\1", text, count=1), expected),
    }


def windows_tester_workflow_cases(text: str) -> dict[str, tuple[str, str]]:
    """Planted mutations of windows-tester.yml and their expected error substrings."""
    autocrlf_step = (
        "      - name: Check out without CRLF conversion\n"
        "        shell: pwsh\n"
        "        run: git config --global core.autocrlf false\n"
    )
    checkout_step = _step_block(text, "uses: actions/checkout@")
    cases: dict[str, tuple[str, str]] = {
        **_windows_tester_pin_cases(text),
        "missing core.autocrlf false": (
            text.replace("git config --global core.autocrlf false", "true", 1),
            "missing git config --global core.autocrlf false step",
        ),
        "autocrlf after checkout": (
            _move_block_after(text, autocrlf_step, checkout_step),
            "core.autocrlf false must be configured before actions/checkout",
        ),
        "wrong runner": (
            text.replace("runs-on: windows-2025", "runs-on: windows-latest", 1),
            "workflow must run on windows-2025 only",
        ),
        "missing paths filter": (
            re.sub(r"    paths:\n(?:      - .*\n)+", "", text, count=1),
            "pull_request needs a paths filter",
        ),
        "paths match docs-only": (
            text.replace(
                "      - 'scripts/windows/**'\n",
                "      - 'scripts/windows/**'\n      - 'docs/**'\n",
                1,
            ),
            "pull_request paths match docs-only path docs/usage/tester.md",
        ),
        "paths miss patch input": (
            text.replace("      - 'ffmpeg-patches/**'\n", "", 1),
            "pull_request paths miss required input ffmpeg-patches/0001-x.patch",
        ),
        "paths miss windows script input": (
            text.replace("      - 'scripts/windows/**'\n", "", 1),
            "pull_request paths miss required input scripts/windows/run.cmd",
        ),
        "missing archive false": (
            text.replace("archive: false", "# archive: omitted", 1),
            "upload-artifact must set archive: false",
        ),
    }
    for token in FORBIDDEN_WINDOWS_TESTER_TOKENS:
        cases[f"forbidden token {token}"] = (
            text + f"\n# test forbidden token\n      - run: {token}\n",
            f"forbidden token '{token}' found",
        )
    return cases


def _windows_tester_source_regressions(relative: str, source: str) -> list[str]:
    """Validate one windows-tester.yml snapshot and its planted mutation cases."""
    failures: list[str] = []
    if validate_windows_tester_workflow(relative, source):
        failures.append("windows tester regression: the current workflow is rejected")
    for name, (mutated, expected) in windows_tester_workflow_cases(source).items():
        if mutated == source:
            failures.append(
                f"windows tester regression: {name} mutation changed nothing"
            )
            continue
        errors = validate_windows_tester_workflow(relative, mutated)
        if not any(expected in error for error in errors):
            failures.append(f"windows tester regression: {name} was accepted")
    return failures


def windows_tester_regressions() -> list[str]:
    """Prove each Windows tester workflow rule rejects its planted defect."""
    relative = WINDOWS_TESTER_WORKFLOW.relative_to(ROOT).as_posix()
    if not WINDOWS_TESTER_WORKFLOW.is_file():
        return [f"windows tester regression: {relative} is missing"]
    source = WINDOWS_TESTER_WORKFLOW.read_text(encoding="utf-8")
    return _run_with_bumped_pins(
        source,
        lambda text: _windows_tester_source_regressions(relative, text),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for check-build-config."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run self-test regressions")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for checking build configuration contract."""
    args = parse_args(argv)
    scrub_git_repository_env()
    if not CONFIG.is_file():
        print("build-config.env: missing", file=sys.stderr)
        return 1

    config_text = CONFIG.read_text(encoding="utf-8")
    values, parse_errors = parse_assignments(config_text)
    errors = validate_config(config_text)
    errors.extend(validate_consumers())
    errors.extend(validate_renovate())
    errors.extend(validate_python_floor())
    errors.extend(validate_tester_publish())
    errors.extend(validate_render_pr_workflow())
    errors.extend(validate_dev_image())
    errors.extend(validate_windows_tester())
    if not parse_errors:
        errors.extend(validate_current_surfaces(values))
    if args.self_test:
        errors.extend(isolate_from_invoking_repository())
        errors.extend(validator_regressions())
        errors.extend(consumer_validator_regressions())
        errors.extend(patch_notice_regressions())
        errors.extend(static_consumer_validator_regressions())
        errors.extend(libaom_roi_patch_validator_regression())
        errors.extend(svtav1_roi_patch_validator_regression())
        errors.extend(qsv_validator_regressions())
        errors.extend(surface_validator_regressions())
        errors.extend(fixture_subprocess_regression())
        errors.extend(git_repository_env_regression())
        errors.extend(git_fixture_policy_regression())
        errors.extend(git_tag_ref_regression())
        errors.extend(git_dirty_worktree_cleanup_regression())
        errors.extend(git_worktree_hook_regression())
        errors.extend(git_am_hook_regression())
        errors.extend(git_smudge_cleanup_regression())
        errors.extend(git_format_config_regression())
        errors.extend(workflow_validator_regressions())
        errors.extend(tester_publish_regressions())
        errors.extend(dev_image_regressions())
        errors.extend(windows_tester_regressions())
        errors.extend(renovate_pattern_regressions())
        errors.extend(renovate_validator_regressions())
        errors.extend(live_pin_regressions())
        errors.extend(python_floor_regressions())
        errors.extend(go_pin_regressions())

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
